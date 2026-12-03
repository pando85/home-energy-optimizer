"""The vacation hot-water switch (ADR-0010, amendment 2026-12-03): pure decision logic.

The AppDaemon hot-water control stops forcing hot-water cycles while its enable helper
(``input_boolean.appdaemon_dhw_enable``) is off, and the heat pump keeps the tank on its own
control.  During an absence that is the cheaper state, so the climate actuator switches the helper
**off at Leave** and **on again at ``ready_at``** (or when the window is cancelled or becomes
invalid for longer than the debounce).  The writes are **edge-triggered**, never repeated every
tick, so the owner's manual toggle during the trip sticks:

* Leave: at the first tick inside ``[start, ready_at)`` of a window whose ``start`` has not been
  handled, a switch that reads ``on`` is written ``off``; one that already reads ``off`` is the
  owner's choice and is left alone (it is never written ``on`` later).
* The state ``off_by_optimizer`` remembers that the optimizer switched it off.  Only then is the
  switch written ``on`` again: at ``ready_at``, or when the window has been cancelled, rejected or
  moved out of the absence for ``debounce`` (default 30 min).  A new Return (or ``ready_at``) with
  the same ``start`` is not a cancel: the switch stays off and is written ``on`` at the new
  ``ready_at``.  A window that is invalid for a moment (the owner editing the dates, one helper
  unknown) and valid again with the same ``start`` within the debounce writes nothing.  Valid again
  with a new ``start`` after the ``on`` was written is a new Leave edge.  A switch read ``on``
  while the optimizer holds it off means the owner switched it back on: the optimizer lets go (and
  writes nothing at ``ready_at``).
* An off write whose outcome is unknown (readback timeout, a crash between the write and the
  state file) is remembered as ``pending_start`` and resolved from what the switch reads next, so
  a restart can neither forget to switch it on nor write ``off`` twice.

No I/O, no clock: the actuator reads the helper, calls :func:`decide`, performs the action and
applies :attr:`Decision.after` once it is confirmed.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from battery_optimizer.climate.vacation import VacationWindow

__all__ = ["INTENDED", "REASONS", "Decision", "DhwSwitchState", "decide"]

#: The one-hot values of the intended-state gauge: ``none`` (the owner's control), ``off`` (held
#: off, or to be written off) and ``on`` (the switch is owed back).
INTENDED: tuple[str, ...] = ("none", "off", "on")
#: Why an action was taken or the state changed (fixed label set of the records).
REASONS: tuple[str, ...] = (
    "leave",
    "ready_at",
    "window_cleared",
    "window_changed",
    "already_off",
    "owner_override",
)


@dataclass(frozen=True)
class DhwSwitchState:
    """What survives a restart (``service/v1/state/climate_dhw_switch.json``)."""

    #: The optimizer switched the helper off and owes the ``on``.
    off_by_optimizer: bool = False
    #: ``start`` (UTC ISO) of the window whose Leave edge was handled.
    handled_start: str | None = None
    #: ``start`` of an off write that was begun and not yet seen on the helper.
    pending_start: str | None = None
    #: When the window stopped holding the absence (cancelled, invalid, not started) while the
    #: optimizer holds the switch off: the debounce runs from here.
    lost_since: str | None = None
    #: The switch-on is due (``ready_at`` passed): no debounce, even if the window is gone by the
    #: time a failed write is retried.
    due: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "version": 1,
            "off_by_optimizer": self.off_by_optimizer,
            "handled_start": self.handled_start,
            "pending_start": self.pending_start,
            "lost_since": self.lost_since,
            "due": self.due,
        }

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> DhwSwitchState:
        def text(key: str) -> str | None:
            value = raw.get(key)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"climate_dhw_switch state: {key} must be a string or null")
            return value

        off = raw.get("off_by_optimizer", False)
        if not isinstance(off, bool):
            raise ValueError("climate_dhw_switch state: off_by_optimizer must be a boolean")
        lost = text("lost_since")
        if lost is not None:
            datetime.fromisoformat(lost)  # a ValueError is the invalid-state signal
        due = raw.get("due", False)
        if not isinstance(due, bool):
            raise ValueError("climate_dhw_switch state: due must be a boolean")
        return cls(off, text("handled_start"), text("pending_start"), lost, due)


@dataclass(frozen=True)
class Decision:
    """One tick's verdict.  *state* holds the changes that need no write (to be kept); *action*
    is ``"off"``, ``"on"`` or ``None``; *after* is the state once the action is confirmed."""

    state: DhwSwitchState
    action: str | None = None
    reason: str | None = None
    after: DhwSwitchState | None = None
    #: One of :data:`INTENDED`.
    intended: str = "none"


def _iso(window: VacationWindow) -> str:
    return window.start.isoformat()


def decide(
    state: DhwSwitchState,
    window: VacationWindow | None,
    now: datetime,
    current: str | None,
    debounce: timedelta = timedelta(0),
) -> Decision:
    """The verdict for *current* (``"on"``, ``"off"`` or ``None`` for an unreadable helper) in
    the vacation *window* (``None``: none, cancelled or rejected) at *now*; *debounce* is how long
    a window that no longer holds the absence is waited out before the switch is written ``on``."""
    absent = window is not None and window.absent(now)
    start = _iso(window) if window is not None else None
    reason: str | None = None

    # An off write that was begun: the helper tells whether it landed.
    if state.pending_start is not None:
        if current is None:
            return _wait(state, absent)
        if current == "off":
            state = replace(
                state,
                off_by_optimizer=True,
                handled_start=state.pending_start,
                pending_start=None,
            )
        else:
            state = replace(state, pending_start=None)

    if absent:
        assert start is not None
        if state.off_by_optimizer:
            if current == "on":  # the owner switched it back on: let go
                state = replace(state, off_by_optimizer=False, lost_since=None, due=False)
                return Decision(state, reason="owner_override", intended="none")
            if state.lost_since is not None or state.due:  # the window is back: still owned
                state = replace(state, lost_since=None, due=False)
            return Decision(state, intended="off")
        if state.handled_start == start or current is None:
            return Decision(state, intended="none")
        if current == "off":  # the owner had it off already: leave it, never switch it on
            state = replace(state, handled_start=start)
            return Decision(state, reason="already_off", intended="none")
        begun = replace(state, pending_start=start)
        after = replace(state, off_by_optimizer=True, handled_start=start, pending_start=None)
        return Decision(begun, "off", "leave", after, "off")

    if state.off_by_optimizer:
        if current == "on":  # already back on (the owner, or a write whose state file was lost)
            state = replace(state, off_by_optimizer=False, lost_since=None, due=False)
            return Decision(state, reason="owner_override", intended="none")
        if window is not None and now >= window.ready_at:
            reason = "ready_at"  # the absence is over: no debounce
            state = replace(state, due=True)
        elif state.due:
            reason = "window_cleared" if window is None else "window_changed"
        else:  # cancelled, rejected, not started: wait it out, the owner may be editing the dates
            if state.lost_since is None:
                state = replace(state, lost_since=now.isoformat())
            if now - datetime.fromisoformat(state.lost_since) < debounce:
                return Decision(state, intended="off")
            reason = "window_cleared" if window is None else "window_changed"
        if current is None:
            return Decision(state, intended="on")
        after = replace(state, off_by_optimizer=False, lost_since=None, due=False)
        return Decision(state, "on", reason, after, "on")
    return Decision(state, intended="none")


def _wait(state: DhwSwitchState, absent: bool) -> Decision:
    """The helper is unreadable with an off write unresolved: nothing can be told yet."""
    return Decision(state, intended="off" if absent else "none")
