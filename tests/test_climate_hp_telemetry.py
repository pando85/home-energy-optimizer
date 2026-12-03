"""Freshness of the heat pump's telemetry in the live climate decision (ADR-0010 amendment)."""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
from climate_shadow_fakes import CCFG, MPC, SETTINGS, SITE, FakeSamples, house, prior, utc

from battery_optimizer.climate import hp_telemetry, shadow
from battery_optimizer.features import RawSeries, slot_edges_us
from battery_optimizer.service.climate_shadow import ClimateShadowJob
from battery_optimizer.service.config import ClimateShadowSettings
from battery_optimizer.service.metrics import _climate_families
from battery_optimizer.service.sink import ShadowSink, iter_records

RULE = hp_telemetry.TelemetryRule(entities=("sensor.aquarea_a", "sensor.aquarea_b"))
T0 = utc(2026, 11, 26, 10)


def _last_updated(start: datetime, end: datetime, frozen_at: datetime | None, every_s: int = 300):
    """A ``last_updated`` series scraped every minute: re-stamped every *every_s* until *frozen_at*
    (the bridge stops publishing), the last stamp held after it."""
    t = np.arange(int(start.timestamp()), int(end.timestamp()), 60, dtype=np.int64)
    stamp = t - t % every_s
    if frozen_at is not None:
        cut = int(frozen_at.timestamp())
        stamp = np.where(t >= cut, cut - cut % every_s, stamp)
    return t * 1_000_000, stamp.astype(float)


def _series(entity: str, t_us: np.ndarray, values: np.ndarray) -> RawSeries:
    return RawSeries(entity, hp_telemetry.METRIC, "", t_us, values)


def test_the_age_is_the_newest_last_updated_at_each_slot_end():
    start = T0 - timedelta(hours=2)
    edges = slot_edges_us(start, T0)
    t_a, v_a = _last_updated(start, T0, T0 - timedelta(hours=1))  # frozen an hour ago
    t_b, v_b = _last_updated(start, T0, None, every_s=600)  # alive, re-stamped every 10 min
    series = {hp_telemetry.source_key("sensor.aquarea_a"): _series("a", t_a, v_a)}
    age_a = hp_telemetry.slot_age_s(series, RULE, edges)
    assert age_a[-1] == 3600.0  # T0 minus the frozen stamp
    series[hp_telemetry.source_key("sensor.aquarea_b")] = _series("b", t_b, v_b)
    age = hp_telemetry.slot_age_s(series, RULE, edges)
    assert np.all(age <= 600.0)  # the freshest entity wins
    assert np.isnan(hp_telemetry.slot_age_s({}, RULE, edges)).all()  # nothing known: no age


def test_a_slot_is_stale_only_above_the_limit_and_never_when_unknown():
    age = np.array([np.nan, 0.0, 1800.0, 1800.5, 7200.0])
    assert hp_telemetry.stale(age, RULE).tolist() == [False, False, False, True, True]


def test_the_summary_reads_the_age_at_the_decision_and_counts_the_window():
    age = np.array([60.0, 2000.0, 2900.0, 3800.0, np.nan])
    view = hp_telemetry.summary(age, 4, RULE, 3)
    assert view == {"age_s": 3800.0, "max_age_s": 1800.0, "stale": True, "stale_slots": 3}
    view = hp_telemetry.summary(np.array([60.0, np.nan]), 2, RULE, 192)
    assert view["age_s"] is None and not view["stale"] and view["stale_slots"] == 0


def test_the_mask_makes_only_the_heat_pump_signals_unknown():
    start = T0 - timedelta(days=1)
    series = house(start, T0 + timedelta(minutes=5))
    end = T0 + timedelta(hours=24)
    n = len(slot_edges_us(start, end)) - 1
    stale = np.zeros(n, dtype=bool)
    stale[80:90] = True
    raw = shadow.build_live_data(series, start=start, end=end, config=CCFG, site=SITE)
    masked = shadow.build_live_data(
        series, start=start, end=end, config=CCFG, site=SITE, stale=stale
    )
    assert np.isfinite(raw.q_heat_kw[80:90]).all() and np.isnan(masked.q_heat_kw[80:90]).all()
    assert np.isnan(masked.t_out[80:90]).all()
    np.testing.assert_array_equal(masked.q_heat_kw[:80], raw.q_heat_kw[:80])
    np.testing.assert_array_equal(masked.t_air, raw.t_air)  # the thermostats are not the unit's


