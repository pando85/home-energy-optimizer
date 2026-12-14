"""The climate plan's space heating in the battery load forecast (``planning.heat_pump_plan``)."""

from __future__ import annotations

import math
import re
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import numpy as np
import pytest
import yaml
from service_fakes import (
    REPO,
    TARIFF,
    TZ,
    FakeHAServer,
    flat_history,
    service_config,
    utc,
    write_service_config,
)

from battery_optimizer.service.clock import FakeClock
from battery_optimizer.service.config import HeatPumpPlanSettings, load_service_config
from battery_optimizer.service.history import LoadForecast, PrometheusHistory
from battery_optimizer.service.hp_plan_load import (
    CALIBRATION_OFF,
    SOURCE_LF0,
    SOURCE_RESIDUAL_PLUS_PLAN,
    HeatPumpPlan,
    PlanCalibration,
    apply_heat_pump_plan,
    calibrate,
    plan_from_record,
    residual_history,
)
from battery_optimizer.service.runtime import ShadowService

STEP = timedelta(minutes=15)
NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)
TODAY = NOW.date()
FIRST = datetime(2026, 12, 3, 12, 15, tzinfo=UTC)
ON = {"planning.heat_pump_plan.enabled": True}
OFF = {"planning.heat_pump_plan.enabled": False}
CAL = {"window_days": 3, "min_slots": 96, "min_factor": 0.7, "max_factor": 1.3}


def slots(first: datetime, n: int) -> list[datetime]:
    return [first + i * STEP for i in range(n)]


def hp_plan(start: datetime, elec, *, valid_until: datetime | None = None) -> HeatPumpPlan:
    return plan_from_record(
        "p1", start, STEP, list(elec), valid_until or start + timedelta(minutes=90)
    )


def forecast(starts, value: float) -> LoadForecast:
    return LoadForecast(tuple(starts), (value,) * len(starts), {"method": "m"})


# ---------------------------------------------------------------------------
# The pure composition
# ---------------------------------------------------------------------------


def test_the_plan_is_looked_up_by_slot_and_unknown_values_are_none():
    p = hp_plan(FIRST, [0.1, None, float("nan"), -0.2, True, 0.3])
    assert p.at(FIRST) == 0.1
    assert [p.at(FIRST + i * STEP) for i in range(1, 5)] == [None, None, None, None]
    assert p.at(FIRST + 5 * STEP) == 0.3
    assert p.at(FIRST - STEP) is None and p.at(FIRST + 6 * STEP) is None
    assert p.at(FIRST + timedelta(minutes=5)) is None  # off the plan's grid


def test_the_residual_history_takes_the_measured_heating_off_and_drops_unknown_slots():
    h = flat_history(TODAY, load_kwh=0.3)
    assert residual_history(h) is None  # no heat-pump history fetched
    hp = np.full(len(h.starts), 0.1)
    hp[:4] = np.nan
    r = residual_history(replace(h, heat_pump_kwh=hp))
    assert r is not None
    assert r.load_kwh[4:] == pytest.approx(0.2)
    assert not r.usable[:4].any() and r.usable[4:].all()
    assert residual_history(replace(h, heat_pump_kwh=np.full(len(h.starts), np.nan))) is None


def test_the_covered_slots_read_the_residual_plus_the_plan():
    starts = slots(FIRST, 4)
    out = apply_heat_pump_plan(
        forecast(starts, 0.3), forecast(starts, 0.2), hp_plan(FIRST, [0.0, 0.5, 0.1, 0.0])
    )
    assert out.load_kwh == pytest.approx((0.2, 0.7, 0.3, 0.2))
    rec = out.meta["heat_pump_plan"]
    assert rec["source"] == SOURCE_RESIDUAL_PLUS_PLAN and rec["reason"] is None
    assert (rec["slots_covered"], rec["slots_total"]) == (4, 4)
    assert rec["plan_id"] == "p1" and rec["planned_hp_kwh"] == pytest.approx(0.6)
    assert rec["lf0_kwh_replaced"] == pytest.approx(1.2)
    assert rec["forecast_kwh_covered"] == pytest.approx(1.4)
    assert out.meta["method"] == "m"  # the base record is kept


