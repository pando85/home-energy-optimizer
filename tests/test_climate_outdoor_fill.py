"""The forecast fill of the unknown outdoor slots of the live history (`outdoor_fill`)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import numpy as np
import pytest
from climate_shadow_fakes import forecast_record, utc
from test_climate_vacation import T0, _job, _records, _refit_data

from battery_optimizer.climate import shadow, vacation
from battery_optimizer.service.climate_shadow import ClimateShadowJob
from battery_optimizer.service.config import OutdoorFill, _parse_outdoor_fill
from battery_optimizer.service.sink import ShadowSink

STEP_US = 900_000_000


def _starts(at, n):
    return int(at.timestamp() * 1e6) + STEP_US * np.arange(n)


def test_each_slot_reads_the_newest_record_issued_before_it_within_the_age():
    t = utc(2026, 12, 10)
    records = [
        forecast_record(t, hours=10, level=5.0),
        forecast_record(t + timedelta(hours=3), hours=10, level=10.0),
        {"requested_at": "2026-12-10T05:00:00", "forecast": []},  # no zone: ignored
        {"forecast": []},
    ]
    out = shadow.nowcast_outdoor(records, _starts(t, 20), max_age_hours=1.0)
    # 00:00 to 01:00 from the first record (at the slot midpoints), 01:15 to 02:45 too old
    assert out[0] == pytest.approx(5.0 + 0.1 * 0.125)
    assert out[4] == pytest.approx(5.0 + 0.1 * 1.125)
    assert np.isnan(out[5:12]).all()
    # 03:00 on from the second record, never from the first
    assert out[12] == pytest.approx(10.0 + 0.1 * 0.125)
    assert np.isnan(out[17:]).all()  # 04:15 on: the second record is older than an hour
    assert np.isnan(shadow.nowcast_outdoor([], _starts(t, 3), max_age_hours=3)).all()


def _data_with_gaps():
    d = _refit_data(days=10)
    truth = np.asarray(d.t_out_model, dtype=float)
    truth = np.where(np.isfinite(truth), truth, 6.0)
    sensor = truth.copy()
    unknown = (np.arange(d.n) % 96) < 40  # a long compressor run every night
    sensor[unknown] = np.nan
    d = replace(
        d,
        t_out_debiased=sensor,
        t_out_valid=~unknown,
        t_out_interpolated=np.zeros(d.n, dtype=bool),
        t_out_filled=None,
    )
    return d, truth, unknown


def test_unknown_slots_before_the_decision_read_the_forecast_on_the_sensor_basis():
    d, truth, unknown = _data_with_gaps()
    nowcast = truth - 2.0  # the sensor reads 2 K above the forecast
    upto = d.n - 96
    out, info = shadow.fill_outdoor(d, nowcast, upto=upto, offset_days=7)
    assert info["offset_k"] == pytest.approx(2.0)
    assert info["slots"] == int(unknown[:upto].sum()) and info["offset_slots"] >= 24
    filled = out.t_out_model
    np.testing.assert_allclose(filled[:upto], truth[:upto])
    assert np.isnan(filled[upto:][unknown[upto:]]).all()  # nothing at or after the decision
    np.testing.assert_array_equal(filled[~unknown], d.t_out_model[~unknown])  # readings stay
    np.testing.assert_allclose(shadow.outdoor_series(out)[:upto], truth[:upto])


def test_without_enough_sensor_slots_nothing_is_filled():
    d, truth, _unknown = _data_with_gaps()
    out, info = shadow.fill_outdoor(d, truth, upto=d.n - 96, offset_days=1, min_offset_slots=10_000)
    assert out is d and info["slots"] == 0 and "offset_k" not in info
    nowhere = np.full(d.n, np.nan)
    out, info = shadow.fill_outdoor(d, nowhere, upto=d.n - 96, offset_days=7)
    assert out is d and info == {"offset_slots": 0, "slots": 0}


def test_the_config_defaults_and_bad_values():
    assert _parse_outdoor_fill({}) == OutdoorFill() and OutdoorFill().enabled is True
    assert OutdoorFill().horizon_offset is True
    assert _parse_outdoor_fill({"horizon_offset": False}).horizon_offset is False
    ok = _parse_outdoor_fill({"enabled": True, "offset_days": 14, "min_offset_slots": 48})
    assert (ok.enabled, ok.offset_days, ok.min_offset_slots) == (True, 14, 48)
    for raw in (
        {"offset_days": 0},
        {"offset_days": 29},
        {"min_offset_slots": 0},
        {"enabled": "yes"},
        {"horizon_offset": 1},
        {"unknown": 1},
    ):
        with pytest.raises(ValueError, match="outdoor_fill"):
            _parse_outdoor_fill(raw)


@pytest.mark.parametrize("enabled", [True, False])
def test_the_decision_records_the_fill_only_when_it_is_on(tmp_path, enabled):
    job = _job(tmp_path)
    job.settings = replace(job.settings, outdoor_fill=OutdoorFill(enabled=enabled))
    sink = ShadowSink(tmp_path)
    for k in range(48, 0, -1):
        at = T0 - timedelta(hours=k)
        sink.append_weather_forecast(at, forecast_record(at, hours=30))
    latest = forecast_record(T0 - timedelta(minutes=50), hours=80)
    job.run_once(
        T0 + timedelta(minutes=10),
        shadow.LiveInputs(regime="comfort", forecast=latest),
    )
    (rec,) = _records(tmp_path, "climate_decisions")
    if enabled:
        assert rec["outdoor_fill"]["records"] == 48 and rec["outdoor_fill"]["offset_slots"] > 0
    else:
        assert "outdoor_fill" not in rec


def _decided(tmp_path, *, fill=None, forecast=True, read=None):
    """The record of one decision with two days of archived forecasts before it, and its forecast
    on the horizon's slots."""
    job = _job(tmp_path)
    job.settings = replace(job.settings, outdoor_fill=fill or OutdoorFill())
    sink = ShadowSink(tmp_path)
    for k in range(48, 0, -1):
        at = T0 - timedelta(hours=k)
        sink.append_weather_forecast(at, forecast_record(at, hours=30))
    latest = forecast_record(T0 - timedelta(minutes=50), hours=80)
    inputs = shadow.LiveInputs(regime="comfort", forecast=latest if forecast else None)
    job.run_once(T0 + timedelta(minutes=10), replace(inputs, vacation=read))
    (rec,) = _records(tmp_path, "climate_decisions")
    n = len(rec["inputs"]["t_out"])
    return rec, shadow.forecast_series(latest, _starts(T0, n))


