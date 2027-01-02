"""Vacation mode v1 (ADR-0010): the owner's absence window and what it does to a decision.

Pure functions, no I/O.  The owner sets two Home Assistant helpers, **Leave** and **Return**
(``input_datetime``, date and time, local time); the optimizer only reads them.  With
``ready_at = end - ready_margin``:

* slots whose **end** lies in ``[start, ready_at)`` carry no comfort minimum, only the building
  guard ``guard_c`` (:func:`apply_minimum`);
* slots whose end lies in ``[ready_at, end]`` carry the **return comfort**, the normal schedule's
  per-room minimum at the Return (:func:`return_minimum_at`), reached ``ready_margin`` early and
  held up to the Return, and those slots weigh ``return_penalty_factor`` times the normal comfort
  penalty (:func:`penalty_weights`): the shortfall stays a soft slack (the MILP is never
  infeasible) but is essentially never optimal while the heat pump can deliver the comfort;
* after ``end`` the normal schedule.

A decision whose ``ready_at`` lies within ``lookahead_hours`` plans to ``end + RETURN_TAIL_HOURS``
(:func:`horizon_hours`, capped at :data:`MAX_HORIZON_HOURS`), and a horizon that ends inside the
absence has no terminal stored-heat term (:func:`terminal_off`).

Invalid, missing or unavailable helpers mean **no vacation** (the normal schedule): the failure
mode is heating an empty house, never a cold return.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

__all__ = [
    "DhwSwitchSettings",
    "INVALID_REASONS",
    "MAX_HORIZON_HOURS",
    "PHASES",
    "RETURN_TAIL_HOURS",
    "VacationRead",
    "VacationSettings",
    "VacationWindow",
    "apply_minimum",
    "penalty_weights",
    "return_minimum_at",
    "return_shortfall",
    "hold_last",
    "horizon_hours",
    "parse_helper",
    "phase",
    "read_window",
    "recovery_start",
    "terminal_off",
    "view",
    "window_from_view",
]

#: The phases of the contract (``inputs.vacation.phase``, the summary's ``vacation.phase``).
PHASES: tuple[str, ...] = ("none", "scheduled", "away", "recovery", "ready")
#: Why both helpers hold a value and the window is still rejected (the ``vacation_invalid`` metric's
#: label set).  ``helpers_unavailable`` (a helper missing or unavailable) is reported in the view
#: only: it is not an owner mistake.  An empty window (cancel), or one already over, is no reason.
INVALID_REASONS: tuple[str, ...] = ("unparseable", "end_before_start", "too_long")
#: A horizon that covers the return runs this long past ``end``.
RETURN_TAIL_HOURS = 6
#: The longest horizon (``config/climate-mpc.yaml`` accepts at most 72 h).
MAX_HORIZON_HOURS = 72

_STEP = timedelta(minutes=15)


@dataclass(frozen=True)
class DhwSwitchSettings:
    """``climate_shadow.vacation.dhw_switch`` (ADR-0010, amendment 2026-12-03 hot-water switch).

    The AppDaemon hot-water control's enable helper, switched off at Leave and on again at
    ``ready_at`` by the climate actuator (``service/dhw_switch.py``).  Off unless enabled."""

    enabled: bool = False
    entity: str = "input_boolean.appdaemon_dhw_enable"
    #: A window that is cancelled, rejected or not started switches the helper back on only after
    #: this long (the owner may be editing the dates); 0 switches it on at once.
    debounce_minutes: int = 30


@dataclass(frozen=True)
class VacationSettings:
    """``climate_shadow.vacation`` of the service config (ADR-0010)."""

    enabled: bool = True
    start_entity: str = "input_datetime.climate_vacation_start"
    end_entity: str = "input_datetime.climate_vacation_end"
    #: Building guard (degC): the only minimum while the house is empty.  Not a comfort setting.
    guard_c: float = 12.0
    #: The rooms reach the return comfort this long before ``end``.
    ready_margin_minutes: int = 120
    #: A decision plans to the return once ``ready_at`` is this close.
    lookahead_hours: int = 48
    #: A stop of the service before the look-ahead leaves the heat pump as it is instead of writing
    #: the safe heating state (amendment 2027-01-02); a room below the guard still gets it.
    hold_at_shutdown: bool = True
    #: A longer window is invalid (a typo in a year, not a vacation).
    max_days: int = 60
    #: The comfort penalty of the slots from ``ready_at`` to the Return is this many times the
    #: normal one (soft, never infeasible): a shortfall at the return is essentially never optimal.
    return_penalty_factor: float = 10.0
    #: Recovery check (amendment 2026-12-03, :mod:`.recovery`): the warm-up must start by
    #: ``ready_at - recovery_factor * t_fast``, the fastest modelled warm-up times this margin.
    recovery_factor: float = 1.5
    #: The longest horizon the recovery check extends a decision to (whole hours, at most
    #: :data:`MAX_HORIZON_HOURS`).
    recovery_max_horizon_hours: int = 72
    #: The hot-water control's switch, held off during the absence (a write, live actuator only).
    dhw_switch: DhwSwitchSettings = DhwSwitchSettings()
    #: The model that plans while a vacation is active (ADR-0011): ``air_slab_walls`` (the
    #: three-node model, needs ``walls_prior``) or ``air_slab`` (the current model).  Rollback is
    #: ``air_slab``.
    model: str = "air_slab_walls"
    #: Id of the three-node model's prior (``analysis/v1/climate-walls/priors/<id>``); site
    #: specific.  ``None``: the current model plans (recorded as ``no_walls_prior``).
    walls_prior: str | None = None
    #: The weekly refit of ``ua``/``q0`` leaves the vacation days (Leave day to Return day
    #: inclusive) and this many local days after the Return out of its window: the day after the
    #: Return still carries the warm-up's heat in the slow walls (ADR-0011) and is no normal day.
    refit_settle_days: int = 1
    #: The refit needs this many valid days left in its window once the vacation days are out,
    #: else the last refit stays (``/status`` ``climate_shadow.refit_paused``).
    refit_min_days: int = 10

    def entities(self) -> tuple[str, ...]:
        if not self.enabled:
            return ()
        dhw = (self.dhw_switch.entity,) if self.dhw_switch.enabled else ()
        return (self.start_entity, self.end_entity, *dhw)


@dataclass(frozen=True)
class VacationWindow:
    """A valid window, UTC."""

    start: datetime
    end: datetime
    ready_at: datetime

    def key(self) -> tuple[str, str]:
        return (_iso(self.start), _iso(self.end))

    def absent(self, at: datetime) -> bool:
        """Inside ``[start, ready_at)``: nobody needs comfort."""
        return self.start <= at < self.ready_at

    def to_dict(self) -> dict[str, str]:
        return {"start": _iso(self.start), "end": _iso(self.end), "ready_at": _iso(self.ready_at)}


@dataclass(frozen=True)
class VacationRead:
    """What the helpers say at one instant: a valid, not yet ended window, or why there is none
    (``invalid_reason`` ``None``: nothing set, cancelled or already over)."""

    window: VacationWindow | None
    invalid_reason: str | None = None
    #: A rejected window's helper values (UTC), echoed so the owner sees what was rejected.
    rejected_start: datetime | None = None
    rejected_end: datetime | None = None


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def parse_helper(state: str | None, tz: ZoneInfo) -> datetime | None:
    """An ``input_datetime`` state (``YYYY-MM-DD HH:MM:SS``, or a date alone: local midnight) as
    an aware UTC instant; ``None`` for anything else."""
    if state is None:
        return None
    text = state.strip()
    if not text or text.lower() in ("unknown", "unavailable", "none"):
        return None
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=tz)
    return at.astimezone(UTC)


def read_window(
    start_state: str | None,
    end_state: str | None,
    *,
    tz: ZoneInfo,
    now: datetime,
    settings: VacationSettings,
) -> VacationRead:
    """The window the two helper states describe at *now* (``None`` state: the helper is missing
    or unavailable).  Valid when both parse, ``end > start``, ``end > now`` and the window is at
    most ``max_days`` long; ``start == end`` is the owner's cancel (no window, no reason)."""
    if not settings.enabled:
        return VacationRead(None, None)
    if start_state is None and end_state is None:
        return VacationRead(None, "helpers_unavailable")
    start, end = parse_helper(start_state, tz), parse_helper(end_state, tz)
    if start is None or end is None:
        return VacationRead(None, "unparseable")
    if end == start:
        return VacationRead(None, None)
    if end < start:
        return VacationRead(None, "end_before_start", start, end)
    if end - start > timedelta(days=settings.max_days):
        return VacationRead(None, "too_long", start, end)
    if end <= now:
        return VacationRead(None, None)
    ready_at = max(start, end - timedelta(minutes=settings.ready_margin_minutes))
    return VacationRead(VacationWindow(start, end, ready_at), None)