def test_a_partial_plan_covers_its_slots_and_the_rest_stay_lf0():
    starts = slots(FIRST, 6)
    plan = hp_plan(FIRST + STEP, [0.4, 0.4])  # starts one slot later, two slots long
    out = apply_heat_pump_plan(forecast(starts, 0.3), forecast(starts, 0.1), plan)
    assert out.load_kwh == pytest.approx((0.3, 0.5, 0.5, 0.3, 0.3, 0.3))
    rec = out.meta["heat_pump_plan"]
    assert rec["slots_covered"] == 2 and rec["slots_total"] == 6
    assert rec["first_covered"] == (FIRST + STEP).isoformat()
    assert rec["last_covered"] == (FIRST + 2 * STEP).isoformat()


def test_a_negative_residual_is_floored_at_zero():
    starts = slots(FIRST, 1)
    out = apply_heat_pump_plan(forecast(starts, 0.3), forecast(starts, -0.2), hp_plan(FIRST, [0.1]))
    assert out.load_kwh == (0.0,)


def test_without_a_plan_the_forecast_is_lf0_and_the_record_says_why():
    starts = slots(FIRST, 3)
    base = forecast(starts, 0.3)
    out = apply_heat_pump_plan(base, None, None, reason="plan_expired")
    assert out.load_kwh == base.load_kwh
    rec = out.meta["heat_pump_plan"]
    assert rec == {
        "source": SOURCE_LF0,
        "slots_total": 3,
        "slots_covered": 0,
        "reason": "plan_expired",
    }
    later = hp_plan(FIRST + timedelta(days=1), [0.5])
    out = apply_heat_pump_plan(base, forecast(starts, 0.1), later)
    assert out.load_kwh == base.load_kwh
    assert out.meta["heat_pump_plan"]["reason"] == "no_slot_covered"
    with pytest.raises(ValueError, match="other slots"):
        apply_heat_pump_plan(base, forecast(slots(FIRST, 2), 0.1), later)


def hp_history(hp_kwh: float = 0.1):
    h = flat_history(TODAY, load_kwh=0.3)
    return replace(h, heat_pump_kwh=np.full(len(h.starts), hp_kwh))


def executed(history, value, *, days: int = 3):
    """The last *days* days of *history* ran a live plan of *value* kWh per slot."""
    since = history.cutoff - timedelta(days=days)
    return {s: value for s in history.starts if s >= since}


def test_the_calibration_is_measured_over_planned_on_the_executed_slots():
    h = hp_history(0.1)
    cal = calibrate(h, executed(h, 0.125), **CAL)
    assert cal.reason is None
    assert cal.ratio == pytest.approx(0.8) and cal.factor == pytest.approx(0.8)
    assert cal.slots == 3 * 96
    assert cal.planned_kwh == pytest.approx(3 * 96 * 0.125)
    assert cal.measured_kwh == pytest.approx(3 * 96 * 0.1)
    assert (cal.window_start, cal.window_end) == (h.cutoff - timedelta(days=3), h.cutoff)
    rec = cal.record()
    assert rec["factor"] == 0.8 and rec["slots"] == 288
    assert rec["window_end"] == h.cutoff.isoformat()


def test_the_calibration_reads_only_its_window_and_known_usable_slots():
    h = hp_history(0.1)
    runs = executed(h, 0.2, days=10)  # older slots ran a plan too: out of the 3-day window
    # the oldest window day: half planned 0.05 (unknown heat counter), half no live plan
    day = h.cutoff - timedelta(days=3)
    hp = h.heat_pump_kwh.copy()
    usable = h.usable.copy()
    for i, s in enumerate(h.starts):
        if day <= s < day + timedelta(hours=12):
            hp[i] = np.nan
        elif day + timedelta(hours=12) <= s < day + timedelta(days=1):
            runs[s] = None
        elif day + timedelta(days=1) <= s < day + timedelta(days=1, hours=6):
            usable[i] = False  # a vacation day left out of the history
    cal = calibrate(replace(h, heat_pump_kwh=hp, usable=usable), runs, **CAL)
    assert cal.slots == 2 * 96 - 24
    assert cal.ratio == pytest.approx(0.5)


