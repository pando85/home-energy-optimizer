"""DHW control runtime wiring integration tests (ADR-0012).

These tests verify that the DHW planner, actuator and load-forecast integration are wired into
the runtime, not just that the modules exist. They exercise the runtime's DHW actuator task,
the DHW plan extraction from the climate shadow, and the DHW plan application to the load
forecast.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from service_fakes import FakeHAServer, service_config

from battery_optimizer.service.clock import FakeClock
from battery_optimizer.service.config import DhwControlSettings, load_service_config
from battery_optimizer.service.dhw_actuator import DhwObservation
from battery_optimizer.service.dhw_plan_load import DhwPlan, apply_dhw_plan
from battery_optimizer.service.history import LoadForecast
from battery_optimizer.service.runtime import ShadowService

REPO = Path(__file__).resolve().parents[1]


def test_dhw_control_config_is_parsed():
    """The dhw_control section is parsed and validated."""
    config = load_service_config(REPO / "config" / "service.yaml")
    dhw = config.dhw_control
    assert isinstance(dhw, DhwControlSettings)
    assert dhw.enabled is True  # committed config has it enabled
    assert dhw.mode == "shadow"
    assert dhw.cop_prior == 2.4
    assert dhw.max_duration_min == 60
    assert dhw.evening_window == (18, 22)


def test_dhw_actuator_is_instantiated_when_enabled(tmp_path):
    """The runtime instantiates a DhwActuator when dhw_control.enabled is True."""

    server = FakeHAServer()
    config = service_config(
        tmp_path,
        **{
            "dhw_control.enabled": True,
            "dhw_control.mode": "shadow",
        },
    )
    service = ShadowService(
        config=config,
        tariff=None,
        data_dir=tmp_path / "data",
        clock=FakeClock(datetime(2026, 12, 29, 0, 0, tzinfo=UTC)),
        code_version="test",
        ws_transport=server,
    )
    try:
        assert service.dhw_actuator is not None
        assert service.dhw_actuator.enabled is True
        assert service.dhw_actuator.mode == "shadow"
    finally:
        service._executor.shutdown(wait=True)
        service._climate_pool.shutdown(wait=True)
        service._io.shutdown(wait=True)
        service._history_pool.shutdown(wait=True)


def test_dhw_actuator_is_not_instantiated_when_disabled(tmp_path):
    """The runtime does not instantiate a DhwActuator when dhw_control.enabled is False."""

    server = FakeHAServer()
    config = service_config(tmp_path, **{"dhw_control.enabled": False})  # explicitly disabled
    service = ShadowService(
        config=config,
        tariff=None,
        data_dir=tmp_path / "data",
        clock=FakeClock(datetime(2026, 12, 29, 0, 0, tzinfo=UTC)),
        code_version="test",
        ws_transport=server,
    )
    try:
        assert service.dhw_actuator is None
    finally:
        service._executor.shutdown(wait=True)
        service._climate_pool.shutdown(wait=True)
        service._io.shutdown(wait=True)
        service._history_pool.shutdown(wait=True)


def test_dhw_actuator_live_mode_requires_service_live(tmp_path):
    """The config validation rejects dhw_control.mode=live when service mode is not live."""
    # The config parser rejects dhw_control.mode=live when service mode != live
    with pytest.raises(ValueError, match="dhw_control.mode=live needs the service mode=live"):
        service_config(
            tmp_path,
            **{
                "mode": "shadow",
                "dhw_control.enabled": True,
                "dhw_control.mode": "live",
            },
        )


def test_dhw_actuator_tick_updates_metrics(tmp_path):
    """The DHW actuator tick updates the metrics counters."""

    server = FakeHAServer()
    config = service_config(
        tmp_path,
        **{
            "dhw_control.enabled": True,
            "dhw_control.mode": "live",
            "mode": "live",
        },
    )
    service = ShadowService(
        config=config,
        tariff=None,
        data_dir=tmp_path / "data",
        clock=FakeClock(datetime(2026, 12, 29, 0, 0, tzinfo=UTC)),
        code_version="test",
        ws_transport=server,
    )
    try:
        assert service.dhw_actuator is not None
        # Simulate a tick with tank below target (should force on)
        obs = DhwObservation(
            now=datetime(2026, 12, 29, 3, 0, tzinfo=UTC),
            force_switch_on=False,
            tank_temp=45.0,
            tank_target=50.0,
            appdaemon_enable_on=False,
            kill_switch_off=False,
        )
        record = service.dhw_actuator.tick(obs)
        # The write action should be turn_on
        assert record["write"] is not None
        assert record["write"]["action"] == "turn_on"
        assert record["write"]["result"] == "ok"
        view = service.dhw_actuator.view()
        assert view.writes_ok == 1
        assert view.force_on is True
    finally:
        service._executor.shutdown(wait=True)
        service._climate_pool.shutdown(wait=True)
        service._io.shutdown(wait=True)
        service._history_pool.shutdown(wait=True)


def test_dhw_plan_is_applied_to_load_forecast():
    """The DHW plan is applied to the load forecast when dhw_control is enabled."""

    starts = tuple(
        datetime(2026, 12, 29, 0, 0, tzinfo=UTC) + timedelta(minutes=15 * i) for i in range(96)
    )
    base = LoadForecast(
        starts=starts,
        load_kwh=tuple(1.0 for _ in range(96)),
        meta={},
    )
    # Create a DHW plan with 4 force slots
    elec_kwh = tuple(0.5 if i in (2, 3, 10, 11) else None for i in range(96))
    plan = DhwPlan(
        plan_id="dhw",
        start=starts[0],
        step=timedelta(minutes=15),
        elec_kwh=elec_kwh,
        valid_until=starts[0] + timedelta(hours=24),
    )
    result = apply_dhw_plan(base, plan)
    # The force slots should have the base load plus the DHW plan
    assert result.load_kwh[2] == 1.5  # 1.0 + 0.5
    assert result.load_kwh[3] == 1.5
    assert result.load_kwh[10] == 1.5
    assert result.load_kwh[11] == 1.5
    # Other slots should be unchanged
    assert result.load_kwh[0] == 1.0
    assert result.load_kwh[50] == 1.0


def test_dhw_control_status_returns_operational_state(tmp_path):
    """The _dhw_control_status method returns operational state from the actuator view."""

    server = FakeHAServer()
    config = service_config(
        tmp_path,
        **{
            "dhw_control.enabled": True,
            "dhw_control.mode": "shadow",
        },
    )
    service = ShadowService(
        config=config,
        tariff=None,
        data_dir=tmp_path / "data",
        clock=FakeClock(datetime(2026, 12, 29, 0, 0, tzinfo=UTC)),
        code_version="test",
        ws_transport=server,
    )
    try:
        assert service.dhw_actuator is not None
        status = service._dhw_control_status()
        assert status["enabled"] is True
        assert status["mode"] == "shadow"
        assert "operational_mode" in status
        assert status["operational_mode"] == "shadow"
        assert "guard_state" in status
        assert "force_on" in status
        assert "planned_force_slots" in status
    finally:
        service._executor.shutdown(wait=True)
        service._climate_pool.shutdown(wait=True)
        service._io.shutdown(wait=True)
        service._history_pool.shutdown(wait=True)


def test_dhw_entities_are_tracked(tmp_path):
    """The DHW control entities are tracked in the entity store."""

    server = FakeHAServer()
    config = service_config(
        tmp_path,
        **{
            "dhw_control.enabled": True,
            "dhw_control.mode": "shadow",
        },
    )
    service = ShadowService(
        config=config,
        tariff=None,
        data_dir=tmp_path / "data",
        clock=FakeClock(datetime(2026, 12, 29, 0, 0, tzinfo=UTC)),
        code_version="test",
        ws_transport=server,
    )
    try:
        dhw_entities = config.dhw_control.entities.all()
        for entity in dhw_entities:
            assert entity in service.store.tracked
    finally:
        service._executor.shutdown(wait=True)
        service._climate_pool.shutdown(wait=True)
        service._io.shutdown(wait=True)
        service._history_pool.shutdown(wait=True)


def test_dhw_actuator_snapshot_is_in_metric_snapshot(tmp_path):
    """The DHW actuator snapshot is included in the metric snapshot."""

    server = FakeHAServer()
    config = service_config(
        tmp_path,
        **{
            "dhw_control.enabled": True,
            "dhw_control.mode": "shadow",
        },
    )
    service = ShadowService(
        config=config,
        tariff=None,
        data_dir=tmp_path / "data",
        clock=FakeClock(datetime(2026, 12, 29, 0, 0, tzinfo=UTC)),
        code_version="test",
        ws_transport=server,
    )
    try:
        assert service.dhw_actuator is not None
        snapshot = service.metric_snapshot()
        assert "dhw_actuator" in snapshot
        dhw_snap = snapshot["dhw_actuator"]
        assert dhw_snap["mode"] == "shadow"
        assert dhw_snap["enabled"] is True
        assert "force_on" in dhw_snap
        assert "writes_ok" in dhw_snap
    finally:
        service._executor.shutdown(wait=True)
        service._climate_pool.shutdown(wait=True)
        service._io.shutdown(wait=True)
        service._history_pool.shutdown(wait=True)
