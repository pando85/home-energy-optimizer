"""The three-node vacation model (ADR-0011): equations, heat law, observer, gains, wiring."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import numpy as np
import pytest
from climate_shadow_fakes import (
    CCFG,
    MPC,
    SETTINGS,
    SITE,
    FakeSamples,
    forecast_record,
    house,
    prior,
    utc,
)

from battery_optimizer.climate import plan_export, shadow, vacation, walls
from battery_optimizer.climate.vacation import VacationRead, VacationSettings, VacationWindow
from battery_optimizer.features import RawSeries
from battery_optimizer.service.climate_shadow import WALLS_STATE_FILE, ClimateShadowJob
from battery_optimizer.service.config import ClimateShadowSettings, load_service_config
from battery_optimizer.service.sink import ShadowSink

STEP_US = 900_000_000
PARAMS = {
    "c_a": 4.0,
    "c_s": 1.6,
    "c_e": 36.0,
    "k": 0.8,
    "k_ae": 0.33,
    "ua_e": 0.005,
    "ua_a": 0.094,
    "g_el": 1.0,
    "q_c": 0.0,
    "q_occ": 0.1,
    "g_s": 0.0,
    **{f"g{i}": 0.02 * (i % 3) for i in range(8)},
}


def walls_prior(**kw) -> walls.WallsPrior:
    return walls.WallsPrior(
        params={**PARAMS, **kw},
        n_diurnal=8,
        law=walls.DatasheetHeatLaw(0.6, 0.8),
        process_var=(2.5e-3, 1e-3, 1e-5),
        meas_var=0.0025,
        gain_default_kw=0.3,
        lineage={"synthetic": True},
    )


# ---------------------------------------------------------------------------
# Equations and heat law
# ---------------------------------------------------------------------------


def test_the_capacity_table_interpolates_and_holds_its_edges():
    assert walls.capacity_kw(7.0, 35.0) == pytest.approx(9.0)
    assert walls.capacity_kw(2.0, 25.0) == pytest.approx(6.96)
    # half way between 2 and 7 degC at 35 degC water
    assert walls.capacity_kw(4.5, 35.0) == pytest.approx(8.0)
    # below -7 degC and below 25 degC water the edge holds
    assert walls.capacity_kw(-12.0, 20.0) == pytest.approx(6.39)
    grid = walls.capacity_kw(np.array([[0.0], [10.0]]), np.array([[25.0, 35.0]]))
    assert grid.shape == (2, 2)


def test_the_heat_law_is_the_slab_law_capped_by_the_scaled_datasheet():
    law = walls.DatasheetHeatLaw(h_e=0.6, scale=0.8)
    # small spread: the slab law
    assert law.power(7.0, 25.0, 20.0) == pytest.approx(3.0)
    # large spread: the cap, 0.8 x 9.0 kW at 7 degC / 35 degC
    assert law.power(7.0, 35.0, 10.0) == pytest.approx(7.2)
    # never negative
    assert law.power(7.0, 20.0, 25.0) == 0.0


def test_the_empty_house_settles_at_the_gain_over_the_outdoor_conductance():
    """No heat, unoccupied, a constant gain: the steady state of the discrete model."""
    p = {**PARAMS, "ua_e": 0.0, "q_c": 0.05}
    ad, bd = walls.matrices(p, 8)
    w = np.zeros(bd.shape[1])
    w[1] = 5.0  # outdoor
    w[3] = 1.0  # constant
    w[4] = 0.4  # P_el
    x = np.linalg.solve(np.eye(3) - ad, bd @ w)
    assert x[0] == pytest.approx(5.0 + (0.4 + 0.05) / p["ua_a"], abs=1e-6)
    assert x[1] == pytest.approx(x[0]) and x[2] == pytest.approx(x[0])


def test_occupancy_switches_the_occupied_gains_off():
    ad, bd = walls.matrices(PARAMS, 8)
    extra = walls.extra_columns(np.full(4, 0.3), np.array([1, 1, 0, 0]), np.ones((4, 8)))
    assert extra.shape == (4, 10)
    assert (extra[2:, 1:] == 0).all() and (extra[:2, 1:] == 1).all()
    assert (extra[:, 0] == 0.3).all()


def test_the_mpc_model_has_three_states_and_the_datasheet_law():
    sp = prior()
    m = walls_prior().model(sp.prior.cap, sp.prior.rooms)
    assert m.n_states == 3 and m.name == walls.MODEL_NAME
    assert list(m.capacities) == [4.0, 1.6, 36.0]
    a, bq = m.dynamics()
    assert a.shape == (3, 3) and bq[1] > bq[0] > 0  # heat enters the slab
    assert m.describe()["heat_law"]["kind"] == "datasheet"


# ---------------------------------------------------------------------------
# Observer
# ---------------------------------------------------------------------------


def _truth(n: int, prior_: walls.WallsPrior, x0, seed: int = 0):
    ad, bd = prior_.matrices()
    rng = np.random.default_rng(seed)
    t = np.arange(n)
    q = np.where((t % 96 >= 8) & (t % 96 < 32), 3.0, 0.0)
    w = np.zeros((n, bd.shape[1]))
    w[:, 0] = q
    w[:, 1] = 6.0 + 3.0 * np.sin(2 * np.pi * t / 96)
    w[:, 3] = 1.0
    w[:, 4] = 0.3
    xs = np.empty((n + 1, 3))
    xs[0] = x0
    for i in range(n):
        xs[i + 1] = ad @ xs[i] + bd @ w[i]
    y = xs[1:, 0] + rng.normal(0, 0.02, n)
    return w, y, xs


def test_the_observer_finds_the_walls_from_the_air_alone():
    p = walls_prior()
    n = 96 * 10
    w, y, xs = _truth(n, p, np.array([20.0, 20.0, 14.0]))
    starts = np.arange(n, dtype=np.int64) * STEP_US
    obs = p.observer()
    est, age, end = obs.run(None, starts, w, y)
    assert np.isnan(est[0]).all() and age[1] == 0  # starts at the first measured air
    assert end is not None and end.t_us == n * STEP_US and end.age_slots == n - 1
    assert abs(end.x[0] - xs[-1, 0]) < 0.1
    assert abs(end.x[2] - xs[-1, 2]) < 0.5  # the walls, never measured
    assert end.p[2, 2] < walls.RESTART_SIGMA_K[2] ** 2


def test_the_observer_continues_from_its_state_and_bridges_holes():
    p = walls_prior()
    n = 96 * 4
    w, y, _xs = _truth(n, p, np.array([21.0, 21.0, 18.0]))
    starts = np.arange(n, dtype=np.int64) * STEP_US
    obs = p.observer()
    _e, _a, mid = obs.run(None, starts[:200], w[:200], y[:200])
    w2, y2 = w.copy(), y.copy()
    w2[250:260, 0] = np.nan  # no heat reading
    w2[260:270, 1] = np.nan  # no outdoor reading: the last one held
    y2[270:280] = np.nan  # no room reading: no update
    est, age, end = obs.run(mid, starts, w2, y2)
    assert np.isnan(est[:200]).all() and age[200] == mid.age_slots
    assert np.isfinite(est[200:]).all() and end is not None
    # a re-decision of the same boundary returns the state unchanged
    _e, _a, again = obs.run(end, starts, w2, y2)
    assert again is end


def test_a_state_before_the_data_is_propagated_open_loop_and_one_from_the_future_ignored():
    p = walls_prior()
    obs = p.observer()
    state = walls.ObserverState(np.array([20.0, 20.0, 18.0]), np.eye(3) * 0.01, 0, 50)
    n = 8
    starts = (np.arange(n, dtype=np.int64) + 96) * STEP_US  # one day after the state
    w = np.zeros((n, 14))
    w[:, 1] = 5.0
    w[:, 3] = 1.0
    y = np.full(n, np.nan)
    est, age, end = obs.run(state, starts, w, y)
    assert age[0] == 50 + 96 and est[0, 0] < 20.0  # cooled for a day without heat
    assert end.p[0, 0] > 0.01  # the uncertainty grew (no measurement)
    future = walls.ObserverState(state.x, state.p, int(starts[-1]) + 10 * STEP_US, 5)
    _e, _a, restarted = obs.run(future, starts, w, np.full(n, 20.0))
    assert restarted is not None and restarted.age_slots == n - 1


def test_the_state_file_round_trips_and_belongs_to_its_prior(tmp_path):
    state = walls.ObserverState(np.array([20.0, 21.0, 18.0]), np.eye(3) * 0.1, 123 * STEP_US, 7)
    path = tmp_path / "x" / "state.json"
    walls.save_state(path, state, "abc123")
    back = walls.load_state(path, "abc123")
    assert back is not None and back.t_us == state.t_us and back.age_slots == 7
    assert np.allclose(back.x, state.x) and np.allclose(back.p, state.p)
    assert walls.load_state(path, "other") is None
    assert walls.load_state(tmp_path / "missing.json", "abc123") is None
    path.write_text("{")
    assert walls.load_state(path, "abc123") is None


def test_the_prior_is_content_addressed(tmp_path):
    p = walls_prior()
    raw = json.loads(json.dumps(p.to_dict()))
    assert walls.WallsPrior.from_dict(raw).prior_id == p.prior_id
    d = tmp_path / walls.PRIORS_DIR / p.prior_id
    d.mkdir(parents=True)
    (d / "prior.json").write_text(json.dumps(raw))
    assert walls.find_walls_prior(tmp_path, p.prior_id[:6]).prior_id == p.prior_id
    raw["params"]["k"] = 0.9
    (d / "prior.json").write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="hashes to"):
        walls.find_walls_prior(tmp_path, p.prior_id)
    with pytest.raises(ValueError, match="matches 0"):
        walls.find_walls_prior(tmp_path, "ffffff")


# ---------------------------------------------------------------------------
# Gains
# ---------------------------------------------------------------------------


def _series(key: str, t_s: np.ndarray, v: np.ndarray) -> RawSeries:
    e, m = walls.GAIN_SOURCES[key]
    return RawSeries(e, m, "", np.asarray(t_s, np.int64) * 1_000_000, np.asarray(v, float))


def test_the_gain_is_gross_load_minus_the_heat_pump_branch():
    t = np.arange(0, 8 * 900, 60)
    edges = np.arange(0, 9 * 900, 900, dtype=np.int64) * 1_000_000
    series = {
        "walls_grid_w": _series("walls_grid_w", t, np.full(t.size, 600.0)),
        "walls_hp_branch_w": _series("walls_hp_branch_w", t, np.full(t.size, 100.0)),
    }
    # no battery series: no battery
    assert walls.gain_history(series, edges) == pytest.approx(np.full(8, 0.5))
    # a battery from slot 4 on discharging 0.1 kWh per slot (0.4 kW)
    tb = t[t >= 4 * 900]
    series["walls_charge_kwh"] = _series("walls_charge_kwh", tb, np.full(tb.size, 10.0))
    series["walls_discharge_kwh"] = _series(
        "walls_discharge_kwh", tb, 20.0 + (tb - 4 * 900) / 900 * 0.1
    )
    p = walls.gain_history(series, edges)
    assert p[:4] == pytest.approx(np.full(4, 0.5))
    assert p[5:] == pytest.approx(np.full(3, 0.9), abs=0.02)


def test_the_gain_holds_a_short_hole_and_floors_at_zero():
    t = np.arange(0, 30 * 900, 60)
    t = t[(t < 5 * 900) | (t >= 10 * 900)]
    edges = np.arange(0, 31 * 900, 900, dtype=np.int64) * 1_000_000
    series = {
        "walls_grid_w": _series("walls_grid_w", t, np.full(t.size, 300.0)),
        "walls_hp_branch_w": _series("walls_hp_branch_w", t, np.full(t.size, 500.0)),
    }
    p = walls.gain_history(series, edges)
    assert (p[np.isfinite(p)] == 0.0).all()
    assert np.isfinite(p[5:10]).all()  # held


def test_the_gain_forecast_follows_occupancy_and_hour():
    n = 96 * 3
    hours = (np.arange(n) // 4) % 24
    p = np.where(hours < 12, 0.3, 0.6)
    occ = np.ones(n)
    fc = walls.gain_forecast(p, occ, hours, np.array([1, 1, 0]), np.array([3, 15, 3]), 0.25)
    assert fc[0] == pytest.approx(0.3) and fc[1] == pytest.approx(0.6)
    assert fc[2] == 0.25  # no empty-house history: the fit's default
    occ[-96:] = 0
    p[-96:] = 0.2
    fc = walls.gain_forecast(p, occ, hours, np.array([0]), np.array([15]), 0.25)
    assert fc[0] == pytest.approx(0.2)


def test_occupancy_marks_the_vacation_windows():
    starts = np.arange(10, dtype=np.int64) * STEP_US
    occ = walls.occupancy(starts, [(2 * STEP_US, 5 * STEP_US)])
    assert occ.tolist() == [1, 1, 0, 0, 0, 1, 1, 1, 1, 1]


# ---------------------------------------------------------------------------
# Which model plans
# ---------------------------------------------------------------------------

T0 = utc(2026, 11, 16, 9)


def _vm(state_at=T0, **kw) -> shadow.VacationModel:
    st = walls.ObserverState(np.array([20.0, 20.0, 19.0]), np.eye(3) * 0.01, 0, 500)
    st = replace(st, t_us=int(state_at.timestamp() * 1e6)) if state_at else None
    return shadow.VacationModel(walls_prior(), st, np.zeros(10), np.ones(10), **kw)


def test_the_three_node_model_plans_only_inside_an_active_vacation():
    vs = VacationSettings()
    win = VacationWindow(T0 - timedelta(days=1), T0 + timedelta(days=2), T0 + timedelta(hours=46))
    pm = shadow.planning_model
    assert pm(vs, win, T0, _vm())["name"] == walls.MODEL_NAME
    assert pm(vs, None, T0, _vm())["reason"] == "no_vacation"
    later = VacationWindow(T0 + timedelta(hours=1), T0 + timedelta(days=2), T0 + timedelta(days=1))
    assert pm(vs, later, T0, _vm())["reason"] == "no_vacation"  # scheduled, not active
    assert pm(replace(vs, model="air_slab"), win, T0, _vm())["reason"] == "config"
    assert pm(vs, win, T0, None)["reason"] == "no_walls_prior"
    assert pm(vs, win, T0, _vm(state_at=None))["reason"] == "no_observer_state"
    assert pm(vs, win, T0, _vm(state_at=T0 - timedelta(hours=1)))["reason"] == "no_observer_state"
    assert pm(vs, win, T0, _vm(error="walls_error"))["reason"] == "walls_error"


def _decide(read, vm, hours=24, vs=None):
    sp = prior()
    start = T0 - timedelta(days=4)
    d = shadow.build_live_data(
        house(start, T0 + timedelta(minutes=5)),
        start=start,
        end=T0 + timedelta(hours=hours),
        config=CCFG,
        site=SITE,
    )
    if vm is not None:
        n = d.n
        vm = replace(vm, p_el=np.full(n, 0.3), occupied=np.zeros(n))
    inputs = shadow.LiveInputs(
        regime="comfort",
        forecast=forecast_record(T0 - timedelta(minutes=50), hours=80),
        vacation=read,
    )
    return shadow.decide(
        sp,
        {"params": dict(sp.prior.params), "model_hash": "m"},
        d,
        MPC,
        T0,
        inputs,
        settings=SETTINGS,
        vacation_settings=vs or VacationSettings(),
        vacation_model=vm,
    )


def _read(end_in_hours: float):
    end = T0 + timedelta(hours=end_in_hours)
    return VacationRead(VacationWindow(T0 - timedelta(days=2), end, end - timedelta(hours=2)))


def test_a_vacation_decision_plans_with_the_three_node_model_and_keeps_the_gate_origin():
    rec = _decide(_read(30), _vm(), hours=36)
    assert rec["status"] == "planned"
    pm = rec["planning_model"]
    assert pm["name"] == walls.MODEL_NAME and pm["reason"] == "vacation"
    assert len(pm["x0"]) == 3 and pm["prior_id"] == walls_prior().prior_id
    assert len(rec["origin"]["x0"]) == 2  # the scoring and the gate read the current model
    assert rec["inputs"]["vacation"]["planning_model"] == walls.MODEL_NAME
    # the cold house (19 to 20 degC) warms up before the return
    assert rec["plan"]["plan_heat_slots"] > 0
    assert rec["inputs"]["vacation"]["recovery_start"] is not None
    jsonschema = pytest.importorskip("jsonschema")
    from test_climate_vacation import SCHEMA

    exported = plan_export.build_plan(rec, code_version="test")
    view = {**exported, **plan_export.resolve_mode("live", "off", live_allowed=True).fields()}
    view["summary"] = plan_export.summarise(exported, T0 + timedelta(minutes=10))
    jsonschema.validate(view, SCHEMA)


def test_the_switch_and_the_fall_backs_plan_with_the_current_model():
    rec = _decide(_read(30), _vm(), hours=36, vs=VacationSettings(model="air_slab"))
    assert rec["planning_model"]["name"] == "air_slab"
    assert rec["inputs"]["vacation"]["planning_model"] == "air_slab"
    assert rec["status"] == "planned"
    rec = _decide(_read(30), _vm(state_at=None), hours=36)
    assert rec["planning_model"] == {
        "name": "air_slab",
        "reason": "no_observer_state",
        "prior_id": walls_prior().prior_id,
    }
    rec = _decide(VacationRead(None, None), _vm())
    assert rec["planning_model"]["reason"] == "no_vacation"
    assert rec["inputs"]["vacation"]["planning_model"] == "air_slab"


# ---------------------------------------------------------------------------
# The service job: the observer runs every decision and survives a restart
# ---------------------------------------------------------------------------


class GainSamples(FakeSamples):
    """The synthetic house plus the internal-gain series (0.6 kW gross, 0.1 kW branch)."""

    def __init__(self, start, end):
        super().__init__(start, end)
        ref = next(iter(self.data.values()))
        self.data["walls_grid_w"] = RawSeries(
            *walls.GAIN_SOURCES["walls_grid_w"], "", ref.t_us, np.full(ref.t_us.size, 600.0)
        )
        self.data["walls_hp_branch_w"] = RawSeries(
            *walls.GAIN_SOURCES["walls_hp_branch_w"], "", ref.t_us, np.full(ref.t_us.size, 100.0)
        )


MIDNIGHT = utc(2026, 11, 15, 23)


def _job(tmp_path, wp):
    return ClimateShadowJob(
        settings=ClimateShadowSettings(enabled=True, prior="abcdef"),
        climate_config=CCFG,
        mpc_config=MPC,
        prior=prior(),
        site=SITE,
        sink=ShadowSink(tmp_path),
        data_dir=tmp_path,
        samples=GainSamples(MIDNIGHT - timedelta(days=10), MIDNIGHT + timedelta(days=3)),
        code_version="test",
        plan_settings=SETTINGS,
        walls_prior=wp,
    )


def test_the_job_runs_and_persists_the_three_node_observer_every_decision(tmp_path):
    wp = walls_prior()
    job = _job(tmp_path, wp)
    now = MIDNIGHT + timedelta(hours=10, minutes=5)
    out = job.run_once(now, shadow.LiveInputs(regime="comfort"))
    assert out["status"] == "planned"
    t0 = MIDNIGHT + timedelta(hours=10)
    assert job.walls_state is not None and job.walls_state.t_us == int(t0.timestamp() * 1e6)
    saved = walls.load_state(tmp_path / WALLS_STATE_FILE, wp.prior_id)
    assert saved is not None and saved.t_us == job.walls_state.t_us
    snap = job.snapshot()["walls"]
    assert snap["prior_id"] == wp.prior_id and snap["error"] is None
    assert snap["observer_age_slots"] > 96
    # a new process continues from the file, one hour later
    job2 = _job(tmp_path, wp)
    job2.run_once(now + timedelta(hours=1), shadow.LiveInputs(regime="comfort"))
    assert job2.walls_state.t_us == saved.t_us + 4 * STEP_US
    assert job2.walls_state.age_slots == saved.age_slots + 4


def test_the_job_plans_a_vacation_with_the_three_node_model(tmp_path):
    job = _job(tmp_path, walls_prior())
    t0 = MIDNIGHT + timedelta(hours=10)
    win = VacationWindow(t0 - timedelta(days=1), t0 + timedelta(days=4), t0 + timedelta(days=4))
    inputs = shadow.LiveInputs(regime="comfort", vacation=VacationRead(win))
    job.run_once(t0 + timedelta(minutes=5), inputs)
    rec = job.plan
    assert rec is not None
    assert rec["inputs"]["vacation"]["planning_model"] == walls.MODEL_NAME


def test_without_a_walls_prior_the_job_records_the_fall_back(tmp_path):
    job = _job(tmp_path, None)
    t0 = MIDNIGHT + timedelta(hours=10)
    win = VacationWindow(t0 - timedelta(days=1), t0 + timedelta(days=4), t0 + timedelta(days=4))
    job.run_once(
        t0 + timedelta(minutes=5), shadow.LiveInputs(regime="comfort", vacation=VacationRead(win))
    )
    assert job.plan["inputs"]["vacation"]["planning_model"] == "air_slab"
    assert job.snapshot()["walls"] is None
    assert not (tmp_path / WALLS_STATE_FILE).exists()


def test_the_sources_add_the_gain_series_only_for_the_walls_model():
    assert not set(walls.GAIN_SOURCES) & set(shadow.live_sources(None))
    assert set(walls.GAIN_SOURCES) <= set(shadow.live_sources(None, gain=True))


def test_the_vacation_model_config(tmp_path):
    vs = VacationSettings()
    assert vs.model == "air_slab_walls" and vs.walls_prior is None
    base = load_service_config(None).climate_shadow.vacation
    assert base.model == "air_slab_walls" and base.walls_prior is None


@pytest.mark.parametrize(
    ("raw", "match"),
    [({"model": "walls"}, "model must be one of"), ({"walls_prior": "XYZ"}, "walls_prior")],
)
def test_a_bad_vacation_model_config_is_refused(raw, match):
    from battery_optimizer.service.config import _parse_vacation

    with pytest.raises(ValueError, match=match):
        _parse_vacation(raw)
    assert _parse_vacation({"model": "air_slab", "walls_prior": "abc123"}).walls_prior == "abc123"


def test_the_view_carries_the_planning_model():
    read = VacationRead(None, None)
    assert vacation.view(read, T0, guard_c=12.0)["planning_model"] is None
    assert plan_export.NO_VACATION["planning_model"] is None


def test_build_job_loads_the_walls_prior_and_falls_back_without_it(tmp_path, monkeypatch):
    from service_fakes import write_service_config
    from test_climate_shadow_service import ENABLED, REPO

    from battery_optimizer.service.climate_shadow import build_job

    data = tmp_path / "data"
    sp = prior()
    shadow.save_prior(data, sp)
    (data / "climate").mkdir()
    (data / "climate" / "site.yaml").write_text("latitude: 40.0\nlongitude: 0.0\n")
    wp = walls_prior()
    d = data / walls.PRIORS_DIR / wp.prior_id
    d.mkdir(parents=True)
    (d / "prior.json").write_text(json.dumps(wp.to_dict()))
    overrides = {
        **ENABLED,
        "climate_shadow.prior": sp.prior_id[:8],
        "climate_shadow.climate_config": str(REPO / "config" / "climate.yaml"),
        "climate_shadow.mpc_config": str(REPO / "config" / "climate-mpc.yaml"),
        "climate_shadow.vacation.walls_prior": wp.prior_id,
    }
    config = load_service_config(write_service_config(tmp_path, **overrides))
    job = build_job(config, data_dir=data, sink=ShadowSink(data), code_version="t", samples=print)
    assert job.walls_prior is not None and job.walls_prior.prior_id == wp.prior_id
    overrides["climate_shadow.vacation.walls_prior"] = "ffffff"
    config = load_service_config(write_service_config(tmp_path, **overrides))
    job = build_job(config, data_dir=data, sink=ShadowSink(data), code_version="t", samples=print)
    assert job.walls_prior is None  # logged; vacations are planned by the current model


def test_the_recovery_check_simulates_with_the_model_that_plans(monkeypatch):
    """The recovery check (ADR-0010 amendment 2026-12-03) reads the same inputs as the plan: the
    three-node model's state and columns when it plans, the two-state model's otherwise."""
    from battery_optimizer.climate import recovery

    seen = []
    real = recovery.check

    def spy(inp, *args, **kw):
        seen.append((inp["model"].name, len(inp["x0"]), inp["ex"].diurnal.shape[1]))
        return real(inp, *args, **kw)

    monkeypatch.setattr(recovery, "check", spy)
    rec = _decide(_read(60), _vm(), hours=72)
    assert rec["planning_model"]["name"] == walls.MODEL_NAME
    chk = rec["inputs"]["vacation"]["recovery_check"]
    assert chk is not None and chk["factor"] == 1.5
    _decide(_read(60), _vm(), hours=72, vs=VacationSettings(model="air_slab"))
    assert seen == [(walls.MODEL_NAME, 3, 10), ("b2d", 2, 8)]