@pytest.mark.parametrize(("planned", "factor"), [(0.05, 1.3), (0.5, 0.7)])
def test_the_calibration_is_clamped(planned, factor):
    h = hp_history(0.1)
    cal = calibrate(h, executed(h, planned), **CAL)
    assert cal.ratio == pytest.approx(0.1 / planned)
    assert cal.factor == pytest.approx(factor) and cal.reason is None


def test_the_calibration_falls_back_to_one_without_enough_data():
    h = hp_history(0.1)
    few = calibrate(h, executed(h, 0.2, days=0.5), **CAL)  # 48 slots, fewer than 96
    assert (few.factor, few.reason, few.ratio, few.slots) == (1.0, "too_few_slots", None, 48)
    none = calibrate(h, {}, **CAL)
    assert (none.factor, none.reason, none.slots) == (1.0, "too_few_slots", 0)
    idle = calibrate(h, executed(h, 0.0), **CAL)  # the plan never heated
    assert (idle.factor, idle.reason) == (1.0, "no_planned_energy")
    no_hp = calibrate(flat_history(TODAY), executed(h, 0.2), **CAL)
    assert (no_hp.factor, no_hp.reason) == (1.0, "no_heat_pump_history")
    assert CALIBRATION_OFF.factor == 1.0 and CALIBRATION_OFF.reason == "disabled"


def test_the_calibration_factor_scales_the_planned_electricity():
    starts = slots(FIRST, 4)
    cal = PlanCalibration(0.8, None, ratio=0.8, slots=288, planned_kwh=36.0, measured_kwh=28.8)
    out = apply_heat_pump_plan(
        forecast(starts, 0.3),
        forecast(starts, 0.2),
        hp_plan(FIRST, [0.0, 0.5, 0.1, 0.0]),
        calibration=cal,
    )
    assert out.load_kwh == pytest.approx((0.2, 0.6, 0.28, 0.2))
    rec = out.meta["heat_pump_plan"]
    assert rec["planned_hp_kwh"] == pytest.approx(0.6)
    assert rec["applied_hp_kwh"] == pytest.approx(0.48)
    assert rec["calibration"] == cal.record()
    # without a plan the record still carries the calibration of the moment
    lf0 = apply_heat_pump_plan(forecast(starts, 0.3), None, None, reason="x", calibration=cal)
    assert lf0.load_kwh == pytest.approx((0.3,) * 4)
    assert lf0.meta["heat_pump_plan"]["calibration"]["factor"] == 0.8


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_the_switch_is_on_by_default_and_off_changes_the_hash(tmp_path):
    config = service_config(tmp_path)
    assert config.planning.heat_pump_plan == HeatPumpPlanSettings()
    assert config.planning.heat_pump_plan.enabled is True
    assert HeatPumpPlanSettings().heat_energy_entity == "sensor.aquarea_heat_energy_consumed"
    raw = yaml.safe_load((REPO / "config" / "service.yaml").read_text())
    assert raw["planning"]["heat_pump_plan"]["enabled"] is True
    off = service_config(tmp_path, **OFF)
    assert off.planning.heat_pump_plan.enabled is False
    assert off.config_hash() != config.config_hash()  # on, it changes the plans


@pytest.mark.parametrize(
    ("key", "value"),
    [("enabled", "yes"), ("heat_energy_entity", 3), ("heat_energy_entity", "switch.x")],
)
def test_a_bad_heat_pump_plan_setting_is_refused(tmp_path, key, value):
    path = write_service_config(tmp_path, **{f"planning.heat_pump_plan.{key}": value})
    with pytest.raises(ValueError, match="heat_pump_plan"):
        load_service_config(path)