def hold_last(read: VacationRead, last: VacationWindow | None, now: datetime) -> VacationRead:
    """*read*, or the *last* valid window while the helpers are unavailable (a restarting Home
    Assistant must not end a vacation for one decision) and that window is not over."""
    if read.invalid_reason == "helpers_unavailable" and last is not None and last.end > now:
        return VacationRead(last, None)
    return read


def horizon_hours(
    window: VacationWindow | None, t0: datetime, base_hours: int, settings: VacationSettings
) -> int:
    """The decision's horizon: *base_hours*, or up to ``end + RETURN_TAIL_HOURS`` (whole hours,
    capped at :data:`MAX_HORIZON_HOURS`) once ``ready_at`` is within ``lookahead_hours``."""
    if window is None or window.end <= t0:
        return base_hours
    if window.ready_at - t0 > timedelta(hours=settings.lookahead_hours):
        return base_hours
    need = (window.end + timedelta(hours=RETURN_TAIL_HOURS) - t0).total_seconds() / 3600.0
    return int(min(MAX_HORIZON_HOURS, max(base_hours, math.ceil(need))))


def terminal_off(window: VacationWindow | None, t0: datetime, hours: int) -> bool:
    """A horizon that ends inside ``[start, ready_at)`` keeps no stored heat: coasting is the
    point of the absence."""
    if window is None:
        return False
    return window.absent(t0 + timedelta(hours=hours))


