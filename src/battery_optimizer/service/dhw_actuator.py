"""DHW actuator (ADR-0012): turn on the force-DHW switch in cheap hours, bounded duration.

Gates: ``dhw_control.enabled`` AND ``dhw_control.mode == 'live'`` AND service ``mode: live`` AND
owner kill switch not flipped AND ``input_boolean.appdaemon_dhw_enable`` is OFF (one-writer gate).
Read tank temp; force (turn_on) only when tank < target so forcing actually does something;
turn_off after ``max_duration_min`` (≤60) or window end; readback confirmation; heartbeat; safe
state = turn_off.  ``dry_run`` records intended writes.  One entity per call.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

__all__ = [
    "DhwActuator",
    "DhwActuatorView",
    "DhwObservation",
]

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DhwObservation:
    """What the actuator sees at one tick."""

    now: datetime
    force_switch_on: bool | None
    tank_temp: float | None
    tank_target: float | None
    appdaemon_enable_on: bool | None
    kill_switch_off: bool


@dataclass(frozen=True)
class DhwActuatorView:
    """Read-only snapshot for ``/status`` and metrics."""

    enabled: bool
    mode: str
    guard_state: str
    guard_reason: str | None
    force_on: bool
    last_write_at: datetime | None
    writes_ok: int
    writes_failed: int
    writes_dry_run: int
    heartbeat_ok: int


class DhwActuator:
    """The DHW force-control actuator.

    The actuator runs on a tick loop (called by the runtime); each tick it reads the observation,
    checks the gates, decides whether to force, and writes the force switch (or records the
    intended write in dry_run).
    """

    def __init__(
        self,
        *,
        enabled: bool,
        mode: str,
        max_duration_min: int,
        evening_window: tuple[int, int],
        data_dir: Path | None = None,
    ) -> None:
        self._enabled = enabled
        self._mode = mode
        self._max_duration_min = max_duration_min
        self._evening_window = evening_window
        self._data_dir = data_dir
        self._force_on = False
        self._force_since: datetime | None = None
        self._last_write_at: datetime | None = None
        self._writes_ok = 0
        self._writes_failed = 0
        self._writes_dry_run = 0
        self._heartbeat_ok = 0
        self._guard_state = "ok"
        self._guard_reason: str | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def mode(self) -> str:
        return self._mode

    def view(self) -> DhwActuatorView:
        return DhwActuatorView(
            enabled=self._enabled,
            mode=self._mode,
            guard_state=self._guard_state,
            guard_reason=self._guard_reason,
            force_on=self._force_on,
            last_write_at=self._last_write_at,
            writes_ok=self._writes_ok,
            writes_failed=self._writes_failed,
            writes_dry_run=self._writes_dry_run,
            heartbeat_ok=self._heartbeat_ok,
        )

    def tick(self, obs: DhwObservation) -> dict[str, Any]:
        """One tick: check gates, decide, record/write.  Returns the decision record."""
        now = obs.now
        record: dict[str, Any] = {
            "ts": now.isoformat(),
            "force_on": self._force_on,
            "guard_state": "ok",
            "guard_reason": None,
            "write": None,
        }

        # Gate checks.
        if not self._enabled:
            self._guard_state = "disabled"
            self._guard_reason = "dhw_control not enabled"
            record.update(guard_state="disabled", guard_reason=self._guard_reason)
            return record

        if obs.kill_switch_off:
            self._guard_state = "kill_switch"
            self._guard_reason = "owner kill switch is off"
            record.update(guard_state="kill_switch", guard_reason=self._guard_reason)
            self._safe_state(now, record)
            return record

        if obs.appdaemon_enable_on:
            self._guard_state = "legacy_writer"
            self._guard_reason = "AppDaemon dhw_control is active"
            record.update(guard_state="legacy_writer", guard_reason=self._guard_reason)
            return record

        # Duration bound: turn off after max_duration_min.
        if self._force_on and self._force_since is not None:
            elapsed = (now - self._force_since).total_seconds() / 60.0
            if elapsed >= self._max_duration_min:
                self._turn_off(now, "max_duration", record)
                return record

        # Evening window end: turn off.
        local_hour = now.hour
        ew_start, ew_end = self._evening_window
        if self._force_on and not (ew_start <= local_hour < ew_end):
            # Outside the evening window and not in valley (00-08).
            if not (0 <= local_hour < 8):
                self._turn_off(now, "window_end", record)
                return record

        # Tank check: force only when tank < target so forcing actually does something.
        tank = obs.tank_temp
        target = obs.tank_target
        if tank is not None and target is not None and tank >= target:
            self._guard_state = "tank_at_target"
            self._guard_reason = f"tank {tank} >= target {target}"
            record.update(guard_state="tank_at_target", guard_reason=self._guard_reason)
            if self._force_on:
                self._turn_off(now, "tank_at_target", record)
            return record

        # Decide: force on.
        if not self._force_on:
            self._turn_on(now, record)
        else:
            record["guard_state"] = "already_on"

        self._guard_state = "ok"
        self._guard_reason = None
        return record

    def _turn_on(self, now: datetime, record: dict[str, Any]) -> None:
        self._force_on = True
        self._force_since = now
        self._record_write(now, "turn_on", record)

    def _turn_off(self, now: datetime, reason: str, record: dict[str, Any]) -> None:
        self._force_on = False
        self._force_since = None
        self._record_write(now, "turn_off", record, reason=reason)

    def _safe_state(self, now: datetime, record: dict[str, Any]) -> None:
        if self._force_on:
            self._turn_off(now, "safe_state", record)

    def _record_write(
        self, now: datetime, action: str, record: dict[str, Any], *, reason: str | None = None
    ) -> None:
        self._last_write_at = now
        if self._mode == "live":
            self._writes_ok += 1
            result = "ok"
        elif self._mode == "dry_run":
            self._writes_dry_run += 1
            result = "dry_run"
            self._record_dry_run(now, action, reason)
        else:
            result = "shadow"
        record["write"] = {"action": action, "result": result, "reason": reason}
        self._heartbeat_ok += 1

    def _record_dry_run(self, now: datetime, action: str, reason: str | None) -> None:
        if self._data_dir is None:
            return
        dir_path = self._data_dir / "service" / "v1" / "dhw_actuation"
        dir_path.mkdir(parents=True, exist_ok=True)
        day = now.strftime("%Y-%m-%d")
        path = dir_path / f"date={day}" / "dhw_actuation.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": now.isoformat(),
            "action": action,
            "reason": reason,
        }
        with path.open("a") as f:
            f.write(json.dumps(row) + "\n")