def test_the_calibration_is_on_by_default_and_off_keeps_the_hash_of_before(tmp_path):
    hp = HeatPumpPlanSettings()
    assert hp.calibrate is True
    assert (hp.calibration_window_days, hp.calibration_min_slots) == (3, 96)
    assert (hp.calibration_min_factor, hp.calibration_max_factor) == (0.7, 1.3)
    raw = yaml.safe_load((REPO / "config" / "service.yaml").read_text())
    assert raw["planning"]["heat_pump_plan"]["calibrate"] is True
    config = service_config(tmp_path)
    assert config.planning.heat_pump_plan == hp
    off = service_config(tmp_path, **{"planning.heat_pump_plan.calibrate": False})
    assert off.config_hash() != config.config_hash()
    # off, the calibration keys leave the hash: it is the hash of the plan as planned
    off_other = service_config(
        tmp_path,
        **{
            "planning.heat_pump_plan.calibrate": False,
            "planning.heat_pump_plan.calibration_window_days": 5,
        },
    )
    assert off_other.config_hash() == off.config_hash()
    public = off.public_dict()["planning"]["heat_pump_plan"]
    public = {k: v for k, v in public.items() if not k.startswith("calib")}
    assert public == {
        "enabled": True,
        "heat_energy_entity": "sensor.aquarea_heat_energy_consumed",
    }


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("calibrate", "yes"),
        ("calibration_window_days", 0),
        ("calibration_window_days", 8),
        ("calibration_min_slots", 0),
        ("calibration_min_factor", 1.1),
        ("calibration_min_factor", 0),
        ("calibration_max_factor", 0.9),
        ("calibration_max_factor", "x"),
    ],
)
def test_a_bad_calibration_setting_is_refused(tmp_path, key, value):
    path = write_service_config(tmp_path, **{f"planning.heat_pump_plan.{key}": value})
    with pytest.raises(ValueError, match="heat_pump_plan"):
        load_service_config(path)


def test_an_unknown_heat_pump_plan_key_is_refused(tmp_path):
    path = write_service_config(tmp_path, **{"planning.heat_pump_plan.scale": 1.28})
    with pytest.raises(ValueError, match="unknown key"):
        load_service_config(path)


# ---------------------------------------------------------------------------
# In the service
# ---------------------------------------------------------------------------


def make_service(tmp_path, *, hp_kwh: float | None = 0.1, **overrides):
    service = ShadowService(
        config=service_config(tmp_path, **overrides),
        tariff=TARIFF,
        data_dir=tmp_path / "data",
        clock=FakeClock(NOW),
        code_version="test-sha",
        ws_transport=FakeHAServer(),
    )
    history = flat_history(TODAY, load_kwh=0.3)
    if hp_kwh is not None:
        history = replace(history, heat_pump_kwh=np.full(len(history.starts), hp_kwh))
    service.history = history
    return service


def shutdown(service):
    service._executor.shutdown(wait=True)
    service._climate_pool.shutdown(wait=True)
    service._io.shutdown(wait=True)
    service._history_pool.shutdown(wait=True)


def stub_climate(
    service,
    *,
    start=FIRST,
    elec=(0.5,) * 8,
    live=True,
    own=True,
    status="planned",
    valid_until=None,
    plan_id="p1",
    elec_id=None,
    not_following=None,
    executed_elec=None,
):
    plan = {
        "plan_id": plan_id,
        "status": status,
        "valid_until": (valid_until or NOW + timedelta(minutes=30)).isoformat(),
        "slots": {"start": start.isoformat(), "step_minutes": 15, "n": len(elec)},
    }
    service.climate = SimpleNamespace(
        plan=plan,
        plan_own=own,
        plan_elec=(elec_id or plan_id, tuple(elec)),
        executed_elec=executed_elec or {},
        recorded_windows=lambda: [],
        held_window=lambda read, now: None,
    )
    service.climate_mode = lambda: SimpleNamespace(effective="live" if live else "shadow")
    service.climate_not_following = lambda now: not_following


def test_switch_off_is_plain_lf0_byte_for_byte(tmp_path):
    service = make_service(tmp_path, **OFF)
    try:
        stub_climate(service)
        out = service.load_forecast(slots(FIRST, 12), NOW)
        assert out.load_kwh == pytest.approx((0.3,) * 12)
        assert "heat_pump_plan" not in out.meta
        assert service.metric_snapshot()["heat_pump_plan_load"] is None
    finally:
        shutdown(service)


