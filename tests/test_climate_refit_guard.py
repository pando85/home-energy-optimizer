"""Plausibility bounds of the weekly ua/q0 refit (ADR-0010, refit guard)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from climate_shadow_fakes import prior
from test_climate_vacation import T0, TZ, VS, _records, _refit_data, _refit_job

from battery_optimizer.climate import shadow
from battery_optimizer.climate.refit_guard import (
    RefitGuard,
    check,
    holdout_choice,
    override_check,
    returns,
)
from battery_optimizer.service.config import _parse_refit_guard
from battery_optimizer.service.metrics import ServiceMetrics, _climate_families

G = RefitGuard()
NAMES = ("ua", "q0")
PRIOR = {"ua": 0.0791, "q0": 0.3154}
LAST = {"ua": 0.0744, "q0": 0.3782}


def test_the_first_vacation_refit_is_rejected_with_the_reasons():
    # 20 clean days of the first vacation: air RMSE 4.6 % better than the live parameters
    reasons = check(G, NAMES, {"ua": 0.1289, "q0": 0.8938}, LAST, PRIOR)
    text = "; ".join(reasons)
    assert "ua 0.1289 is +73% from the last refit 0.0744" in text
    assert "q0 0.8938 is +136% from the last refit 0.3782" in text
    assert "q0 0.8938 is +183% from the prior 0.3154" in text
    assert "ua" in text and len(reasons) == 3


@pytest.mark.parametrize(
    "candidate",
    [
        {"ua": 0.0918, "q0": 0.476},  # the 28-day window up to 11-25
        {"ua": 0.0565, "q0": 0.2397},  # the 28-day window up to 11-18
        {"ua": 0.078, "q0": 0.48},  # 11-05 to 11-19
        dict(LAST),
    ],
)
def test_the_clean_window_refits_are_accepted(candidate):
    assert check(G, NAMES, candidate, LAST, PRIOR) == []


def test_without_a_refit_the_candidate_is_compared_with_the_prior():
    assert check(G, NAMES, {"ua": 0.1, "q0": 0.4}, None, PRIOR) == []
    reasons = check(G, NAMES, {"ua": 0.13, "q0": 0.4}, None, PRIOR)
    assert reasons and "from the prior 0.0791" in reasons[0]


def test_the_distance_from_the_prior_is_bounded_even_when_the_steps_are_small():
    # +45 % a week from the last refit, which already sits 45 % above the prior: 110 % in all
    last = {"ua": 0.0791 * 1.45, "q0": 0.3154}
    reasons = check(G, ("ua",), {"ua": 0.0791 * 2.1}, last, PRIOR)
    assert [r for r in reasons if "from the prior" in r] and not [
        r for r in reasons if "last refit" in r
    ]


def test_a_parameter_near_zero_is_judged_against_half_the_prior():
    prior_q0 = {"q0": 0.3}
    # the last refit is 0.0: a step to 0.1 is a third of the floor, a step to 0.3 is not
    assert check(G, ("q0",), {"q0": 0.05}, {"q0": 0.0}, prior_q0) == []
    assert check(G, ("q0",), {"q0": 0.3}, {"q0": 0.0}, prior_q0) != []


def test_disabled_accepts_everything_and_the_limits_are_configurable():
    wild = {"ua": 0.5, "q0": 3.0}
    assert check(replace(G, enabled=False), NAMES, wild, LAST, PRIOR) == []
    loose = RefitGuard(max_change=5.0, max_prior_deviation=10.0)
    assert check(loose, NAMES, {"ua": 0.1289, "q0": 0.8938}, LAST, PRIOR) == []
    tight = RefitGuard(max_change=0.1)
    assert check(tight, NAMES, {"ua": 0.0918, "q0": 0.476}, LAST, PRIOR) != []


def test_the_config_defaults_and_bad_values():
    assert _parse_refit_guard({}) == RefitGuard()
    assert RefitGuard().holdout_days == 7  # the held-out check is on by default
    ok = _parse_refit_guard({"enabled": False, "max_change": 0.3, "max_prior_deviation": 2})
    assert (ok.enabled, ok.max_change, ok.max_prior_deviation) == (False, 0.3, 2.0)
    held = _parse_refit_guard(
        {"holdout_days": 7, "min_holdout_gain": 0.25, "min_holdout_origins": 30}
    )
    assert (held.holdout_days, held.min_holdout_gain, held.min_holdout_origins) == (7, 0.25, 30)
    d = RefitGuard()  # the 2026-12-14 amendment is on by default
    assert (d.ship_tested, d.hold_ua_check, d.joint_margin, d.max_override_deviation) == (
        True,
        True,
        0.1,
        4.0,
    )
    off = _parse_refit_guard(
        {
            "ship_tested": False,
            "hold_ua_check": False,
            "joint_margin": 0,
            "max_override_deviation": 0,
        }
    )
    assert (off.ship_tested, off.hold_ua_check, off.joint_margin, off.max_override_deviation) == (
        False,
        False,
        0.0,
        0.0,
    )
    for raw in (
        {"ship_tested": "yes"},
        {"hold_ua_check": 1},
        {"joint_margin": -0.1},
        {"joint_margin": 1},
        {"max_override_deviation": -1},
        {"max_override_deviation": 21},
        {"return_gain": -0.1},
        {"return_gain": 1},
        {"holdout_days": -1},
        {"holdout_days": 15},
        {"holdout_days": 2.5},
        {"min_holdout_gain": 0},
        {"min_holdout_gain": 1},
        {"min_holdout_origins": 0},
        {"max_change": 0},
        {"max_change": 6},
        {"max_prior_deviation": 11},
        {"max_prior_deviation": -1},
        {"enabled": "yes"},
        {"unknown": 1},
    ):
        with pytest.raises(ValueError, match="refit_guard"):
            _parse_refit_guard(raw)


@pytest.mark.parametrize(
    ("result", "passes"),
    [
        ({"gain": 0.47, "origins": 130}, True),
        ({"gain": 0.2, "origins": 48}, True),
        ({"gain": 0.19, "origins": 130}, False),  # not better enough
        ({"gain": 0.47, "origins": 47}, False),  # too few origins
        ({"gain": -0.18, "origins": 91}, False),  # the 12-03 valley candidate
        ({"days": 0}, False),  # no held-out day, or the fit failed
    ],
)
def test_the_held_out_check_needs_the_gain_and_the_origins(result, passes):
    assert (holdout_choice(RefitGuard(holdout_days=7), result) == "joint") is passes


def _dec10(joint: float, held: float, kept: float = 0.848) -> dict:
    return {
        "origins": 130,
        "rmse_k": joint,
        "kept_rmse_k": kept,
        "gain": round(1 - joint / kept, 4),
        "held_ua": {"rmse_k": held, "gain": round(1 - held / kept, 4)},
        "gain_over_held_ua": round(1 - joint / held, 4),
    }


def test_the_joint_move_must_beat_the_gains_refitted_with_ua_held():
    # the 12-10 replay: joint 0.485, ua held 0.748, kept 0.848 on the held-out days
    assert holdout_choice(G, _dec10(0.485, 0.748)) == "joint"
    # the joint fit barely beats the ua-held fit, which beats the kept parameters: that one
    assert holdout_choice(G, _dec10(0.50, 0.53)) == "held_ua"
    # neither beats the kept parameters by min_holdout_gain
    assert holdout_choice(G, _dec10(0.75, 0.74)) is None
    # the joint fit passes on its own but not against the ua-held fit, which fails: rejected
    assert holdout_choice(G, _dec10(0.66, 0.70)) is None
    # off: the joint fit against the kept parameters alone, as on 12-10
    assert holdout_choice(replace(G, hold_ua_check=False), _dec10(0.66, 0.70)) == "joint"
    # without an alternative fit (it failed) the joint fit decides
    alone = {k: v for k, v in _dec10(0.485, 0.748).items() if k != "held_ua"}
    assert holdout_choice(G, alone) == "joint"
    assert holdout_choice(G, {**_dec10(0.485, 0.748), "origins": 47}) is None


def test_no_override_ships_parameters_past_the_outer_cap():
    # 12-10: the tested fit (q0 +249 % from the prior) passes, the full-window fit (+403 %) not
    assert override_check(G, NAMES, {"ua": 0.1452, "q0": 1.1022}, PRIOR) == []
    (reason,) = override_check(G, NAMES, {"ua": 0.1945, "q0": 1.5854}, PRIOR)
    assert reason.startswith("q0 1.585 is +403% from the prior") and "override limit" in reason
    assert override_check(replace(G, max_override_deviation=0), NAMES, {"q0": 9.0}, PRIOR) == []


#: The kept parameters and the held-out check of the 2026-12-17 refit.
DEC10 = {"ua": 0.1944981, "q0": 1.5854411}
DEC17 = {
    "origins": 103,
    "params": {"ua": 0.1433294, "q0": 0.7253116},
    "gain": 0.1577,
    "held_ua": {"params": {"ua": 0.1944981, "q0": 1.423543}, "gain": 0.0656},
    "gain_over_held_ua": 0.0986,
}


def test_a_fit_back_toward_the_prior_needs_only_the_return_gain():
    def choice(result=DEC17, guard=G, kept=DEC10):
        return holdout_choice(guard, result, NAMES, kept, PRIOR)

    assert RefitGuard().return_gain == 0.05 and _parse_refit_guard({"return_gain": 0}) == replace(
        G, return_gain=0.0
    )
    assert choice() == "joint"
    assert choice(guard=replace(G, return_gain=0.0)) is None  # the rollback: as on 12-17
    assert holdout_choice(G, DEC17) is None  # without the parameters there is no exception
    # still an improvement on unseen days, still enough origins
    assert choice({**DEC17, "gain": 0.04, "held_ua": {**DEC17["held_ua"], "gain": 0.01}}) is None
    assert choice({**DEC17, "origins": 47}) is None
    # the joint fit no better than the gains alone: those ship
    assert choice({**DEC17, "gain_over_held_ua": 0.02}) == "held_ua"
    # the same gains away from the prior are judged as before
    assert choice(kept={"ua": 0.1, "q0": 0.5}) is None
    # one parameter nearer, the other further: along the valley, not back
    assert choice(kept={"ua": 0.12, "q0": 1.5854411}) is None


def test_a_return_is_no_parameter_further_and_one_nearer():
    assert returns(NAMES, {"ua": 0.1945, "q0": 1.42}, {"ua": 0.1945, "q0": 1.59}, PRIOR)
    assert not returns(NAMES, DEC10, DEC10, PRIOR)
    assert not returns(NAMES, {"ua": 0.2, "q0": 0.4}, DEC10, PRIOR)
    # past the prior to the other side counts by its distance
    assert returns(("q0",), {"q0": 0.2}, {"q0": 0.5}, PRIOR)
    assert not returns(("q0",), {"q0": 0.1}, {"q0": 0.5}, PRIOR)


def test_the_free_rise_is_q0_over_ua():
    assert shadow.free_rise_k(PRIOR) == pytest.approx(3.987, abs=1e-3)
    assert shadow.free_rise_k({"ua": 0.1945, "q0": 1.5854}) == pytest.approx(8.151, abs=1e-3)
    assert shadow.free_rise_k({"ua": 0.0, "q0": 1.0}) is None
    assert shadow.free_rise_k({}) is None


# ---------------------------------------------------------------------------
# In the job
# ---------------------------------------------------------------------------

TODAY = T0.astimezone(TZ).date()
SEASON = prior().prior.params


def _guarded_job(tmp_path, **guard):
    job = _refit_job(tmp_path)
    guard = {"holdout_days": 0, **guard}  # the bounds alone unless a test asks for the check
    job.settings = replace(job.settings, refit_guard=RefitGuard(**guard), vacation=VS)
    job.metrics = ServiceMetrics()
    # the synthetic house fits to the parameter bounds, far from these parameters
    job.model = {
        "valid_from": "2026-11-01",
        "model_hash": "old",
        "params": {**SEASON, "ua": SEASON["ua"], "q0": SEASON["q0"]},
    }
    return job


def _counted(job, result):
    return job.metrics.registry.get_sample_value(
        "battery_optimizer_climate_shadow_refits_total", {"result": result}
    )


def test_an_implausible_refit_keeps_the_last_parameters_and_says_why(tmp_path):
    job = _guarded_job(tmp_path)
    job._maybe_refit(_refit_data(), TODAY, T0)
    assert job.model["model_hash"] == "old"
    rejected = job.refit_rejected
    assert rejected["day"] == TODAY.isoformat() and rejected["reasons"]
    assert set(rejected["candidate"]) == {"ua", "q0"}
    assert job.snapshot()["refit_rejected"] == rejected
    assert _records(tmp_path, "climate_models") == []
    (rec,) = _records(tmp_path, "climate_refit_rejections")
    assert rec["reasons"] == rejected["reasons"] and rec["kept_model_hash"] == "old"
    assert _counted(job, "rejected") == 1.0 and _counted(job, "refitted") == 0.0


def test_a_rejected_candidate_is_retried_once_a_day(tmp_path):
    job = _guarded_job(tmp_path)
    data = _refit_data()
    job._maybe_refit(data, TODAY, T0)
    job._maybe_refit(data, TODAY, T0 + timedelta(hours=1))  # same day: not computed again
    assert len(_records(tmp_path, "climate_refit_rejections")) == 1
    job._maybe_refit(data, TODAY + timedelta(days=1), T0 + timedelta(days=1))
    assert len(_records(tmp_path, "climate_refit_rejections")) == 2
    assert _counted(job, "rejected") == 2.0


def test_a_plausible_refit_is_applied_and_clears_the_rejection(tmp_path):
    job = _guarded_job(tmp_path)
    job._maybe_refit(_refit_data(), TODAY, T0)
    assert job.refit_rejected is not None
    job.settings = replace(job.settings, refit_guard=RefitGuard(enabled=False))
    job._maybe_refit(_refit_data(), TODAY + timedelta(days=1), T0 + timedelta(days=1))
    assert job.model["model_hash"] != "old" and job.refit_rejected is None
    assert _counted(job, "refitted") == 1.0


def test_without_a_model_an_implausible_fit_is_replaced_by_the_prior(tmp_path):
    job = _guarded_job(tmp_path)
    job.model = None
    job._maybe_refit(_refit_data(), TODAY, T0)
    assert job.model is not None and job.model["refitted"] is False
    assert job.model["params"] == dict(SEASON) and job.model["guard_rejected"]
    (rec,) = _records(tmp_path, "climate_models")
    assert rec["guard_rejected"] and rec["refitted"] is False
    assert _counted(job, "prior_kept") == 1.0 and _counted(job, "rejected") == 1.0


def test_the_job_is_unchanged_with_the_guard_off(tmp_path):
    job = _guarded_job(tmp_path, enabled=False)
    job._maybe_refit(_refit_data(), TODAY, T0)
    assert job.model["model_hash"] != "old" and job.refit_rejected is None
    assert _records(tmp_path, "climate_refit_rejections") == []


def test_a_candidate_the_held_out_days_confirm_is_accepted_outside_the_bounds(tmp_path):
    job = _guarded_job(tmp_path, holdout_days=4, min_holdout_origins=10)
    job._maybe_refit(_refit_data(), TODAY, T0)
    assert job.model["model_hash"] != "old" and job.refit_rejected is None
    held = job.model["guard_holdout"]
    assert held["reasons"] and held["days"] == 4 and held["last"] < TODAY.isoformat()
    assert held["gain"] >= 0.2 and held["origins"] >= 10 and set(held["params"]) == {"ua", "q0"}
    # the fit the check scored is shipped, not the full-window fit
    assert held["choice"] == "joint" and held["shipped"] == "tested"
    assert {n: job.model["params"][n] for n in ("ua", "q0")} == held["params"]
    assert held["full_window_params"] != held["params"]
    assert job.model["model_hash"] == shadow.model_hash(job.prior.prior_id, job.model["params"])
    (rec,) = _records(tmp_path, "climate_models")
    assert rec["guard_holdout"] == held
    assert rec["free_rise_k"] == shadow.free_rise_k(job.model["params"])
    assert _records(tmp_path, "climate_refit_rejections") == []
    assert _counted(job, "holdout_accepted") == 1.0 and _counted(job, "refitted") == 1.0
    snap = job.snapshot()
    assert snap["model_free_rise_k"] == rec["free_rise_k"]
    assert snap["model_params"] == {n: job.model["params"][n] for n in ("ua", "q0")}


def test_the_full_window_fit_is_shipped_with_ship_tested_off(tmp_path):
    job = _guarded_job(tmp_path, holdout_days=4, min_holdout_origins=10, ship_tested=False)
    job._maybe_refit(_refit_data(), TODAY, T0)
    held = job.model["guard_holdout"]
    assert held["shipped"] == "full_window"
    assert {n: job.model["params"][n] for n in ("ua", "q0")} == held["full_window_params"]


def test_the_ua_held_fit_is_shipped_when_the_joint_move_does_not_beat_it(tmp_path):
    job = _guarded_job(tmp_path, holdout_days=4, min_holdout_origins=10, joint_margin=0.9)
    kept_ua = job.model["params"]["ua"]
    job._maybe_refit(_refit_data(), TODAY, T0)
    held = job.model["guard_holdout"]
    assert held["choice"] == "held_ua" and held["shipped"] == "tested"
    assert job.model["params"]["ua"] == kept_ua
    assert job.model["params"]["q0"] == held["held_ua"]["params"]["q0"]
    assert held["held_ua"]["gain"] >= 0.2


def test_an_override_past_the_outer_cap_stays_rejected(tmp_path):
    # the synthetic house's tested fit is q0 -93 % from the season prior
    job = _guarded_job(tmp_path, holdout_days=4, min_holdout_origins=10, max_override_deviation=0.5)
    job._maybe_refit(_refit_data(), TODAY, T0)
    assert job.model["model_hash"] == "old"
    (rec,) = _records(tmp_path, "climate_refit_rejections")
    assert any("override limit" in r for r in rec["reasons"])
    assert rec["holdout"]["gain"] >= 0.2
    assert _counted(job, "rejected") == 1.0 and _counted(job, "holdout_accepted") == 0.0


def test_the_model_in_force_is_exported(tmp_path):
    job = _guarded_job(tmp_path)
    fams = {f.name: f for f in _climate_families(job.snapshot())}
    param = fams["battery_optimizer_climate_shadow_model_parameter"]
    assert {s.labels["name"]: s.value for s in param.samples} == {
        "ua": SEASON["ua"],
        "q0": SEASON["q0"],
    }
    (rise,) = fams["battery_optimizer_climate_shadow_model_free_rise_kelvin"].samples
    assert rise.value == shadow.free_rise_k(SEASON)


def test_a_candidate_the_held_out_days_do_not_confirm_stays_rejected(tmp_path):
    job = _guarded_job(tmp_path, holdout_days=4, min_holdout_gain=0.99, min_holdout_origins=10)
    job._maybe_refit(_refit_data(), TODAY, T0)
    assert job.model["model_hash"] == "old"
    (rec,) = _records(tmp_path, "climate_refit_rejections")
    assert rec["holdout"]["days"] == 4 and rec["holdout"]["gain"] < 0.99
    assert job.refit_rejected["holdout"] == rec["holdout"]
    assert _counted(job, "rejected") == 1.0 and _counted(job, "holdout_accepted") == 0.0


def test_the_held_out_days_are_the_last_valid_window_days_and_left_out_of_the_fit(tmp_path):
    job = _refit_job(tmp_path)
    data = _refit_data()
    skip = {TODAY - timedelta(days=1)}
    out = shadow.holdout_check(
        job.prior, data, job.cfg, TODAY, SEASON, holdout_days=3, skip_days=skip
    )
    assert (out["first"], out["last"]) == (
        (TODAY - timedelta(days=4)).isoformat(),
        (TODAY - timedelta(days=2)).isoformat(),
    )
    full = shadow.refit(job.prior, data, job.cfg, TODAY, skip_days=skip)
    assert out["params"] != {n: full["params"][n] for n in ("ua", "q0")}


@pytest.mark.parametrize("back", [0.05, 0.0])
def test_the_job_lets_a_fit_back_toward_the_prior_in(tmp_path, monkeypatch, back):
    job = _guarded_job(tmp_path, holdout_days=7, return_gain=back)
    ua, q0 = SEASON["ua"], SEASON["q0"]
    kept = {"ua": 2.4 * ua, "q0": 5.0 * q0}
    job.model["params"] = {**SEASON, **kept}
    tested = {"ua": 1.8 * ua, "q0": 2.3 * q0}
    held_ua = {"params": {"ua": kept["ua"], "q0": 4.5 * q0}, "rmse_k": 0.462, "gain": 0.066}
    result = {**DEC17, "params": tested, "held_ua": held_ua, "rmse_k": 0.417, "kept_rmse_k": 0.495}
    result |= {"days": 7, "first": "2026-12-10", "last": "2026-12-16"}
    monkeypatch.setattr(shadow, "holdout_check", lambda *a, **k: result)
    fit = {"ua": 1.77 * ua, "q0": 1.87 * q0}
    model = {"params": {**SEASON, **fit}, "reestimated": ["ua", "q0"], "window": {}}
    assert job._plausible(model, None, TODAY, T0, ()) is (back > 0)
    if back:
        assert {n: model["params"][n] for n in NAMES} == tested
        assert model["guard_holdout"]["choice"] == "joint"
    else:
        assert job.refit_rejected["holdout"] == result