def apply_minimum(
    minimum: np.ndarray,
    slot_ends: list[datetime],
    window: VacationWindow | None,
    return_minimum: np.ndarray,
    guard_c: float,
) -> np.ndarray:
    """``(rooms, T)`` comfort minimum with the vacation applied (see the module).  *slot_ends* are
    the slots' end instants (the minimum is compared with the end-of-slot state), so the state at
    the Return itself (the slot ending at ``end``) carries the return comfort;
    *return_minimum* is :func:`return_minimum_at`'s ``(rooms,)`` vector."""
    out = np.array(minimum, dtype=float, copy=True)
    if window is None:
        return out
    for i, te in enumerate(slot_ends):
        if window.start <= te < window.ready_at:
            out[:, i] = guard_c
        elif window.ready_at <= te <= window.end:
            out[:, i] = return_minimum
    return out


def penalty_weights(
    slot_ends: list[datetime], window: VacationWindow | None, factor: float
) -> np.ndarray:
    """``(T,)`` multiplier of the comfort penalty per slot: *factor* for the slots from
    ``ready_at`` to the Return (the return comfort), 1 elsewhere."""
    out = np.ones(len(slot_ends))
    if window is None:
        return out
    for i, te in enumerate(slot_ends):
        if window.ready_at <= te <= window.end:
            out[i] = max(1.0, float(factor))
    return out


def return_minimum_at(minimum_at: Callable[[datetime], np.ndarray], end: datetime) -> np.ndarray:
    """The return comfort: the per-room maximum of the normal schedule's minimum (*minimum_at*
    takes the slot-end instant) at the Return and one slot before it.  A Return exactly at the
    end of the day window (the state of the last in-window slot) is still back in the day
    comfort, and one exactly at its start is too."""
    return np.maximum(minimum_at(end), minimum_at(end - _STEP))


def return_shortfall(
    minimum: Mapping[str, float], measured: Mapping[str, float | None]
) -> dict[str, float | None]:
    """Per room ``max(0, return minimum - measured)`` (K); ``None`` where the room has no usable
    reading or no known return minimum."""
    out: dict[str, float | None] = {}
    for room, temp in measured.items():
        low = minimum.get(room)
        out[room] = None if temp is None or low is None else max(0.0, float(low) - float(temp))
    return out


def recovery_start(
    window: VacationWindow | None, slot_start: datetime, heating: list[int]
) -> datetime | None:
    """The first planned heating slot (start instant) inside ``[start, ready_at)``: v1's warm-up
    start.  ``None`` when the plan heats nowhere in the absence within its horizon."""
    if window is None:
        return None
    for i, h in enumerate(heating):
        at = slot_start + i * _STEP
        if at >= window.ready_at:
            break
        if h and at >= window.start:
            return at
    return None


def phase(window: VacationWindow | None, now: datetime, recovery: datetime | None) -> str:
    """``none``, ``scheduled``, ``away``, ``recovery`` or ``ready`` at *now*."""
    if window is None or now >= window.end:
        return "none"
    if now < window.start:
        return "scheduled"
    if now < window.ready_at:
        return "recovery" if recovery is not None and now >= recovery else "away"
    return "ready"


def view(
    read: VacationRead,
    now: datetime,
    *,
    guard_c: float,
    recovery: datetime | None = None,
    return_minimum: Mapping[str, float] | None = None,
    planning_model: str | None = None,
    recovery_check: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The contract's vacation object (``inputs.vacation``, the summary's ``vacation``);
    *planning_model* is the model that planned the decision (ADR-0011), ``None`` when unknown
    (the summary read from the helpers); *recovery_check* is
    :meth:`.recovery.RecoveryCheck.to_dict` of the decision, when it ran."""
    w = read.window
    start = w.start if w else read.rejected_start
    end = w.end if w else read.rejected_end
    return {
        "phase": phase(w, now, recovery),
        "start": _iso(start) if start is not None else None,
        "end": _iso(end) if end is not None else None,
        "ready_at": _iso(w.ready_at) if w else None,
        "recovery_start": _iso(recovery) if w and recovery is not None else None,
        "guard_c": float(guard_c),
        "invalid_reason": read.invalid_reason,
        "return_minimum_c": {r: round(float(v), 2) for r, v in return_minimum.items()}
        if w and return_minimum
        else None,
        "planning_model": planning_model,
        "recovery_check": dict(recovery_check) if w and recovery_check else None,
    }


def window_from_view(obj: Mapping[str, Any] | None) -> VacationWindow | None:
    """The valid window a stored ``inputs.vacation`` object names (``None`` without one; a
    rejected window echoes ``start``/``end`` but has no ``ready_at``)."""
    if not isinstance(obj, Mapping) or not all(obj.get(k) for k in ("start", "end", "ready_at")):
        return None
    try:
        start = datetime.fromisoformat(str(obj["start"]))
        end = datetime.fromisoformat(str(obj["end"]))
        ready = datetime.fromisoformat(str(obj["ready_at"]))
    except ValueError:
        return None
    return VacationWindow(start, end, ready)