def test_the_job_fetches_the_last_updated_series_of_the_rule():
    src = shadow.live_sources("sensor.esios_pvpc", RULE)
    key = hp_telemetry.source_key("sensor.aquarea_a")
    assert src[key] == ("sensor.aquarea_a", hp_telemetry.METRIC)
    off = hp_telemetry.TelemetryRule(enabled=False)
    assert not any(k.startswith("hp_last_updated:") for k in shadow.live_sources(None, off))


def test_the_default_entities_are_the_unit_s():
    assert all(e.startswith(hp_telemetry.HEAT_PUMP_PREFIXES) for e in hp_telemetry.DEFAULT_ENTITIES)


class _FrozenBridge(FakeSamples):
    """The synthetic house plus the telemetry's ``last_updated``, frozen from *frozen_at*."""

    def __init__(self, start, end, frozen_at):
        super().__init__(start, end)
        t, v = _last_updated(start, end, frozen_at)
        for entity in hp_telemetry.DEFAULT_ENTITIES:
            self.data[hp_telemetry.source_key(entity)] = _series(entity, t, v)


def _job(tmp_path, samples):
    return ClimateShadowJob(
        settings=ClimateShadowSettings(enabled=True, prior="aaaaaa"),
        climate_config=CCFG,
        mpc_config=MPC,
        prior=prior(),
        site=SITE,
        sink=ShadowSink(tmp_path),
        data_dir=tmp_path,
        samples=samples,
        code_version="test",
        plan_settings=SETTINGS,
    )


def _decisions(tmp_path):
    return list(iter_records(tmp_path, "climate_decisions", utc(2026, 10, 1), utc(2027, 1, 1)))


def test_a_frozen_bridge_stops_the_plan_and_is_recorded(tmp_path):
    """The bridge froze while HA kept the values (2026-11-26): no plan on them."""
    start = T0 - timedelta(days=12)
    fresh = _job(tmp_path / "fresh", _FrozenBridge(start, T0 + timedelta(days=1), None))
    assert fresh.run_once(T0 + timedelta(minutes=10), shadow.LiveInputs("legacy"))["status"] == (
        "planned"
    )
    (rec,) = _decisions(tmp_path / "fresh")
    assert rec["inputs"]["heat_pump_telemetry"]["stale"] is False
    assert rec["inputs"]["heat_pump_telemetry"]["stale_slots"] == 0
    assert not fresh.heat_pump_stale

    frozen_at = T0 - timedelta(hours=3)
    job = _job(tmp_path / "frozen", _FrozenBridge(start, T0 + timedelta(days=1), frozen_at))
    summary = job.run_once(T0 + timedelta(minutes=10), shadow.LiveInputs("legacy"))
    assert summary["status"] == "no_state"  # the unit's inputs are unknown: no observer state
    (rec,) = _decisions(tmp_path / "frozen")
    view = rec["inputs"]["heat_pump_telemetry"]
    assert view["stale"] is True and view["age_s"] >= 3 * 3600
    assert view["stale_slots"] == 10  # 3 h minus the 30 min limit
    assert job.heat_pump_stale
    snap = job.snapshot()
    assert snap["heat_pump_telemetry_age_s"] == view["age_s"]
    gauges = {f.name: f for f in _climate_families(snap)}
    (sample,) = gauges["battery_optimizer_climate_heat_pump_telemetry_age_seconds"].samples
    assert sample.value == view["age_s"]


def test_a_freeze_shorter_than_the_limit_changes_nothing(tmp_path):
    start = T0 - timedelta(days=12)
    job = _job(tmp_path, _FrozenBridge(start, T0 + timedelta(days=1), T0 - timedelta(minutes=20)))
    assert job.run_once(T0 + timedelta(minutes=10), shadow.LiveInputs("legacy"))["status"] == (
        "planned"
    )
    (rec,) = _decisions(tmp_path)
    assert rec["inputs"]["heat_pump_telemetry"]["stale"] is False
