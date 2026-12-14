"""Empty-house load profile of a vacation (ADR-0010 amendment 2026-12-03): the pure profile, its
config, the planner's forecast inside the window, the profile refresh and the metrics."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pytest
import yaml
from service_fakes import (
    REPO,
    TARIFF,
    FakeHAServer,
    entity_state,
    flat_history,
    service_config,
    write_service_config,
)

from battery_optimizer.climate import vacation
from battery_optimizer.climate.vacation import VacationRead, VacationWindow
from battery_optimizer.service.clock import FakeClock
from battery_optimizer.service.config import VacationLoadSettings, load_service_config
from battery_optimizer.service.history import LoadForecast, LoadHistory
from battery_optimizer.service.metrics import _vacation_load_families
from battery_optimizer.service.runtime import ShadowService
from battery_optimizer.service.timegrid import slot_range
from battery_optimizer.service.vacation_load import (
    SOURCE_FALLBACK,
    SOURCE_RECORDED,
    AbsenceSlots,
    EmptyHouseProfile,
    absence_intervals,
    apply_profile,
    away_end,
    build_profile,
    exclude_vacation_days,
    fallback_profile,
    make_profile,
)

TZ = ZoneInfo("Europe/Madrid")
S = VacationLoadSettings()


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


def local(at: datetime) -> str:
    return at.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")


def hourly_load(starts, fn):
    """A slot load that depends on the local hour only."""
    return np.array([fn(s.astimezone(TZ).hour) for s in starts], dtype=float)


def absence(start: datetime, days: int, fn, *, usable=None) -> AbsenceSlots:
    starts = tuple(slot_range(start, start + timedelta(days=days)))
    load = hourly_load(starts, fn)
    return AbsenceSlots(starts, load, np.ones(len(starts), bool) if usable is None else usable)


# ---------------------------------------------------------------------------
# The pure profile
# ---------------------------------------------------------------------------


def test_the_recorded_profile_is_the_median_by_local_hour_and_ignores_a_heating_run():
    start = utc(2026, 11, 25, 23)  # local midnight
    slots = absence(start, 4, lambda h: 0.10 + 0.01 * h)
    load = slots.load_kwh.copy()
    load[10:14] += 3.0  # one hot-water run on day one: a minority of the slots of its hour
    window = [(start, start + timedelta(days=4))]
    profile = build_profile(
        AbsenceSlots(slots.starts, load, slots.usable), window, S, tz=TZ, interval_seconds=900
    )
    assert profile is not None and profile.source == SOURCE_RECORDED
    assert profile.kwh_per_slot == pytest.approx(tuple(0.10 + 0.01 * h for h in range(24)))
    assert profile.slots == 4 * 96
    assert profile.summary()["days"] == 4.0
    assert profile.daily_kwh() == pytest.approx(4 * sum(0.10 + 0.01 * h for h in range(24)))


def test_too_little_recorded_data_gives_no_recorded_profile():
    start = utc(2026, 11, 25, 23)
    one_day = absence(start, 1, lambda h: 0.1)
    window = [(start, start + timedelta(days=1))]
    assert build_profile(one_day, window, S, tz=TZ, interval_seconds=900) is None
    # unusable slots do not count
    two = absence(start, 2, lambda h: 0.1)
    gaps = np.ones(len(two.starts), bool)
    gaps[::2] = False
    assert (
        build_profile(
            AbsenceSlots(two.starts, two.load_kwh, gaps),
            [(start, start + timedelta(days=2))],
            S,
            tz=TZ,
            interval_seconds=900,
        )
        is None
    )
    # only the slots inside the away windows count
    assert (
        build_profile(two, [(start, start + timedelta(hours=30))], S, tz=TZ, interval_seconds=900)
        is None
    )
    assert build_profile(AbsenceSlots((), np.zeros(0), np.zeros(0, bool)), [], S, tz=TZ) is None


def test_an_hour_without_data_refuses_the_profile():
    start = utc(2026, 11, 25, 23)
    slots = absence(start, 3, lambda h: 0.1)
    hours = np.array([s.astimezone(TZ).hour for s in slots.starts])
    usable = hours != 7
    assert (
        build_profile(
            AbsenceSlots(slots.starts, slots.load_kwh, usable),
            [(start, start + timedelta(days=3))],
            S,
            tz=TZ,
            interval_seconds=900,
        )
        is None
    )


def test_the_fallback_is_a_low_quantile_by_hour_of_the_trailing_history():
    day = datetime(2026, 11, 25, tzinfo=UTC).date()
    history = flat_history(day, load_kwh=0.2)
    load = history.load_kwh.copy()
    rng = np.random.default_rng(1)
    load += rng.uniform(0.0, 0.4, size=load.size)  # occupied: 0.2 floor plus activity
    history = LoadHistory(**{**history.__dict__, "load_kwh": load})
    profile = fallback_profile(history, S, tz=TZ, interval_seconds=900)
    assert profile is not None and profile.source == SOURCE_FALLBACK
    assert all(
        0.2 <= v < 0.2 + 0.4 * 0.2 for v in profile.kwh_per_slot
    )  # about the 10th percentile
    assert profile.slots == len(history.starts)
    short = flat_history(day, load_kwh=0.2, days=5)
    assert fallback_profile(short, S, tz=TZ, interval_seconds=900) is None


def test_make_profile_prefers_the_recorded_one_and_falls_back_with_a_note():
    day = datetime(2026, 12, 20, tzinfo=UTC).date()
    history = flat_history(day, load_kwh=0.3)
    start = utc(2026, 11, 25, 23)
    slots = absence(start, 4, lambda h: 0.1)
    window = [(start, start + timedelta(days=4))]
    recorded = make_profile(history, slots, window, S, tz=TZ, interval_seconds=900)
    assert recorded is not None and recorded.source == SOURCE_RECORDED
    assert recorded.kwh_per_slot == pytest.approx((0.1,) * 24)
    none = make_profile(history, None, [], S, tz=TZ, interval_seconds=900)
    assert none is not None and none.source == SOURCE_FALLBACK and not none.notes
    thin = make_profile(
        history, absence(start, 1, lambda h: 0.1), window, S, tz=TZ, interval_seconds=900
    )
    assert thin is not None and thin.source == SOURCE_FALLBACK
    assert thin.notes == ("recorded absences gave too little data",)
    failed = make_profile(
        history, None, window, S, tz=TZ, interval_seconds=900, note="fetch failed"
    )
    assert failed is not None and failed.notes == ("fetch failed",)
    empty = flat_history(day, load_kwh=0.3, days=3)
    assert make_profile(empty, None, [], S, tz=TZ, interval_seconds=900) is None


def test_absence_intervals_trim_the_leave_and_the_warm_up_and_drop_old_and_empty_ones():
    now = utc(2026, 12, 20, 12)
    cutoff = utc(2026, 12, 19, 23)  # local midnight
    start, end = utc(2026, 11, 24, 23), utc(2026, 12, 2, 21)
    ready = end - timedelta(hours=2)
    (interval,) = absence_intervals([(start, end, ready)], S, now=now, cutoff=cutoff)
    assert interval == (start + timedelta(hours=2), ready - timedelta(hours=36))
    # a window cancelled early ends there: the warm-up cut is taken from the earlier of the two
    cancelled = start + timedelta(days=3)
    (early,) = absence_intervals([(start, cancelled, ready)], S, now=now, cutoff=cutoff)
    assert early == (start + timedelta(hours=2), cancelled - timedelta(hours=36))
    # a window with no recorded ready_at ends at its end
    (no_ready,) = absence_intervals([(start, end, None)], S, now=now, cutoff=cutoff)
    assert no_ready == (start + timedelta(hours=2), end - timedelta(hours=36))
    # the elapsed part of an ongoing window is clipped to the measured past
    ongoing = absence_intervals(
        [(utc(2026, 12, 15, 23), utc(2026, 12, 30, 23), utc(2026, 12, 30, 21))],
        S,
        now=now,
        cutoff=cutoff,
    )
    assert ongoing == [(utc(2026, 12, 16, 1), cutoff)]
    # too old, empty (shorter than the warm-up), and cancelled before it began
    assert (
        absence_intervals([(start, end, ready)], S, now=now + timedelta(days=200), cutoff=cutoff)
        == []
    )
    assert (
        absence_intervals([(start, start + timedelta(hours=30), None)], S, now=now, cutoff=cutoff)
        == []
    )
    assert absence_intervals([(start, start, start)], S, now=now, cutoff=cutoff) == []


# ---------------------------------------------------------------------------
# apply_profile
# ---------------------------------------------------------------------------


def _forecast(first: datetime, n: int, value: float) -> LoadForecast:
    starts = tuple(slot_range(first, first + timedelta(minutes=15 * n)))
    return LoadForecast(starts, (value,) * len(starts), {"method": "m"})


def _profile(value: float = 0.1) -> EmptyHouseProfile:
    return EmptyHouseProfile((value,) * 24, SOURCE_RECORDED, 400)


WINDOW = VacationWindow(utc(2026, 11, 24, 23), utc(2026, 12, 2, 21), utc(2026, 12, 2, 19))


def test_the_profile_covers_the_away_phase_only():
    assert away_end(WINDOW, S) == utc(2026, 12, 1, 7)
    first = utc(2026, 11, 24, 20)  # three hours before Leave
    forecast = _forecast(first, 4 * 24 * 9, 0.5)
    out = apply_profile(forecast, WINDOW, _profile(), S, tz=TZ)
    by_start = dict(zip(out.starts, out.load_kwh, strict=True))
    assert by_start[utc(2026, 11, 24, 22, 45)] == 0.5  # before Leave: normal
    assert by_start[utc(2026, 11, 24, 23)] == 0.1  # the first slot of the window
    assert by_start[utc(2026, 12, 1, 6, 45)] == 0.1  # the last away slot
    assert by_start[utc(2026, 12, 1, 7)] == 0.5  # warm-up: normal forecast
    assert by_start[utc(2026, 12, 2, 20, 45)] == 0.5  # until the Return
    assert by_start[utc(2026, 12, 2, 21)] == 0.5  # after the Return
    info = out.meta["vacation_load"]
    assert info["used"] is True and info["slots"] == (
        (utc(2026, 12, 1, 7) - utc(2026, 11, 24, 23)) // timedelta(minutes=15)
    )
    assert info["profile"]["source"] == SOURCE_RECORDED
    assert info["away_until"] == utc(2026, 12, 1, 7).isoformat()
    assert out.meta["method"] == "m"  # the forecaster's own meta is kept


def test_the_profile_is_looked_up_by_local_hour_across_a_clock_change():
    window = VacationWindow(utc(2026, 10, 24, 20), utc(2026, 11, 6, 20), utc(2026, 11, 6, 18))
    profile = EmptyHouseProfile(tuple(0.01 * h for h in range(24)), SOURCE_RECORDED, 400)
    forecast = _forecast(utc(2026, 10, 24, 20), 4 * 24 * 3, 9.0)
    out = apply_profile(forecast, window, profile, S, tz=TZ)
    for start, value in zip(out.starts, out.load_kwh, strict=True):
        assert value == pytest.approx(0.01 * start.astimezone(TZ).hour)


def test_nothing_changes_without_a_window_and_the_record_says_why_when_unused():
    forecast = _forecast(utc(2026, 11, 25, 0), 8, 0.5)
    assert apply_profile(forecast, None, _profile(), S, tz=TZ) is forecast
    assert "vacation_load" not in forecast.meta
    off = apply_profile(forecast, WINDOW, _profile(), VacationLoadSettings(enabled=False), tz=TZ)
    assert off.load_kwh == forecast.load_kwh
    assert off.meta["vacation_load"]["used"] is False
    assert off.meta["vacation_load"]["reason"] == "disabled"
    missing = apply_profile(forecast, WINDOW, None, S, tz=TZ)
    assert missing.load_kwh == forecast.load_kwh
    assert missing.meta["vacation_load"]["reason"] == "no_profile"
    late = _forecast(utc(2026, 12, 2, 0), 8, 0.5)  # only warm-up slots
    unused = apply_profile(late, WINDOW, _profile(), S, tz=TZ)
    assert unused.load_kwh == late.load_kwh
    assert unused.meta["vacation_load"]["reason"] == "no_slot_in_away_phase"
    assert unused.meta["vacation_load"]["used"] is False


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_the_committed_config_enables_the_profile_with_the_documented_defaults(tmp_path):
    config = service_config(tmp_path)
    assert config.planning.vacation_load == VacationLoadSettings()
    assert config.planning.vacation_load.enabled is True
    off = service_config(tmp_path, **{"planning.vacation_load.enabled": False})
    assert off.planning.vacation_load.enabled is False
    assert (S.exclude_history, S.history_settle_days, S.history_min_days) == (True, 0, 14)
    custom = service_config(
        tmp_path,
        **{
            "planning.vacation_load.warmup_hours": 24,
            "planning.vacation_load.fallback_quantile": 0.2,
        },
    )
    assert custom.planning.vacation_load.warmup_hours == 24.0
    assert custom.planning.vacation_load.fallback_quantile == 0.2


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("min_days", 0),
        ("max_age_days", 0),
        ("fallback_quantile", 1.0),
        ("fallback_quantile", 0),
        ("warmup_hours", -1),
        ("enabled", "yes"),
        ("exclude_history", "yes"),
        ("history_settle_days", -1),
        ("history_settle_days", 8),
        ("history_min_days", 0),
        ("history_min_days", 29),
    ],
)
def test_a_bad_vacation_load_setting_is_refused(tmp_path, key, value):
    path = write_service_config(tmp_path, **{f"planning.vacation_load.{key}": value})
    with pytest.raises(ValueError, match="vacation_load"):
        load_service_config(path)


def test_an_unknown_vacation_load_key_is_refused(tmp_path):
    raw = yaml.safe_load((REPO / "config" / "service.yaml").read_text())
    raw["planning"]["vacation_load"]["warmup"] = 3
    path = tmp_path / "service.yaml"
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(ValueError, match="unknown key"):
        load_service_config(path)


# ---------------------------------------------------------------------------
# The normal forecast's history leaves the vacation days
# ---------------------------------------------------------------------------


def _history_with_vacation(value: float = 0.1) -> LoadHistory:
    """28 days at 0.3 kWh a slot, the days 2026-11-25 to 2026-12-02 (local) at *value*."""
    base = flat_history(TODAY, load_kwh=0.3)
    labels = [s.astimezone(TZ).date() for s in base.starts]
    load = np.where(
        [datetime(2026, 11, 25).date() <= d <= datetime(2026, 12, 2).date() for d in labels],
        value,
        base.load_kwh,
    )
    return LoadHistory(
        starts=base.starts,
        load_kwh=load,
        usable=base.usable,
        cutoff=base.cutoff,
        cutoff_day=base.cutoff_day,
        window_days=base.window_days,
        basis=base.basis,
        fetched_at=base.fetched_at,
    )


VACATION_DAYS = frozenset(datetime(2026, 11, 25).date() + timedelta(days=i) for i in range(8))
PAST = (utc(2026, 11, 24, 23), utc(2026, 12, 2, 21), utc(2026, 12, 2, 19))


def test_the_vacation_days_leave_the_history_and_the_record_says_which():
    history = _history_with_vacation()
    out, info = exclude_vacation_days(history, VACATION_DAYS, S, tz=TZ)
    assert info["applied"] is True and info["days_left"] == 20
    assert info["excluded_days"][0] == "2026-11-25" and len(info["excluded_days"]) == 8
    assert out.usable.sum() == history.usable.sum() - 8 * 96
    # the history itself is not touched: the empty-house days still feed the profile
    assert history.usable.all() and out.load_kwh is history.load_kwh


def test_no_vacation_day_in_the_history_changes_nothing():
    history = _history_with_vacation()
    same, info = exclude_vacation_days(history, frozenset(), S, tz=TZ)
    assert same is history and info is None
    far = frozenset({datetime(2026, 9, 1).date()})
    same, info = exclude_vacation_days(history, far, S, tz=TZ)
    assert same is history and info is None


def test_too_few_days_left_keep_the_unfiltered_history_and_say_so():
    history = _history_with_vacation()
    long = frozenset(datetime(2026, 11, 10).date() + timedelta(days=i) for i in range(23))
    out, info = exclude_vacation_days(history, long, S, tz=TZ)
    assert out is history
    assert info["applied"] is False and info["reason"] == "too_few_days"
    assert info["days_left"] == 5 and info["min_days"] == 14
    # a lower minimum accepts the thinner history
    out, info = exclude_vacation_days(history, long, replace(S, history_min_days=5), tz=TZ)
    assert info["applied"] is True and out is not history


def test_a_day_with_too_little_data_does_not_count_as_a_day_left():
    history = _history_with_vacation()
    usable = history.usable.copy()
    labels = [s.astimezone(TZ).date() for s in history.starts]
    for i, d in enumerate(labels):
        if d.month == 11 and d.day < 15:  # 10 days almost without data
            usable[i] = i % 4 == 0
    thin = replace(history, usable=usable)
    _, info = exclude_vacation_days(thin, VACATION_DAYS, S, tz=TZ)
    assert info["days_left"] == 10 and info["applied"] is False


# ---------------------------------------------------------------------------
# The service: the forecast of a plan, the profile refresh, the records
# ---------------------------------------------------------------------------

ENABLED = {
    "climate_shadow.enabled": True,
    "climate_shadow.prior": "abcdef",
    "archive.weather_forecast.enabled": True,
}
NOW = utc(2026, 12, 3, 12)  # 13:00 local; the history is cut at local midnight (2026-12-02 23:00Z)
TODAY = datetime(2026, 12, 3, tzinfo=UTC).date()
V_START = utc(2026, 12, 4, 7)
V_END = utc(2026, 12, 14, 17)


class Fetcher:
    """A stand-in for ``PrometheusHistory.fetch_intervals``: a flat empty-house load."""

    def __init__(self, value: float = 0.1, *, fail: bool = False) -> None:
        self.value = value
        self.fail = fail
        self.calls: list[list[tuple[datetime, datetime]]] = []

    def __call__(self, intervals):
        self.calls.append(list(intervals))
        if self.fail:
            raise RuntimeError("prometheus down")
        starts: list[datetime] = []
        for lo, hi in intervals:
            starts += slot_range(lo, hi)
        return tuple(starts), np.full(len(starts), self.value), np.ones(len(starts), bool)


def make_service(tmp_path, *, fetcher=None, history_load=0.3, **overrides):
    clock = FakeClock(NOW)
    service = ShadowService(
        config=service_config(tmp_path, **{**ENABLED, **overrides}),
        tariff=TARIFF,
        data_dir=tmp_path / "data",
        clock=clock,
        code_version="test-sha",
        ws_transport=FakeHAServer(),
        absence_fetcher=fetcher,
    )
    service.history = flat_history(TODAY, load_kwh=history_load)
    return service


def shutdown(service):
    service._executor.shutdown(wait=True)
    service._climate_pool.shutdown(wait=True)
    service._io.shutdown(wait=True)
    service._history_pool.shutdown(wait=True)


def set_helpers(service, start, end, *, at=NOW):
    v = service.config.climate_shadow.vacation
    service.store.apply(entity_state(v.start_entity, local(start), at))
    service.store.apply(entity_state(v.end_entity, local(end), at))


def stub_climate(service, recorded=()):
    service.climate = SimpleNamespace(
        held_window=lambda read, now: vacation.hold_last(read, None, now).window,
        recorded_windows=lambda: list(recorded),
        executed_elec={},
    )


def slots_from(service, first, n):
    return [first + timedelta(minutes=15 * i) for i in range(n)]


def test_after_the_return_the_forecast_ignores_the_empty_house_days(tmp_path):
    service = make_service(tmp_path)
    try:
        service.history = _history_with_vacation()
        stub_climate(service, [PAST])
        starts = slots_from(service, utc(2026, 12, 3, 12, 15), 48)
        out = service.load_forecast(starts, NOW)
        assert out.load_kwh == pytest.approx((0.3,) * 48)
        info = out.meta["vacation_history"]
        assert info["applied"] is True and info["days_left"] == 20
        assert len(info["excluded_days"]) == 8
        assert "vacation_load" not in out.meta  # no window now: only the history was cleaned
        view = service.vacation_load_view()
        assert view["history"] is None  # no plan yet
        # the same filtered history is reused until the windows or the history change
        assert service.forecast_history()[0] is service.forecast_history()[0]
        # the empty-house profile is built from the recorded absence, not from this history
        assert service.history.load_kwh.min() == pytest.approx(0.1)
    finally:
        shutdown(service)


def test_the_switches_keep_the_unfiltered_history(tmp_path):
    for override in (
        {"planning.vacation_load.exclude_history": False},
        {"planning.vacation_load.enabled": False},
    ):
        service = make_service(tmp_path, **override)
        try:
            service.history = _history_with_vacation()
            stub_climate(service, [PAST])
            out = service.load_forecast(slots_from(service, utc(2026, 12, 3, 12, 15), 8), NOW)
            expected = (20 * 0.3 + 8 * 0.1) / 28
            assert out.load_kwh == pytest.approx((expected,) * 8)
            assert "vacation_history" not in out.meta
        finally:
            shutdown(service)


def test_a_long_vacation_leaves_too_few_days_and_the_record_says_why(tmp_path):
    service = make_service(tmp_path)
    try:
        service.history = _history_with_vacation()
        long = (utc(2026, 11, 9, 23), utc(2026, 12, 2, 21), utc(2026, 12, 2, 19))
        stub_climate(service, [long])
        out = service.load_forecast(slots_from(service, utc(2026, 12, 3, 12, 15), 8), NOW)
        info = out.meta["vacation_history"]
        assert info["applied"] is False and info["reason"] == "too_few_days"
        expected = (20 * 0.3 + 8 * 0.1) / 28  # the unfiltered history
        assert out.load_kwh == pytest.approx((expected,) * 8)
    finally:
        shutdown(service)


def test_the_settle_days_extend_the_exclusion_past_the_return(tmp_path):
    service = make_service(tmp_path, **{"planning.vacation_load.history_settle_days": 1})
    try:
        service.history = _history_with_vacation()
        # the Return was on 2026-12-01 (local), so 2026-12-02 is the settling day
        early = (utc(2026, 11, 24, 23), utc(2026, 12, 1, 21), utc(2026, 12, 1, 19))
        stub_climate(service, [early])
        out = service.load_forecast(slots_from(service, utc(2026, 12, 3, 12, 15), 4), NOW)
        assert out.meta["vacation_history"]["excluded_days"][-1] == "2026-12-02"
        assert out.load_kwh == pytest.approx((0.3,) * 4)
    finally:
        shutdown(service)


def test_a_planned_forecast_reports_the_history_in_status_and_metrics(tmp_path):
    service = make_service(tmp_path)
    try:
        service.history = _history_with_vacation()
        stub_climate(service, [PAST])
        out = service.load_forecast(slots_from(service, utc(2026, 12, 3, 12, 15), 4), NOW)
        view = {
            "enabled": True,
            "plan": None,
            "history": out.meta["vacation_history"],
            "profile": None,
        }
        families = {f.name: f for f in _vacation_load_families(view)}
        (sample,) = families["battery_optimizer_vacation_load_history_excluded_days"].samples
        assert sample.value == 8.0
        view["history"] = {**view["history"], "applied": False, "reason": "too_few_days"}
        families = {f.name: f for f in _vacation_load_families(view)}
        (sample,) = families["battery_optimizer_vacation_load_history_excluded_days"].samples
        assert sample.value == 0.0
    finally:
        shutdown(service)


def test_no_window_is_the_normal_forecast_byte_for_byte(tmp_path):
    service = make_service(tmp_path)
    try:
        stub_climate(service)
        starts = slots_from(service, utc(2026, 12, 3, 12, 15), 48)
        out = service.load_forecast(starts, NOW)
        assert out.load_kwh == pytest.approx((0.3,) * len(out.load_kwh))
        assert "vacation_load" not in out.meta
        assert service.vacation_load_view()["plan"] is None
    finally:
        shutdown(service)


def test_inside_the_window_the_away_slots_read_the_profile(tmp_path):
    service = make_service(tmp_path)
    try:
        set_helpers(service, V_START, V_END)
        stub_climate(service)
        service.vacation_profile = _profile(0.1)
        starts = slots_from(service, utc(2026, 12, 4, 6), 4 * 24)  # an hour before Leave, a day
        out = service.load_forecast(starts, NOW)
        values = dict(zip(out.starts, out.load_kwh, strict=True))
        assert values[utc(2026, 12, 4, 6, 45)] == pytest.approx(0.3)
        assert values[utc(2026, 12, 4, 7)] == 0.1
        assert values[utc(2026, 12, 5, 5, 45)] == 0.1
        assert out.meta["vacation_load"]["used"] is True
        assert out.meta["vacation_load"]["profile"]["source"] == SOURCE_RECORDED
    finally:
        shutdown(service)


def test_a_rejected_window_does_not_count(tmp_path):
    service = make_service(tmp_path)
    try:
        set_helpers(service, V_END, V_START)  # Return before Leave
        stub_climate(service)
        service.vacation_profile = _profile(0.1)
        assert service.vacation_load_window(NOW) is None
        out = service.load_forecast(slots_from(service, utc(2026, 12, 5), 8), NOW)
        assert (
            out.load_kwh == pytest.approx((0.3,) * len(out.load_kwh))
            and "vacation_load" not in out.meta
        )
        too_long = service.config.climate_shadow.vacation.max_days + 1
        set_helpers(service, V_START, V_START + timedelta(days=too_long))
        assert service.vacation_load_window(NOW) is None
    finally:
        shutdown(service)


def test_the_switch_off_keeps_the_forecast_and_the_record_says_so(tmp_path):
    service = make_service(tmp_path, **{"planning.vacation_load.enabled": False})
    try:
        set_helpers(service, V_START, V_END)
        stub_climate(service)
        service.vacation_profile = _profile(0.1)
        out = service.load_forecast(slots_from(service, utc(2026, 12, 5), 8), NOW)
        assert out.load_kwh == pytest.approx((0.3,) * len(out.load_kwh))
        assert out.meta["vacation_load"] == {
            **out.meta["vacation_load"],
            "used": False,
            "reason": "disabled",
        }
        assert asyncio.run(service.refresh_vacation_profile()) is False
    finally:
        shutdown(service)


def test_the_climate_shadow_off_means_no_window(tmp_path):
    service = make_service(tmp_path, **{"climate_shadow.enabled": False})
    try:
        assert service.vacation_load_window(NOW) is None
        out = service.load_forecast(slots_from(service, utc(2026, 12, 5), 8), NOW)
        assert "vacation_load" not in out.meta and service.vacation_load_view() is None
    finally:
        shutdown(service)


def test_the_first_vacation_plans_on_the_fallback_without_any_fetch(tmp_path):
    fetcher = Fetcher()
    service = make_service(tmp_path, fetcher=fetcher)
    try:
        set_helpers(service, V_START, V_END)
        stub_climate(service)  # no recorded windows yet but the one just set
        assert asyncio.run(service.refresh_vacation_profile()) is True
        assert fetcher.calls == []
        assert service.vacation_profile.source == SOURCE_FALLBACK
        assert service.vacation_profile.kwh_per_slot == pytest.approx((0.3,) * 24)
        # the same day, the same key: nothing to do
        assert asyncio.run(service.refresh_vacation_profile()) is False
    finally:
        shutdown(service)


def test_a_recorded_vacation_gives_the_recorded_profile_and_one_fetch(tmp_path):
    fetcher = Fetcher(0.1)
    service = make_service(tmp_path, fetcher=fetcher)
    try:
        set_helpers(service, V_START, V_END)
        past = (utc(2026, 11, 24, 23), utc(2026, 12, 2, 21), utc(2026, 12, 2, 19))
        stub_climate(service, [past])
        assert asyncio.run(service.refresh_vacation_profile()) is True
        profile = service.vacation_profile
        assert profile.source == SOURCE_RECORDED
        assert profile.kwh_per_slot == pytest.approx((0.1,) * 24)
        assert len(fetcher.calls) == 1
        (lo, hi) = fetcher.calls[0][0]
        assert lo == utc(2026, 11, 25, 1) and hi == utc(2026, 12, 1, 7)
        assert asyncio.run(service.refresh_vacation_profile()) is False
        assert len(fetcher.calls) == 1
        events = list((tmp_path / "data").rglob("*.jsonl"))
        assert any("vacation_load_profile" in p.read_text() for p in events)
    finally:
        shutdown(service)


def test_a_failed_fetch_keeps_the_fallback_and_retries_later(tmp_path):
    fetcher = Fetcher(fail=True)
    service = make_service(tmp_path, fetcher=fetcher)
    try:
        set_helpers(service, V_START, V_END)
        past = (utc(2026, 11, 24, 23), utc(2026, 12, 2, 21), utc(2026, 12, 2, 19))
        stub_climate(service, [past])
        assert asyncio.run(service.refresh_vacation_profile()) is True
        assert service.vacation_profile.source == SOURCE_FALLBACK
        assert "not fetched" in service.vacation_profile.notes[0]
        assert asyncio.run(service.refresh_vacation_profile()) is False  # inside the retry delay
        assert len(fetcher.calls) == 1
    finally:
        shutdown(service)


def test_no_profile_is_built_outside_a_vacation_or_when_it_is_far_off(tmp_path):
    fetcher = Fetcher()
    service = make_service(tmp_path, fetcher=fetcher)
    try:
        stub_climate(service)
        assert asyncio.run(service.refresh_vacation_profile()) is False
        set_helpers(service, NOW + timedelta(days=30), NOW + timedelta(days=37))
        assert asyncio.run(service.refresh_vacation_profile()) is False  # beyond the horizon
        set_helpers(service, NOW - timedelta(days=10), NOW + timedelta(days=1))
        # the away phase is over (warm-up only): nothing to replace
        assert asyncio.run(service.refresh_vacation_profile()) is False
        assert service.vacation_profile is None and fetcher.calls == []
    finally:
        shutdown(service)


def test_the_status_and_metrics_report_the_profile_of_the_latest_plan(tmp_path):
    service = make_service(tmp_path)
    try:
        view = service.vacation_load_view()
        assert view == {"enabled": True, "plan": None, "history": None, "profile": None}
        families = {f.name: f for f in _vacation_load_families(view)}
        none = {
            s.labels["source"]: s.value
            for s in families["battery_optimizer_vacation_load_profile"].samples
        }
        assert none == {SOURCE_RECORDED: 0.0, SOURCE_FALLBACK: 0.0, "none": 1.0}
        used = {
            "enabled": True,
            "plan": {"used": True, "slots": 12, "profile": {"source": SOURCE_FALLBACK}},
            "profile": {"source": SOURCE_FALLBACK, "daily_kwh": 7.2},
        }
        families = {f.name: f for f in _vacation_load_families(used)}
        got = {
            s.labels["source"]: s.value
            for s in families["battery_optimizer_vacation_load_profile"].samples
        }
        assert got == {SOURCE_RECORDED: 0.0, SOURCE_FALLBACK: 1.0, "none": 0.0}
        assert families["battery_optimizer_vacation_load_slots"].samples[0].value == 12.0
        (daily,) = families["battery_optimizer_vacation_load_profile_daily_kwh"].samples
        assert daily.labels == {"source": SOURCE_FALLBACK} and daily.value == 7.2
    finally:
        shutdown(service)


def test_the_job_keeps_the_ready_at_of_every_recorded_window(tmp_path):
    from test_climate_vacation import T0, _job, window

    job = _job(tmp_path)
    job._loaded = True
    read = window(T0 - timedelta(days=1), T0 + timedelta(days=3), T0)
    job._track_vacation(read, T0)
    assert job.recorded_windows() == [(read.window.start, read.window.end, read.window.ready_at)]
    cancel = T0 + timedelta(hours=5)
    job._track_vacation(VacationRead(None, None), cancel)
    assert job.recorded_windows() == [(read.window.start, cancel, read.window.ready_at)]
    again = _job(tmp_path)
    again.load(cancel + timedelta(hours=1))
    assert again.recorded_windows() == job.recorded_windows()
    # the decision's own hold: the last window survives unavailable helpers
    job._track_vacation(read, cancel + timedelta(hours=2))
    unavailable = VacationRead(None, "helpers_unavailable")
    assert job.held_window(unavailable, cancel + timedelta(hours=3)) == read.window
    assert job.held_window(VacationRead(None, None), cancel + timedelta(hours=3)) is None