def test_a_fresh_live_plan_covers_its_slots_and_the_rest_stay_lf0(tmp_path):
    service = make_service(tmp_path, **ON)
    try:
        stub_climate(service)  # 8 slots of 0.5 kWh from FIRST
        out = service.load_forecast(slots(FIRST, 12), NOW)
        # residual 0.3 - 0.1 = 0.2, plus the plan's 0.5; the four slots past the plan stay 0.3
        assert out.load_kwh == pytest.approx((0.7,) * 8 + (0.3,) * 4)
        rec = out.meta["heat_pump_plan"]
        assert rec["source"] == SOURCE_RESIDUAL_PLUS_PLAN
        assert (rec["slots_covered"], rec["slots_total"]) == (8, 12)
        assert rec["residual_usable_slots"] == len(service.history.starts)
    finally:
        shutdown(service)


def test_the_live_plan_is_scaled_by_the_calibration_of_its_executed_slots(tmp_path):
    service = make_service(tmp_path, **ON)
    try:
        # the last three days ran 0.125 kWh per slot planned against 0.1 measured: factor 0.8
        stub_climate(service, executed_elec=executed(service.history, 0.125))
        out = service.load_forecast(slots(FIRST, 12), NOW)
        assert out.load_kwh == pytest.approx((0.2 + 0.8 * 0.5,) * 8 + (0.3,) * 4)
        rec = out.meta["heat_pump_plan"]
        assert rec["calibration"]["factor"] == pytest.approx(0.8)
        assert rec["calibration"]["slots"] == 288 and rec["calibration"]["reason"] is None
        assert rec["applied_hp_kwh"] == pytest.approx(0.8 * rec["planned_hp_kwh"])
    finally:
        shutdown(service)


def test_without_executed_slots_or_with_calibration_off_the_plan_is_as_planned(tmp_path):
    service = make_service(tmp_path, **ON)
    try:
        stub_climate(service)  # no slot ran a live plan yet
        out = service.load_forecast(slots(FIRST, 12), NOW)
        assert out.load_kwh == pytest.approx((0.7,) * 8 + (0.3,) * 4)
        assert out.meta["heat_pump_plan"]["calibration"]["reason"] == "too_few_slots"
    finally:
        shutdown(service)
    service = make_service(tmp_path, **ON, **{"planning.heat_pump_plan.calibrate": False})
    try:
        stub_climate(service, executed_elec=executed(service.history, 0.125))
        out = service.load_forecast(slots(FIRST, 12), NOW)
        assert out.load_kwh == pytest.approx((0.7,) * 8 + (0.3,) * 4)
        assert out.meta["heat_pump_plan"]["calibration"] == CALIBRATION_OFF.record()
    finally:
        shutdown(service)


@pytest.mark.parametrize(
    ("stub", "reason"),
    [
        ({"live": False}, "climate_not_live"),
        ({"own": False}, "plan_not_from_this_process"),
        ({"valid_until": NOW}, "plan_expired"),
        ({"status": "skipped"}, "plan_not_planned"),
        ({"elec_id": "older"}, "no_plan_electricity"),
        ({"not_following": "actuator_write_failed"}, "actuator_write_failed"),
        ({"not_following": "actuator_fallback"}, "actuator_fallback"),
    ],
)
def test_an_unusable_plan_falls_back_to_lf0_and_says_why(tmp_path, stub, reason):
    service = make_service(tmp_path, **ON)
    try:
        stub_climate(service, **stub)
        out = service.load_forecast(slots(FIRST, 12), NOW)
        assert out.load_kwh == pytest.approx((0.3,) * 12)
        rec = out.meta["heat_pump_plan"]
        assert rec["source"] == SOURCE_LF0 and rec["reason"] == reason
        assert rec["slots_covered"] == 0
    finally:
        shutdown(service)


def test_no_climate_job_or_no_heat_pump_history_is_lf0(tmp_path):
    service = make_service(tmp_path, **ON)
    try:
        service.climate = None
        out = service.load_forecast(slots(FIRST, 4), NOW)
        assert out.meta["heat_pump_plan"]["reason"] == "climate_shadow_disabled"
    finally:
        shutdown(service)
    service = make_service(tmp_path, hp_kwh=None, **ON)
    try:
        stub_climate(service)
        out = service.load_forecast(slots(FIRST, 4), NOW)
        assert out.load_kwh == pytest.approx((0.3,) * 4)
        assert out.meta["heat_pump_plan"]["reason"] == "no_heat_pump_history"
    finally:
        shutdown(service)


