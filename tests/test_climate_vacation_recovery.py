"""Recovery check of a vacation (ADR-0010 amendment 2026-12-03): the fastest warm-up, the slack,
the horizon extension, the warm-up due now, the missing state, the record and the metric."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from climate_shadow_fakes import CCFG, MPC, SETTINGS, SITE, forecast_record, house, prior, utc
from test_climate_vacation import TZ, local

from battery_optimizer.climate import plan_export, recovery, shadow, vacation
from battery_optimizer.climate.mpc_model import Exogenous
from battery_optimizer.climate.vacation import VacationRead, VacationSettings, VacationWindow

VS = VacationSettings()
SCHEMA = json.loads(
    (Path(__file__).resolve().parents[1] / "docs/schemas/climate-plan-v1.json").read_text()
)
NOW = utc(2026, 11, 24, 10)


class Ramp:
    """A house whose air rises *rate* K per heated slot (rooms are the air)."""

    rooms = ("a", "b")

    def __init__(self, rate: float = 0.25) -> None:
        self.rate = rate
        self.water: np.ndarray | None = None

    def simulate(self, x0, on, water, ex, run_logic=True):
        self.water = np.asarray(water, float)
        xs = np.empty((len(on) + 1, 2))
        xs[0] = x0
        for t, o in enumerate(on):
            xs[t + 1] = xs[t] + self.rate * float(o)
        return xs, np.asarray(on, float)

    def room_outputs(self, local_hour):
        c = np.zeros((2, 2))
        c[:, 0] = 1.0
        return c, np.zeros((2, np.asarray(local_hour).size))


def _ex(n: int = 96) -> Exogenous:
    return Exogenous(
        t_out=np.full(n, 5.0),
        solar=np.zeros(n),
        diurnal=np.zeros((n, 0)),
        local_hour=(np.arange(n) // 4) % 24,
        setpoints=np.full((2, n), 22.0),
    )


def _inp(model, x0=18.0, dhw=None, n: int = 96):
    return {
        "model": model,
        "x0": np.array([x0, x0]),
        "ex": _ex(n),
        "dhw": np.zeros(n, bool) if dhw is None else dhw,
    }


def _window(ready_in_h: float, now: datetime = NOW) -> VacationWindow:
    ready = now + timedelta(hours=ready_in_h)
    return VacationWindow(now - timedelta(days=1), ready + timedelta(hours=2), ready)


def _check(model, window, *, x0=18.0, dhw=None, target=(21.0, 21.0), factor=1.5):
    n = recovery.SIM_HOURS * 4
    return recovery.check(
        _inp(model, x0, dhw), SETTINGS, np.array(target), np.full(n, 5.0), window, NOW, factor
    )


# ---------------------------------------------------------------------------
# The fastest warm-up and the slack
# ---------------------------------------------------------------------------


def test_the_slack_is_the_latest_start_minus_now():
    # 18 -> 20.95 degC (the tolerance) at 1 K/h: 12 slots, 3 h
    chk = _check(Ramp(), _window(10.0))
    assert chk is not None and chk.reachable
    assert chk.t_fast_hours == 3.0
    assert chk.latest_start == NOW + timedelta(hours=10 - 1.5 * 3)
    assert chk.slack_hours == pytest.approx(5.5)
    # the margin has no factor: 10 h left, 3 h of full heating
    assert chk.margin_hours == pytest.approx(7.0)
    # a larger factor moves the latest start earlier, past now: negative slack
    late = _check(Ramp(), _window(4.0), factor=2.0)
    assert late.slack_hours == pytest.approx(-2.0)
    d = late.to_dict()
    assert d["t_fast_hours"] == 3.0 and d["slack_hours"] == -2.0 and d["reachable"] is True
    assert d["latest_start"] == (NOW - timedelta(hours=2)).isoformat()
    # late for the planning margin, but full heating from now still arrives 1 h early
    assert d["margin_hours"] == 1.0


def test_the_margin_is_negative_only_when_full_heating_from_now_arrives_late():
    on_time = _check(Ramp(), _window(3.0))  # 3 h of full heating, 3 h left
    assert on_time.margin_hours == pytest.approx(0.0) and on_time.slack_hours < 0
    late = _check(Ramp(), _window(2.0))
    assert late.margin_hours == pytest.approx(-1.0)


def test_the_warm_up_heats_at_the_highest_level_and_never_in_dhw_slots():
    model = Ramp()
    dhw = np.zeros(96, bool)
    dhw[::2] = True  # every other slot is hot water
    chk = _check(model, _window(10.0), dhw=dhw)
    assert chk.t_fast_hours == 6.0
    # the plan's top level: curve + largest offset, clamped to the machine range
    assert model.water is not None and set(model.water[:96]) == {SETTINGS.water_max}


def test_a_house_already_at_the_return_comfort_needs_no_warm_up():
    chk = _check(Ramp(), _window(10.0), x0=21.5)
    assert chk.t_fast_hours == 0.0 and chk.slack_hours == pytest.approx(10.0)


def test_the_warm_up_reaches_every_room():
    # the second room asks for more: the warm-up lasts until both are there
    chk = _check(Ramp(), _window(10.0), target=(19.0, 22.0))
    assert chk.t_fast_hours == 4.0


def test_an_unreachable_return_comfort_never_fits():
    chk = _check(Ramp(rate=0.0), _window(100.0))
    assert chk is not None and not chk.reachable
    assert chk.t_fast_hours is None and chk.latest_start is None
    assert chk.slack_hours == -math.inf and chk.margin_hours == -math.inf
    d = chk.to_dict()
    assert d["slack_hours"] is None and d["margin_hours"] is None and d["reachable"] is False


def test_without_an_observer_state_there_is_no_check():
    n = recovery.SIM_HOURS * 4
    t_out = np.full(n, 5.0)
    target = np.array([21.0, 21.0])
    w = _window(10.0)
    assert recovery.check(None, SETTINGS, target, t_out, w, NOW, 1.5) is None
    nan = _inp(Ramp(), x0=float("nan"))
    assert recovery.check(nan, SETTINGS, target, t_out, w, NOW, 1.5) is None
    no_weather = np.full(n, np.nan)
    assert recovery.check(_inp(Ramp()), SETTINGS, target, no_weather, w, NOW, 1.5) is None


def test_the_exogenous_series_repeat_the_last_day_beyond_the_horizon():
    ex = _ex(96)
    ex = Exogenous(ex.t_out, np.arange(96.0), ex.diurnal, ex.local_hour, ex.setpoints)
    dhw = np.zeros(96, bool)
    dhw[12] = True
    out, mask = recovery.extend_exogenous(ex, dhw, np.full(300, 3.0))
    assert out.length == 300 and set(out.t_out) == {3.0}
    assert out.solar[96 + 5] == 5.0 and out.solar[192 + 95] == 95.0
    assert list(np.flatnonzero(mask)) == [12, 108, 204]
    assert out.setpoints.shape == (2, 300)


# ---------------------------------------------------------------------------
# The horizon: extension, cap, warm-up due now
# ---------------------------------------------------------------------------


def _chk(t_fast: float | None, window: VacationWindow, now: datetime = NOW):
    if t_fast is None:
        return recovery.RecoveryCheck(None, None, -math.inf, 1.5)
    latest = window.ready_at - timedelta(hours=1.5 * t_fast)
    return recovery.RecoveryCheck(t_fast, latest, (latest - now).total_seconds() / 3600, 1.5)


def test_within_the_look_ahead_nothing_changes():
    w = _window(40.0)  # ready_at within lookahead_hours (48)
    out = recovery.plan_horizon(w, NOW, 50, _chk(60.0, w), VS)
    assert not out.horizon_extended and not out.warmup_due_now


def test_a_warm_up_that_fits_after_the_look_ahead_begins_changes_nothing():
    w = _window(60.0)
    # latest start 60 - 1.5 * 8 = 48 h from now, after ready_at - 48 h = 12 h: in time
    out = recovery.plan_horizon(w, NOW, 24, _chk(8.0, w), VS)
    assert not out.horizon_extended and not out.warmup_due_now


def test_a_warm_up_that_must_start_before_the_look_ahead_extends_the_horizon_to_the_return():
    w = _window(60.0)
    chk = _chk(40.0, w)  # latest start 0 h from now, before ready_at - 48 h
    out = recovery.plan_horizon(w, NOW, 24, chk, VS)
    assert out.horizon_extended and not out.warmup_due_now
    # to the return plus the tail: 60 + 2 + 6 = 68 h, under the 72 h cap
    assert recovery.extended_hours(w, NOW, 24, VS) == 68
    # a nearer cap still covering ready_at stops at the cap
    capped = VacationSettings(recovery_max_horizon_hours=64)
    assert recovery.extended_hours(w, NOW, 24, capped) == 64
    assert recovery.plan_horizon(w, NOW, 24, chk, capped).horizon_extended


def test_beyond_the_cap_the_warm_up_is_due_now_only_without_slack():
    w = _window(100.0)  # the 72 h cap cannot cover ready_at
    roomy = recovery.plan_horizon(w, NOW, 24, _chk(50.0, w), VS)  # slack 25 h
    assert not roomy.horizon_extended and not roomy.warmup_due_now
    late = recovery.plan_horizon(w, NOW, 24, _chk(70.0, w), VS)  # slack -5 h
    assert late.warmup_due_now and not late.horizon_extended
    never = recovery.plan_horizon(w, NOW, 24, _chk(None, w), VS)  # unreachable
    assert never.warmup_due_now
    # the plan's comfort minimum then reads the return comfort from now
    pw = recovery.planning_window(w, NOW, late)
    assert pw.ready_at == NOW and (pw.start, pw.end) == (w.start, w.end)
    assert recovery.planning_window(w, NOW, roomy) == w
    assert recovery.planning_window(w, NOW, None) == w


def test_the_live_grid_holds_the_longest_horizon_the_check_may_need():
    inputs = shadow.LiveInputs(regime="x", vacation=VacationRead(_window(100.0)))
    assert shadow.data_hours(MPC, inputs, VS, NOW) == 72
    capped = VacationSettings(recovery_max_horizon_hours=48)
    assert shadow.data_hours(MPC, inputs, capped, NOW) == 48
    none = shadow.LiveInputs(regime="x", vacation=VacationRead(None, None))
    assert shadow.data_hours(MPC, none, VS, NOW) == 24
    w = _window(100.0, now=NOW + timedelta(days=2))  # not started yet: no check
    scheduled = shadow.LiveInputs(regime="x", vacation=VacationRead(w))
    assert shadow.data_hours(MPC, scheduled, VS, NOW - timedelta(days=2)) == 24


# ---------------------------------------------------------------------------
# The decision (synthetic house of the shadow tests)
# ---------------------------------------------------------------------------


MIDNIGHT = utc(2026, 11, 15, 23)
T0 = MIDNIGHT + timedelta(hours=10)  # 10:00 local, inside the day window


def _read(start: datetime, end: datetime, now: datetime = T0) -> VacationRead:
    return vacation.read_window(local(start), local(end), tz=TZ, now=now, settings=VS)


def _decide(read: VacationRead, *, data_start: datetime | None = None, vs=VS, t0=T0):
    sp = prior()
    start = data_start or t0 - timedelta(days=4)
    inputs = shadow.LiveInputs(
        regime="comfort",
        forecast=forecast_record(t0 - timedelta(minutes=50), hours=80),
        vacation=read,
    )
    hours = shadow.data_hours(MPC, inputs, vs, t0)
    d = shadow.build_live_data(
        house(start, t0 + timedelta(minutes=5)),
        start=start,
        end=t0 + timedelta(hours=hours),
        config=CCFG,
        site=SITE,
    )
    mrec = {"params": dict(sp.prior.params), "model_hash": "m"}
    return shadow.decide(
        sp, mrec, d, MPC, t0, inputs, settings=SETTINGS, vacation_settings=vs, min_observer_slots=8
    )


def test_a_reachable_warm_up_far_from_the_return_changes_nothing_but_is_recorded():
    # Return at 23:00 local: the floor, which the house already holds
    read = _read(T0 - timedelta(days=1), T0 + timedelta(days=5, hours=13))
    rec = _decide(read)
    chk = rec["inputs"]["vacation"]["recovery_check"]
    assert chk["reachable"] and chk["t_fast_hours"] == 0.0
    assert chk["slack_hours"] > 100 and chk["factor"] == 1.5
    assert chk["margin_hours"] == chk["slack_hours"]  # t_fast 0: the factor changes nothing
    assert not chk["horizon_extended"] and not chk["warmup_due_now"]
    assert rec["horizon_hours"] == 24 and rec["terminal"] is False
    assert rec["plan"]["plan_heat_slots"] == 0


def test_a_late_warm_up_extends_the_horizon_and_the_plan_reaches_the_return():
    # the hall's day minimum (23.5 degC) is out of reach of the synthetic house (about 22.5): the
    # check never fits, the return 60 h ahead is beyond the look-ahead and within the cap
    end = T0 + timedelta(hours=60)
    rec = _decide(_read(T0 - timedelta(days=1), end))
    chk = rec["inputs"]["vacation"]["recovery_check"]
    assert chk["reachable"] is False and chk["horizon_extended"] and not chk["warmup_due_now"]
    assert rec["horizon_hours"] == 66 and rec["terminal"] is True
    assert len(rec["plan"]["plan_on"]) == 66 * 4
    assert rec["plan"]["status"] in ("optimal", "gap", "time_limit")
    # the export carries the check and validates against the contract
    exported = plan_export.build_plan(rec, code_version="test")
    assert exported["inputs"]["vacation"]["recovery_check"] == chk
    jsonschema = pytest.importorskip("jsonschema")
    view = {**exported, **plan_export.resolve_mode("live", "off", live_allowed=True).fields()}
    view["summary"] = plan_export.summarise(exported, T0 + timedelta(minutes=10))
    jsonschema.validate(view, SCHEMA)


def test_beyond_the_cap_without_slack_the_plan_heats_towards_the_return_comfort_now():
    read = _read(T0 - timedelta(days=1), T0 + timedelta(days=5))  # 10:00 local: the hall's day min
    rec = _decide(read)
    chk = rec["inputs"]["vacation"]["recovery_check"]
    assert chk["warmup_due_now"] and not chk["horizon_extended"]
    assert rec["horizon_hours"] == 24 and rec["terminal"] is True
    plan = rec["plan"]
    assert plan["plan_on"][:4] == [1] * 4 and plan["plan_heat_slots"] > 24
    # the phase is the real window's: heating inside the absence is the warm-up
    assert rec["inputs"]["vacation"]["phase"] == "recovery"
    assert rec["inputs"]["vacation"]["ready_at"] == read.window.ready_at.isoformat()
    # with a smaller factor and a reachable target nothing would be due: the same window with a
    # Return at night (the floor) coasts
    night = _read(T0 - timedelta(days=1), T0 + timedelta(days=5, hours=13))
    assert _decide(night)["plan"]["plan_heat_slots"] == 0


def test_without_an_observer_state_the_check_is_missing_not_comfortable():
    read = _read(T0 - timedelta(days=1), T0 + timedelta(days=5))
    rec = _decide(read, data_start=T0 - timedelta(hours=1))
    assert rec["status"] == "no_state"
    assert rec["inputs"]["vacation"]["recovery_check"] is None
    assert rec["horizon_hours"] == 24


def test_no_check_outside_the_absence():
    scheduled = _read(T0 + timedelta(hours=2), T0 + timedelta(days=3))
    assert _decide(scheduled)["inputs"]["vacation"]["recovery_check"] is None
    ready = _read(T0 - timedelta(days=3), T0 + timedelta(hours=1))  # inside [ready_at, end)
    assert _decide(ready)["inputs"]["vacation"]["recovery_check"] is None


# ---------------------------------------------------------------------------
# The summary and the metric
# ---------------------------------------------------------------------------


def _view(phase_now: datetime, check):
    end = NOW + timedelta(days=3)
    w = VacationWindow(NOW - timedelta(days=1), end, end - timedelta(hours=2))
    return vacation.view(VacationRead(w), phase_now, guard_c=12.0, recovery_check=check)


def _slack_samples(view, name="vacation_recovery_slack_hours"):
    from battery_optimizer.service.metrics import _climate_plan_families

    mode = plan_export.resolve_mode("live", "off", live_allowed=True)
    fams = _climate_plan_families(
        {"mode": mode, "state": "no_plan", "summary": None, "vacation": view}
    )
    (fam,) = [f for f in fams if f.name.endswith(name)]
    return [s.value for s in fam.samples]


CHECK = recovery.RecoveryCheck(10.0, NOW + timedelta(hours=40), 40.0, 1.5, 45.0).to_dict()
MARGIN = "vacation_recovery_margin_hours"


def test_the_slack_gauge_has_a_sample_only_with_a_check_before_ready_at():
    assert _slack_samples(_view(NOW, CHECK)) == [40.0]
    assert _slack_samples(_view(NOW, None)) == []  # no check: no sample, never a comfortable value
    ready = _view(NOW + timedelta(days=3, hours=-1), CHECK)
    assert ready["phase"] == "ready" and _slack_samples(ready) == []
    never = recovery.RecoveryCheck(None, None, -math.inf, 1.5).to_dict()
    assert _slack_samples(_view(NOW, never)) == [-math.inf]


def test_the_margin_gauge_follows_the_same_rules_as_the_slack():
    assert _slack_samples(_view(NOW, CHECK), MARGIN) == [45.0]
    assert _slack_samples(_view(NOW, None), MARGIN) == []
    ready = _view(NOW + timedelta(days=3, hours=-1), CHECK)
    assert _slack_samples(ready, MARGIN) == []
    never = recovery.RecoveryCheck(None, None, -math.inf, 1.5).to_dict()
    assert _slack_samples(_view(NOW, never), MARGIN) == [-math.inf]
    # a record from before the margin existed: no margin sample, the slack still has one
    old = {k: v for k, v in CHECK.items() if k != "margin_hours"}
    assert _slack_samples(_view(NOW, old), MARGIN) == []
    assert _slack_samples(_view(NOW, old)) == [40.0]


def test_the_job_serves_the_latest_check_with_the_slack_at_now(tmp_path):
    from test_climate_vacation import _job

    job = _job(tmp_path)
    w = VacationWindow(NOW - timedelta(days=1), NOW + timedelta(days=3), NOW + timedelta(days=3))
    job.plan = {"inputs": {"vacation": {**w.to_dict(), "recovery_check": CHECK}}}
    later = NOW + timedelta(hours=3)
    got = job.vacation_recovery_check(w, later)
    assert got is not None and got["slack_hours"] == 37.0 and got["t_fast_hours"] == 10.0
    # the margin at now: ready_at (now + 72 h) - 3 h - t_fast 10 h
    assert got["margin_hours"] == 59.0
    other = VacationWindow(w.start, w.end + timedelta(days=1), w.ready_at)
    assert job.vacation_recovery_check(other, later) is None
    job.plan = {"inputs": {"vacation": {**w.to_dict(), "recovery_check": None}}}
    assert job.vacation_recovery_check(w, later) is None
