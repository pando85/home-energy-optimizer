"""The weekly live refit of the COP lift table (``climate_shadow.cop_refit``)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import numpy as np
import pytest
from climate_shadow_fakes import CCFG, MPC, cop, prior
from test_climate_vacation import T0, TZ, _records, _refit_job
from test_climate_vacation import _refit_data as _raw_data

from battery_optimizer.climate import shadow
from battery_optimizer.climate.cop import (
    MIN_BIN_ROWS,
    CopModel,
    HourlyRows,
    _non_increasing,
    refit_lift_table,
)
from battery_optimizer.service.config import CopRefit, _parse_cop_refit
from battery_optimizer.service.metrics import ServiceMetrics, _climate_families

TODAY = T0.astimezone(TZ).date()
LOOSE = CopRefit(min_hours=20, min_bins=2)


def _refit_data():
    """The synthetic house with its outdoor known in the compressor runs too (the service fills
    them from the archived forecast, ``outdoor_fill``, before the refit)."""
    d = _raw_data()
    t = d.t_out_debiased
    ramp = 2.0 + 6.0 * (np.arange(t.size) % 8) / 8.0  # several lift bins
    return replace(d, t_out_debiased=np.where(np.isfinite(t), t, ramp))


def _rows(lifts_cops: list[tuple[float, float, int]]) -> HourlyRows:
    """Rows of 1 kWh of heat each: *n* hours at lift *lift* with COP *cop*, outdoor 5 degC."""
    lift = np.concatenate([np.full(n, x) for x, _c, n in lifts_cops])
    c = np.concatenate([np.full(n, v) for _x, v, n in lifts_cops])
    n = lift.size
    zeros = np.zeros(n)
    return HourlyRows(
        hour_start_us=np.arange(n, dtype=np.int64),
        day=np.zeros(n, dtype=np.int64),
        season=np.full(n, "", dtype=object),
        fit_month=np.ones(n, dtype=bool),
        gate_month=np.ones(n, dtype=bool),
        q=np.ones(n),
        e=1.0 / c,
        t_flow=5.0 + lift,
        t_out=np.full(n, 5.0),
        starts=zeros,
        hours_on=np.ones(n),
        exclusions={},
    )


def test_pool_adjacent_violators_makes_the_cop_non_increasing():
    # (edge, Q, E, n): 26 -> 3.9, 28 -> 4.0 violate; pooled to (7.8 + 8) / (2 + 2) = 3.95
    bins = [
        (14.0, 48.4, 10.0, 16),
        (24.0, 40.7, 10.0, 13),
        (26.0, 7.8, 2.0, 20),
        (28.0, 8.0, 2.0, 10),
    ]
    table = _non_increasing(bins)
    assert [row[0] for row in table] == [14.0, 24.0, 26.0, 28.0]
    assert [row[2] for row in table] == [16, 13, 20, 10]
    assert table[2][1] == pytest.approx(3.95) and table[3][1] == pytest.approx(3.95)
    cops = [row[1] for row in table]
    assert all(a >= b for a, b in zip(cops, cops[1:], strict=False))


def test_the_refit_replaces_the_lift_table_and_keeps_the_rest():
    base = cop()
    rows = _rows([(14.5, 4.8, 40), (18.5, 4.6, 40), (24.5, 4.0, 30), (30.5, 9.0, 5)])
    model, info = refit_lift_table(base, rows, min_hours=100, min_bins=3)
    assert model is not None and info["reason"] is None
    # the 30 K bin has fewer than MIN_BIN_ROWS hours: left out, it reads the nearest bin
    assert 5 < MIN_BIN_ROWS and [row[0] for row in model.lift_table] == [14.0, 18.0, 24.0]
    assert [round(row[1], 3) for row in model.lift_table] == [4.8, 4.6, 4.0]
    assert model.selected == "lift_table" and model.table == base.table
    assert model.train_seasons == ("live",) and model.n_train_rows == 110
    assert CopModel.from_dict(model.to_dict()) == model
    assert info["bins"] == 3 and info["binned_hours"] == 110 and info["hours"] == 115
    # the five 30 K hours at COP 9 read the 24 K bin (COP 4): the refitted table over-predicts them
    assert info["ratio"] == pytest.approx(1.028, abs=0.001) and info["base_ratio"] != info["ratio"]


@pytest.mark.parametrize(
    ("spec", "kw", "reason"),
    [
        ([(14.5, 4.8, 40), (18.5, 4.6, 40)], {"min_hours": 100, "min_bins": 2}, "too_few_hours"),
        ([(14.5, 4.8, 80), (18.5, 4.6, 40)], {"min_hours": 100, "min_bins": 3}, "too_few_bins"),
        ([], {"min_hours": 1, "min_bins": 2}, "too_few_hours"),
    ],
)
def test_a_thin_window_keeps_the_prior(spec, kw, reason):
    model, info = refit_lift_table(cop(), _rows(spec) if spec else _rows([(1, 1, 0)]), **kw)
    assert model is None and info["reason"] == reason


def test_only_a_lift_table_model_is_refitted():
    model, info = refit_lift_table(
        cop().with_selected("table"),
        _rows([(14.5, 4.8, 80), (18.5, 4.6, 80)]),
        min_hours=1,
        min_bins=2,
    )
    assert model is None and info["reason"] == "base_not_lift_table"


def test_the_config_defaults_and_bad_values():
    assert _parse_cop_refit({}) == CopRefit() and CopRefit().enabled is True
    assert CopRefit().min_hours == 100 and CopRefit().min_bins == 3 and CopRefit().monotone
    ok = _parse_cop_refit({"enabled": False, "min_hours": 50, "min_bins": 2, "monotone": False})
    assert ok == CopRefit(enabled=False, min_hours=50, min_bins=2, monotone=False)
    for bad in ({"min_hours": 0}, {"min_bins": 1}, {"enabled": "yes"}, {"unknown": 1}):
        with pytest.raises(ValueError, match="cop_refit"):
            _parse_cop_refit(bad)


def test_refit_cop_fits_the_live_window():
    out = shadow.refit_cop(prior(), _refit_data(), CCFG, MPC, TODAY, min_hours=20, min_bins=2)
    assert out["refitted"] is True and out["window_days"] > 0
    model = CopModel.from_dict(out["model"])
    # the synthetic house runs at COP 4 (1.6 kW of heat for 0.4 kW)
    assert all(row[1] == pytest.approx(4.0, rel=0.02) for row in model.lift_table)
    assert out["model_id"] == model.model_id[:12]


def _job(tmp_path, rule=LOOSE):
    job = _refit_job(tmp_path)
    job.settings = replace(job.settings, cop_refit=rule)
    job.metrics = ServiceMetrics()
    return job


def test_the_weekly_refit_records_the_cop_and_the_plan_uses_it(tmp_path):
    job = _job(tmp_path)
    job._maybe_refit(_refit_data(), TODAY, T0)
    (rec,) = _records(tmp_path, "climate_models")
    assert rec["cop"]["refitted"] is True and rec["cop"]["fitted_on"] == TODAY.isoformat()
    model, source = job.cop_in_force()
    assert source == "live" and model == CopModel.from_dict(rec["cop"]["model"])
    status = job.snapshot()["cop"]
    assert status["source"] == "live" and status["refit"]["refitted"] is True
    fams = {f.name: f for f in _climate_families(job.snapshot())}
    (live,) = fams["battery_optimizer_climate_shadow_cop_live"].samples
    assert live.value == 1.0
    assert fams["battery_optimizer_climate_shadow_cop_lift_table"].samples


def test_switched_off_the_plan_uses_the_prior_and_nothing_is_fitted(tmp_path):
    job = _job(tmp_path, CopRefit(enabled=False))
    job._maybe_refit(_refit_data(), TODAY, T0)
    (rec,) = _records(tmp_path, "climate_models")
    assert "cop" not in rec
    assert job.cop_in_force() == (job.prior.cop_model, "prior")
    # a refitted record in force is ignored too: the switch is the rollback
    job.model = {**job.model, "cop": {"refitted": True, "model": cop().to_dict()}}
    assert job.cop_in_force()[1] == "prior"


def test_a_thin_window_keeps_the_prior_table_and_says_why(tmp_path):
    job = _job(tmp_path, CopRefit(min_hours=10_000))
    job._maybe_refit(_refit_data(), TODAY, T0)
    assert job.model["cop"] == {**job.model["cop"], "refitted": False, "reason": "too_few_hours"}
    assert job.cop_in_force()[1] == "prior"


def test_a_model_in_force_without_a_cop_refit_is_backfilled_once(tmp_path):
    job = _job(tmp_path)
    data = _refit_data()
    job.model = {
        "valid_from": TODAY.isoformat(),
        "model_hash": "m",
        "prior_id": job.prior.prior_id,
        "mpc_config_sha256": job.cfg.sha256,
        "params": dict(prior().prior.params),
        "written_at": (T0 - timedelta(days=1)).isoformat(),
    }
    job._maybe_refit(data, TODAY, T0)  # not due: only the COP is fitted
    job._maybe_refit(data, TODAY, T0 + timedelta(hours=1))
    (rec,) = _records(tmp_path, "climate_models")
    assert rec["model_hash"] == "m" and rec["valid_from"] == TODAY.isoformat()
    assert rec["cop"]["refitted"] is True
    assert rec["refit_written_at"] == (T0 - timedelta(days=1)).isoformat()
    # a restart reads the backfilled record (same valid_from, newer) and the refit time it keeps
    again = _job(tmp_path)
    again.model, again.cfg = None, job.cfg
    again.load(T0 + timedelta(hours=2))
    assert again.model["cop"]["refitted"] is True
    assert again.refit_at == T0 - timedelta(days=1)


def test_the_plan_reads_the_cop_model_it_is_given(monkeypatch):
    import test_climate_vacation as tv

    seen = []
    real = shadow.decide

    def spy(sp, *a, **kw):
        rec = real(sp, *a, **kw)
        seen.append(rec["plan"]["plan_kwh"])
        return rec

    monkeypatch.setattr(shadow, "decide", spy)
    tv._decide(tv.VacationRead(None, None))
    halved = replace(cop(), lift_table=tuple((lo, c / 2, n) for lo, c, n in cop().lift_table))
    monkeypatch.setattr(
        shadow, "decide", lambda sp, *a, **kw: spy(sp, *a, **{**kw, "cop_model": halved})
    )
    tv._decide(tv.VacationRead(None, None))
    # the same heat at half the COP: the plan's electricity rises
    assert seen[1] > 1.5 * seen[0] > 0


def test_a_refitted_cop_model_keeps_the_decisions_lineage(monkeypatch):
    import test_climate_vacation as tv

    seen = []
    real = shadow.decide
    halved = replace(cop(), lift_table=tuple((lo, c / 2, n) for lo, c, n in cop().lift_table))

    def spy(sp, *a, **kw):
        rec = real(sp, *a, **{**kw, "cop_model": halved})
        seen.append((sp, rec))
        return rec

    monkeypatch.setattr(shadow, "decide", spy)
    tv._decide(tv.VacationRead(None, None))
    ((sp, rec),) = seen
    # the id hashes the COP model, so the swapped prior has another one
    assert replace(sp, cop_model=halved).prior_id != sp.prior_id
    assert rec["prior_id"] == sp.prior_id
