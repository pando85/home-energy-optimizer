"""Section B of the climate preregistration: the new regime against S3 (synthetic data only)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from climate_shadow_fakes import CCFG, SITE, house

from battery_optimizer.climate import regime_gate as rg
from battery_optimizer.climate import shadow
from battery_optimizer.features import RawSeries

PREREG = Path(__file__).resolve().parents[1] / "docs/planning/climate-preregistration-2026-27.md"


def test_thresholds_match_the_preregistration():
    text = PREREG.read_text()
    assert "at most 10% of the day-window time" in text
    assert rg.COMFORT_DAY_MAX_SHARE == 0.10
    assert "at most 3% of all time" in text
    assert rg.COMFORT_FLOOR_MAX_SHARE == 0.03
    assert "at most +20% against the S3 band-matched baseline" in text
    assert rg.KWH_PER_HDD_MAX_RATIO == 1.20
    assert "median at most 20" in text
    assert rg.MEDIAN_STARTS_MAX == 20
    assert "never above 50 degC" in text
    assert rg.TANK_MAX_C == 50.0
    assert "base 15 degC" in text
    assert rg.HDD_BASE_C == 15.0
    assert "At least **4 weeks of valid heating days**" in text
    assert rg.MIN_VALID_DAYS == 28
    assert "below 4, 4 to 8, 8 to 12 and 12 degC and above" in text
    assert rg.BAND_EDGES_C == (4.0, 8.0, 12.0)
    assert "fewer than\n10 days in either regime is pooled" in text
    assert rg.MIN_BAND_DAYS == 10


def _row(day: date, t_out: float, kwh_per_hdd: float, **kw) -> rg.DayRow:
    hdd = max(0.0, 15.0 - t_out)
    base = {
        "valid": True,
        "starts": 8.0,
        "tank_max_c": 49.0,
        "dhw_heater_h": 0.0,
        "rooms": {
            room: rg.RoomDay(known=96, window=40 if room == "hall_kitchen" else 0)
            for room in rg.THERMOSTAT_ROOMS
        },
    }
    base.update(kw)
    return rg.DayRow(day=day, t_out_c=t_out, e_heat_kwh=kwh_per_hdd * hdd, **base)


def _days(first: date, n: int, t_out: float, rate: float, **kw) -> list[rg.DayRow]:
    return [_row(first + timedelta(days=i), t_out, rate, **kw) for i in range(n)]


GO_LIVE = date(2026, 11, 18)
NEW0 = GO_LIVE + timedelta(days=7)


def test_bands_are_pooled_with_the_warmer_neighbour():
    assert rg._pool([12, 12, 12, 12], [10, 10, 10, 10]) == [(0, 0), (1, 1), (2, 2), (3, 3)]
    assert rg._pool([12, 3, 15, 12], [10, 10, 10, 10]) == [(0, 0), (1, 2), (3, 3)]
    # the warmest band pools with its colder neighbour
    assert rg._pool([12, 12, 12, 2], [10, 10, 10, 10]) == [(0, 0), (1, 1), (2, 3)]
    assert rg._pool([3, 3, 3, 3], [1, 1, 1, 1]) == [(0, 3)]


def test_band_matching_compares_each_band_on_the_new_degree_days():
    # S3: cold days at 0.6 kWh/HDD, mild days at 1.0; the new regime is 10% above in both bands
    # but has mostly cold days: a band-free ratio would read it as cheaper
    legacy = _days(date(2025, 12, 1), 20, 2.0, 0.6) + _days(date(2026, 1, 1), 20, 10.0, 1.0)
    new = _days(NEW0, 30, 2.0, 0.66) + _days(NEW0 + timedelta(days=30), 10, 10.0, 1.1)
    eff = rg.band_ratio(legacy, new)
    assert eff["ratio"] == pytest.approx(1.10)
    naive = sum(r.e_heat_kwh for r in new) / sum(r.hdd for r in new)
    naive /= sum(r.e_heat_kwh for r in legacy) / sum(r.hdd for r in legacy)
    assert naive < 1.0
    assert [b["used"] for b in eff["bands"]] == [True, True]


def test_a_quiet_season_is_a_go_and_a_cold_room_is_a_no_go():
    legacy = _days(date(2025, 12, 1), 40, 6.0, 0.7)
    new = _days(NEW0, 30, 6.0, 0.75)
    report = rg.evaluate(legacy, new, go_live=GO_LIVE)
    assert report["verdict"] == "GO", report
    assert report["new_valid_days"] == 30
    assert report["not_evaluable"] == ["dhw_window_share"]
    names = {c["name"]: c["status"] for c in report["criteria"]}
    assert names["day_min_hall_kitchen"] == "PASS"
    assert "day_min_bedroom" not in names  # day minimum not above the floor: not evaluated
    assert "Verdict: GO" in rg.render_markdown(report)

    cold = {
        room: rg.RoomDay(known=96, below_floor=5 if room == "office_t" else 0)
        for room in rg.THERMOSTAT_ROOMS
    }
    new_cold = _days(NEW0, 30, 6.0, 0.75, rooms=cold)
    report = rg.evaluate(legacy, new_cold, go_live=GO_LIVE)
    assert report["verdict"] == "NO-GO"
    failed = [c["name"] for c in report["criteria"] if c["status"] == "FAIL"]
    assert failed == ["floor_office_t"]


@pytest.mark.parametrize(
    ("kw", "rate", "failed"),
    [
        ({"starts": 25.0}, 0.75, "starts_median"),
        ({"tank_max_c": 51.0}, 0.75, "tank_max"),
        ({"dhw_heater_h": 1.0}, 0.75, "dhw_heater_hours"),
        ({}, 0.9, "kwh_per_hdd"),
    ],
)
def test_each_machine_and_energy_criterion_can_fail(kw, rate, failed):
    legacy = _days(date(2025, 12, 1), 40, 6.0, 0.7)
    report = rg.evaluate(legacy, _days(NEW0, 30, 6.0, rate, **kw), go_live=GO_LIVE)
    assert report["verdict"] == "NO-GO"
    assert [c["name"] for c in report["criteria"] if c["status"] == "FAIL"] == [failed]


def test_too_few_days_settling_and_vacation_are_undetermined():
    legacy = _days(date(2025, 12, 1), 40, 6.0, 0.7)
    # 7 settling days, then 30 days of which 10 are a vacation
    new = _days(GO_LIVE, 37, 6.0, 0.75, starts=30.0)
    vac = frozenset(NEW0 + timedelta(days=i) for i in range(10))
    report = rg.evaluate(legacy, new, go_live=GO_LIVE, vacation_days=vac)
    assert report["new_valid_days"] == 20
    assert report["verdict"] == "UNDETERMINED"
    assert report["provisional"]
    assert len(report["vacation_days_dropped"]) == 10
    assert report["window"]["first"] == NEW0.isoformat()
    # a failing value does not turn a short window into a NO-GO
    assert "starts_median" in [c["name"] for c in report["criteria"] if c["status"] == "FAIL"]
    assert rg.evaluate(legacy, new, go_live=None)["verdict"] == "UNDETERMINED"


def test_missing_heater_hours_leave_the_verdict_undetermined():
    legacy = _days(date(2025, 12, 1), 40, 6.0, 0.7)
    report = rg.evaluate(legacy, _days(NEW0, 30, 6.0, 0.7, dhw_heater_h=None), go_live=GO_LIVE)
    assert report["verdict"] == "UNDETERMINED"
    assert report["reason"] == "a criterion lacks data"


def _series(key: str, t: list[datetime], v: list[float]) -> RawSeries:
    return RawSeries(
        key, "m", "", np.array([int(x.timestamp() * 1e6) for x in t], np.int64), np.array(v)
    )


def test_day_rows_read_the_helpers_in_effect_at_each_slot():
    start, end = datetime(2026, 12, 7, 23, tzinfo=UTC), datetime(2026, 12, 10, 23, tzinfo=UTC)
    d = shadow.build_live_data(house(start, end), start=start, end=end, config=CCFG, site=SITE)
    every = [start + timedelta(minutes=5 * i) for i in range((end - start) // timedelta(minutes=5))]
    helpers = {
        "comfort_floor_hall_kitchen": _series("f", every, [21.0] * len(every)),
        # 24.5 the first day, then a value out of range (the default 23.5 applies)
        "comfort_day_min_hall_kitchen": _series(
            "m", every, [24.5 if x < start + timedelta(days=1) else 30.0 for x in every]
        ),
        "comfort_floor_bedroom": _series("b", every, [21.4] * len(every)),
        "comfort_day_min_bedroom": _series("b", every, [21.4] * len(every)),
    }
    rows = rg.day_rows(d, helpers=helpers)
    assert [r.day for r in rows] == [date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 10)]
    first = rows[0]
    assert first.valid
    assert first.starts == 1.0
    assert first.e_heat_kwh == pytest.approx(0.4 * 5.75, rel=0.02)
    hk = first.rooms["hall_kitchen"]
    assert hk.window == 10 * 4  # a weekday: 12:00 to 22:00 local
    assert hk.below_day_min == hk.window  # the house stays near 21.6
    assert hk.defaulted == 0
    assert rows[1].rooms["hall_kitchen"].defaulted == 96
    # bedroom: floor 21.4 against a room between 21.2 and 22.0; the helper day minimum equals
    # the floor, so the day window is not evaluated, while the default reading never is either
    bed = first.rooms["bedroom"]
    assert 0 < bed.below_floor < bed.known
    assert bed.below_floor_default == 0
    assert bed.window == 0
    # office A has no helper: the defaults, every slot counted as defaulted
    assert first.rooms["office_a"].defaulted == first.rooms["office_a"].known


def test_daily_counters_maxima_and_helper_changes():
    start, end = datetime(2026, 12, 7, 23, tzinfo=UTC), datetime(2026, 12, 9, 23, tzinfo=UTC)
    d = shadow.build_live_data(house(start, end), start=start, end=end, config=CCFG, site=SITE)
    t = [start - timedelta(hours=1), start + timedelta(hours=3), start + timedelta(hours=30)]
    counter = _series("h", [*t, start + timedelta(hours=31)], [10.0, 11.0, 2.0, 3.0])
    # the day starts from the sample before it; a reset (11 -> 2) counts as zero
    assert rg.daily_increase(counter, d) == [1.0, 1.0]
    assert rg.daily_increase(None, d) == [None, None]
    tank = _series("t", t, [55.0, 48.0, 50.5])
    assert rg.daily_max(tank, d) == [48.0, 50.5]
    helpers = {
        "comfort_day_min_hall_kitchen": _series("m", t, [23.5, 24.5, 24.5]),
        "comfort_window_end": _series("w", t, [22.0, 21.0, 21.0]),
    }
    changes = rg.helper_changes(helpers, start, end)
    assert changes == [
        {
            "at": t[1].isoformat(),
            "helper": "comfort_day_min_hall_kitchen",
            "old": 23.5,
            "new": 24.5,
        }
    ]


def test_the_command_needs_a_go_live_date(tmp_path, monkeypatch, capsys):
    from battery_optimizer import cli

    monkeypatch.setenv("BATTERY_OPTIMIZER_PROMETHEUS_URL", "http://prometheus.invalid")
    service = Path(__file__).resolve().parents[1] / "config" / "service.yaml"
    args = ["climate-regime-report", "--baseline-feature-set", "x", "--service-config"]
    assert cli.main([*args, str(service), "--data-dir", str(tmp_path / "d")]) == 1
    assert "no go-live" in capsys.readouterr().out
