"""Plausibility bounds of the weekly ua/q0 refit (ADR-0010, refit guard)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from climate_shadow_fakes import prior
from test_climate_vacation import T0, TZ, VS, _records, _refit_data, _refit_job

from battery_optimizer.climate import shadow
from battery_optimizer.climate.refit_guard import RefitGuard, check, holdout_passes
from battery_optimizer.service.config import _parse_refit_guard
from battery_optimizer.service.metrics import ServiceMetrics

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
    for raw in (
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
    assert holdout_passes(RefitGuard(holdout_days=7), result) is passes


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
    (rec,) = _records(tmp_path, "climate_models")
    assert rec["guard_holdout"] == held
    assert _records(tmp_path, "climate_refit_rejections") == []
    assert _counted(job, "holdout_accepted") == 1.0 and _counted(job, "refitted") == 1.0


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
