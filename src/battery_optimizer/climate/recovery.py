"""Recovery check of a vacation (ADR-0010, amendment 2026-12-03 (recovery check)).

Pure functions, no I/O.  At every decision inside ``[start, ready_at)`` the **fastest warm-up**
from the decision's observer state is simulated with the plan's own model and inputs
(:func:`fastest_warmup_hours`): heating in every slot the plan may heat (not in DHW slots), at the
highest water level the plan may choose in each slot, the valve cap on the setpoints the plan
reads (with the run logic: every valve shut, no heat), the decision's outdoor forecast and its
last value held beyond it.  ``t_fast`` is the time until every room is at its return comfort
(:func:`.vacation.return_minimum_at`).  With ``latest_start = ready_at - recovery_factor * t_fast``
and ``slack = latest_start - now`` (:func:`check`):

* when the return is beyond the look-ahead and the look-ahead would begin too late
  (``latest_start < ready_at - lookahead_hours``), the horizon is extended to the return, at most
  to ``recovery_max_horizon_hours``, as long as that covers ``ready_at`` (:func:`plan_horizon`);
* when no horizon up to that cap covers ``ready_at`` yet and ``slack <= 0``, the warm-up is **due
  now**: the plan's return comfort (and its weight) applies from the decision on
  (:func:`planning_window`), so the plan heats towards it at once, and again every hour while the
  slack stays at or below zero.

The factor is a planning margin.  Whether the return comfort can still be reached at all is the
**margin** ``(ready_at - now) - t_fast`` (factor 1): negative when even heating at full from now
would arrive late, which a plan that starts its warm-up by its own model never needs.

The check reads the plan's decision inputs (``mpc_replay.decision_inputs``: the model, the
observer state, the exogenous series and the DHW mask) through one function (:func:`check`), so a
different planning model for vacations changes the plan and the check together.  A warm-up that
does not reach the return comfort within :data:`SIM_HOURS` is **unreachable**: no ``t_fast``, the
slack is ``-inf`` (it never fits).  Without an observer state there is no check at all, never a
comfortable value.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np

from battery_optimizer.climate import vacation
from battery_optimizer.climate.mpc_model import Exogenous, MpcModel, water_levels

__all__ = [
    "SIM_HOURS",
    "TOLERANCE_K",
    "RecoveryCheck",
    "check",
    "extend_exogenous",
    "extended_hours",
    "fastest_warmup_hours",
    "plan_horizon",
    "planning_window",
]

#: The fastest warm-up is simulated this long; one that does not finish is unreachable.
SIM_HOURS = 168
#: A room within this of its return comfort counts as there (the approach is asymptotic).
TOLERANCE_K = 0.05
_STEP_H = 0.25
_SLOTS_PER_DAY = 96


@dataclass(frozen=True)
class RecoveryCheck:
    """One decision's recovery check (``inputs.vacation.recovery_check``)."""

    #: Hours of the fastest warm-up from the decision; ``None`` when unreachable.
    t_fast_hours: float | None
    #: ``ready_at - factor * t_fast``; ``None`` when unreachable.
    latest_start: datetime | None
    #: ``latest_start - now`` in hours (negative: late); ``-inf`` when unreachable.
    slack_hours: float
    factor: float
    #: ``(ready_at - now) - t_fast`` in hours (factor 1; negative: full heating from now arrives
    #: late); ``-inf`` when unreachable.
    margin_hours: float = -math.inf
    #: The decision's horizon was extended to the return.
    horizon_extended: bool = False
    #: No horizon up to the cap covers ``ready_at`` and the slack is gone: heat towards the return
    #: comfort now.
    warmup_due_now: bool = False

    @property
    def reachable(self) -> bool:
        return self.t_fast_hours is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "t_fast_hours": None if self.t_fast_hours is None else round(self.t_fast_hours, 2),
            "latest_start": None
            if self.latest_start is None
            else self.latest_start.astimezone(UTC).isoformat(),
            "slack_hours": round(self.slack_hours, 2) if math.isfinite(self.slack_hours) else None,
            "margin_hours": round(self.margin_hours, 2)
            if math.isfinite(self.margin_hours)
            else None,
            "reachable": self.reachable,
            "factor": float(self.factor),
            "horizon_extended": bool(self.horizon_extended),
            "warmup_due_now": bool(self.warmup_due_now),
        }


def extend_exogenous(
    ex: Exogenous, dhw: np.ndarray, t_out: np.ndarray
) -> tuple[Exogenous, np.ndarray]:
    """*ex* and the DHW mask *dhw* over ``len(t_out)`` slots: the given outdoor series, and beyond
    the horizon of *ex* its last day repeated (sun, calendar, setpoints, DHW)."""
    h, n = ex.length, int(np.asarray(t_out).size)
    idx = np.arange(n)
    period = min(_SLOTS_PER_DAY, h)
    beyond = idx >= h
    idx[beyond] = h - period + (idx[beyond] - h) % period
    out = Exogenous(
        t_out=np.asarray(t_out, float),
        solar=np.asarray(ex.solar, float)[idx],
        diurnal=np.asarray(ex.diurnal, float)[idx],
        local_hour=np.asarray(ex.local_hour)[idx],
        setpoints=np.asarray(ex.setpoints, float)[:, idx],
    )
    return out, np.asarray(dhw, bool)[idx]