def test_the_plan_record_reaches_the_snapshot_and_the_metrics(tmp_path):
    service = make_service(tmp_path, **ON)
    try:
        stub_climate(service)
        assert service.metric_snapshot()["heat_pump_plan_load"] == {}  # no plan yet
        assert service.status()["heat_pump_plan_load"] == {}
        gauge = "battery_optimizer_load_forecast_heat_pump_plan_slots"
        assert service.metrics.registry.get_sample_value(gauge, {}) == 0.0
        meta = service.load_forecast(slots(FIRST, 12), NOW).meta
        snapshot = SimpleNamespace(forecast_meta=meta, soc_frac=None)
        service.plans.append(SimpleNamespace(snapshot=snapshot))
        assert service.heat_pump_plan_view()["slots_covered"] == 8
        service.plans.clear()  # the fake plan is not a whole plan for the other views
        service.heat_pump_plan_view = lambda: meta["heat_pump_plan"]
        assert service.metrics.registry.get_sample_value(gauge, {}) == 8.0
        prefix = "battery_optimizer_load_forecast_heat_pump_plan_calibration"
        assert service.metrics.registry.get_sample_value(f"{prefix}_factor", {}) == 1.0
        assert service.metrics.registry.get_sample_value(f"{prefix}_ratio", {}) is None
        assert service.metrics.registry.get_sample_value(f"{prefix}_slots", {}) == 0.0
        stub_climate(service, executed_elec=executed(service.history, 0.125))
        meta = service.load_forecast(slots(FIRST, 12), NOW).meta
        assert service.metrics.registry.get_sample_value(f"{prefix}_factor", {}) == 0.8
        assert service.metrics.registry.get_sample_value(f"{prefix}_ratio", {}) == 0.8
        assert service.metrics.registry.get_sample_value(f"{prefix}_slots", {}) == 288.0
    finally:
        shutdown(service)


# ---------------------------------------------------------------------------
# The history fetch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fail", [False, True])
def test_the_history_fetches_the_heating_counter_and_survives_its_failure(fail):

    def handler(request: httpx.Request) -> httpx.Response:
        params = parse_qs(request.url.query.decode())
        query, at = params["query"][0], float(params["time"][0])
        if "aquarea" in query and fail:
            return httpx.Response(500, json={"status": "error"})
        window = int(re.search(r"\[(\d+)s\]", query).group(1))
        ts = [t for t in range(int(math.ceil((at - window) / 60)) * 60, int(at) + 1, 60)]
        rate = 0.1 if "aquarea" in query else 0.4  # kW
        if "energy" in query:
            values = [[t, str(1000 + rate / 3600 * (t - 1_790_000_000))] for t in ts]
        else:
            values = [[t, "0.2"] for t in ts]
        metric = {"__name__": "x", "entity": "e", "job": "home-assistant"}
        data = {"resultType": "matrix", "result": [{"metric": metric, "values": values}]}
        return httpx.Response(200, json={"status": "success", "data": data})

    history = PrometheusHistory(
        base_url="http://prom.test:9090",
        timeout_s=5,
        tz=TZ,
        window_days=2,
        grid_energy_entity="sensor.shellyem_main_channel_1_energy",
        price_entity="sensor.esios_pvpc",
        heat_pump_energy_entity="sensor.aquarea_heat_energy_consumed",
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    ).fetch(utc(2026, 10, 20, 9, 0), date(2026, 10, 20))
    assert history.usable.mean() > 0.95  # the gross history counts either way
    if fail:
        assert history.heat_pump_kwh is None
        assert any("heat-pump history unavailable" in n for n in history.notes)
    else:
        assert len(history.heat_pump_kwh) == len(history.starts)
        assert np.nanmedian(history.heat_pump_kwh) == pytest.approx(0.025, rel=1e-3)
        assert history.summary()["heat_pump_usable_slots"] > 0.95 * len(history.starts)