def test_the_plan_reads_the_forecast_on_the_sensor_basis(tmp_path):
    rec, raw = _decided(tmp_path)
    offset = rec["outdoor_fill"]["offset_k"]
    assert rec["status"] == "planned" and abs(offset) > 0.1
    assert rec["inputs"]["horizon_offset_k"] == offset
    np.testing.assert_allclose(rec["inputs"]["t_out"], raw + offset, atol=0.006)


@pytest.mark.parametrize(
    "fill", [OutdoorFill(horizon_offset=False), OutdoorFill(enabled=False)], ids=["switch", "fill"]
)
def test_the_plan_reads_the_raw_forecast_when_the_offset_is_off(tmp_path, fill):
    rec, raw = _decided(tmp_path, fill=fill)
    assert rec["status"] == "planned" and rec["inputs"]["horizon_offset_k"] is None
    np.testing.assert_allclose(rec["inputs"]["t_out"], raw, atol=0.006)


def test_without_enough_sensor_slots_the_plan_reads_the_raw_forecast(tmp_path):
    rec, raw = _decided(tmp_path, fill=OutdoorFill(min_offset_slots=10_000))
    assert rec["inputs"]["horizon_offset_k"] is None
    np.testing.assert_allclose(rec["inputs"]["t_out"], raw, atol=0.006)


def test_the_held_reading_is_already_on_the_sensor_basis(tmp_path, monkeypatch):
    info = {"offset_k": 3.0, "slots": 0, "offset_slots": 99}
    monkeypatch.setattr(ClimateShadowJob, "_fill_outdoor", lambda self, d, *a: (d, info))
    rec, _raw = _decided(tmp_path, forecast=False)
    assert rec["inputs"]["weather"] == "persistence"
    assert rec["inputs"]["horizon_offset_k"] is None and len(set(rec["inputs"]["t_out"])) == 1


@pytest.mark.parametrize(
    ("start_h", "end_h", "applied"), [(-24, 48, False), (6, 72, True), (-72, 0, True)]
)
def test_an_active_vacation_keeps_the_raw_forecast(start_h, end_h, applied):
    start, end = T0 + timedelta(hours=start_h), T0 + timedelta(hours=end_h)
    window = vacation.VacationWindow(start, end, end - timedelta(hours=2))
    inputs = shadow.LiveInputs(
        regime="comfort", horizon_offset_k=3.0, vacation=vacation.VacationRead(window, None)
    )
    assert shadow._horizon_offset(inputs, T0) == (3.0 if applied else None)