def fastest_warmup_hours(
    model: MpcModel,
    x0: np.ndarray,
    ex: Exogenous,
    dhw: np.ndarray,
    settings,
    target: np.ndarray,
) -> float | None:
    """Hours until every room is within :data:`TOLERANCE_K` of *target* (``(rooms,)``) when the
    plan heats every non-DHW slot of *ex* at its highest water level (*settings* is the plan's
    :class:`.mpc.PlanSettings`); 0 when already there, ``None`` when not within *ex*."""
    water, _ = water_levels(
        ex.t_out, settings.curve, settings.offsets, settings.water_min, settings.water_max
    )
    on = (~np.asarray(dhw, bool)).astype(float)
    xs, _q = model.simulate(np.asarray(x0, float), on, water.max(axis=1), ex)
    c, off = model.room_outputs(ex.local_hour)
    goal = np.asarray(target, float) - TOLERANCE_K
    if (xs[0] @ c.T + off[:, 0] >= goal).all():
        return 0.0
    temps = xs[1:] @ c.T + off.T  # (T, rooms): the state at the end of each slot
    hit = np.flatnonzero((temps >= goal[None, :]).all(axis=1))
    return float((hit[0] + 1) * _STEP_H) if hit.size else None


def check(
    inp: dict[str, Any] | None,
    settings,
    target: np.ndarray,
    t_out: np.ndarray,
    window: vacation.VacationWindow,
    now: datetime,
    factor: float,
) -> RecoveryCheck | None:
    """The recovery check of a decision from its plan inputs *inp* (``decision_inputs``; ``None``
    without an observer state: no check).  *t_out* is the outdoor series of :data:`SIM_HOURS`
    from the decision (the plan's forecast, its last value held beyond)."""
    if inp is None or not np.isfinite(np.asarray(inp["x0"], float)).all():
        return None
    if not np.isfinite(t_out).all() or not np.isfinite(target).all():
        return None
    ex, dhw = extend_exogenous(inp["ex"], inp["dhw"], t_out)
    t_fast = fastest_warmup_hours(inp["model"], inp["x0"], ex, dhw, settings, target)
    if t_fast is None:
        return RecoveryCheck(None, None, -math.inf, float(factor))
    latest = window.ready_at - timedelta(hours=float(factor) * t_fast)
    left = (window.ready_at - now).total_seconds() / 3600.0
    return RecoveryCheck(
        t_fast, latest, (latest - now).total_seconds() / 3600.0, float(factor), left - t_fast
    )


def plan_horizon(
    window: vacation.VacationWindow,
    t0: datetime,
    hours: int,
    chk: RecoveryCheck,
    settings: vacation.VacationSettings,
) -> RecoveryCheck:
    """*chk* with ``horizon_extended`` or ``warmup_due_now`` decided for the decision at *t0*
    whose look-ahead horizon is *hours* (see the module); the new horizon is
    :func:`extended_hours`."""
    lead = timedelta(hours=settings.lookahead_hours)
    if window.ready_at - t0 <= lead:  # the look-ahead already plans to the return
        return chk
    if chk.latest_start is not None and chk.latest_start >= window.ready_at - lead:
        return chk  # the look-ahead begins in time
    if t0 + timedelta(hours=extended_hours(window, t0, hours, settings)) >= window.ready_at:
        return replace(chk, horizon_extended=True)
    return replace(chk, warmup_due_now=chk.slack_hours <= 0.0)


def extended_hours(
    window: vacation.VacationWindow, t0: datetime, hours: int, settings: vacation.VacationSettings
) -> int:
    """The horizon to the return (``end + RETURN_TAIL_HOURS``, whole hours), at most
    ``recovery_max_horizon_hours`` and at least *hours*."""
    need = (window.end + timedelta(hours=vacation.RETURN_TAIL_HOURS) - t0).total_seconds() / 3600
    cap = min(int(settings.recovery_max_horizon_hours), vacation.MAX_HORIZON_HOURS)
    return int(max(hours, min(cap, math.ceil(need))))


def planning_window(
    window: vacation.VacationWindow, t0: datetime, chk: RecoveryCheck | None
) -> vacation.VacationWindow:
    """The window the plan's comfort minimum reads: *window*, or with the warm-up due now, the
    return comfort from *t0* on (``ready_at = t0``)."""
    if chk is not None and chk.warmup_due_now:
        return vacation.VacationWindow(window.start, window.end, max(window.start, t0))
    return window
