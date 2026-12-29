"""Tests for the DHW actuator (service/dhw_actuator.py)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from battery_optimizer.service.dhw_actuator import DhwActuator, DhwObservation

CET = timezone(timedelta(hours=1))


def _obs(
    now: datetime,
    *,
    force_on: bool = False,
    tank: float | None = 45.0,
    target: float | None = 50.0,
    appdaemon_on: bool = False,
    kill_off: bool = False,
) -> DhwObservation:
    return DhwObservation(
        now=now,
        force_switch_on=force_on,
        tank_temp=tank,
        tank_target=target,
        appdaemon_enable_on=appdaemon_on,
        kill_switch_off=kill_off,
    )


class TestDhwActuatorGates:
    def test_disabled_writes_nothing(self) -> None:
        act = DhwActuator(enabled=False, mode="live", max_duration_min=60, evening_window=(18, 22))
        now = datetime(2026, 12, 29, 2, 0, tzinfo=CET)
        rec = act.tick(_obs(now))
        assert rec["guard_state"] == "disabled"
        assert rec["write"] is None

    def test_kill_switch_blocks_writes(self) -> None:
        act = DhwActuator(enabled=True, mode="live", max_duration_min=60, evening_window=(18, 22))
        now = datetime(2026, 12, 29, 2, 0, tzinfo=CET)
        rec = act.tick(_obs(now, kill_off=True))
        assert rec["guard_state"] == "kill_switch"

    def test_appdaemon_enable_blocks_writes(self) -> None:
        act = DhwActuator(enabled=True, mode="live", max_duration_min=60, evening_window=(18, 22))
        now = datetime(2026, 12, 29, 2, 0, tzinfo=CET)
        rec = act.tick(_obs(now, appdaemon_on=True))
        assert rec["guard_state"] == "legacy_writer"

    def test_tank_at_target_no_force(self) -> None:
        act = DhwActuator(enabled=True, mode="live", max_duration_min=60, evening_window=(18, 22))
        now = datetime(2026, 12, 29, 2, 0, tzinfo=CET)
        rec = act.tick(_obs(now, tank=50.0, target=50.0))
        assert rec["guard_state"] == "tank_at_target"
        assert rec["write"] is None


class TestDhwActuatorWrites:
    def test_live_turns_on(self) -> None:
        act = DhwActuator(enabled=True, mode="live", max_duration_min=60, evening_window=(18, 22))
        now = datetime(2026, 12, 29, 2, 0, tzinfo=CET)
        rec = act.tick(_obs(now, tank=45.0, target=50.0))
        assert rec["write"]["action"] == "turn_on"
        assert rec["write"]["result"] == "ok"

    def test_dry_run_records(self) -> None:
        act = DhwActuator(
            enabled=True, mode="dry_run", max_duration_min=60, evening_window=(18, 22)
        )
        now = datetime(2026, 12, 29, 2, 0, tzinfo=CET)
        rec = act.tick(_obs(now, tank=45.0, target=50.0))
        assert rec["write"]["action"] == "turn_on"
        assert rec["write"]["result"] == "dry_run"

    def test_max_duration_turns_off(self) -> None:
        act = DhwActuator(enabled=True, mode="live", max_duration_min=60, evening_window=(0, 23))
        # First tick: turn on.
        t0 = datetime(2026, 12, 29, 2, 0, tzinfo=CET)
        act.tick(_obs(t0, tank=45.0, target=50.0))
        assert act.view().force_on is True
        # After 60 min: should turn off.
        t1 = t0 + timedelta(minutes=61)
        rec = act.tick(_obs(t1, tank=45.0, target=50.0))
        assert rec["write"]["action"] == "turn_off"
        assert rec["write"]["reason"] == "max_duration"

    def test_safe_state_on_kill_switch(self) -> None:
        act = DhwActuator(enabled=True, mode="live", max_duration_min=60, evening_window=(0, 23))
        t0 = datetime(2026, 12, 29, 2, 0, tzinfo=CET)
        act.tick(_obs(t0, tank=45.0, target=50.0))
        assert act.view().force_on is True
        # Kill switch: should turn off (safe state).
        t1 = t0 + timedelta(minutes=5)
        rec = act.tick(_obs(t1, tank=45.0, target=50.0, kill_off=True))
        assert rec["write"]["action"] == "turn_off"
        assert rec["write"]["reason"] == "safe_state"
        assert act.view().force_on is False

    def test_tank_above_target_turns_off(self) -> None:
        act = DhwActuator(enabled=True, mode="live", max_duration_min=60, evening_window=(0, 23))
        t0 = datetime(2026, 12, 29, 2, 0, tzinfo=CET)
        act.tick(_obs(t0, tank=45.0, target=50.0))
        assert act.view().force_on is True
        # Tank reaches target: should turn off.
        t1 = t0 + timedelta(minutes=30)
        rec = act.tick(_obs(t1, tank=50.0, target=50.0))
        assert rec["write"]["action"] == "turn_off"
        assert rec["write"]["reason"] == "tank_at_target"


class TestDhwActuatorView:
    def test_view_reports_state(self) -> None:
        act = DhwActuator(enabled=True, mode="live", max_duration_min=60, evening_window=(18, 22))
        v = act.view()
        assert v.enabled is True
        assert v.mode == "live"
        assert v.force_on is False
        assert v.writes_ok == 0
