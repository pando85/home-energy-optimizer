# Outdoor temperature (debias, reference station, fused fill)

## Purpose and owner

The outdoor temperature the climate models read. The heat pump's own sensor reads 1.5 to 2.5 K low
while the compressor runs and warm in the sun, so the series is rebuilt from the sensor's trusted slots
(`t_out_debiased`), optionally fused with a nearby AEMET SYNOP reference through a Kalman-smoothed offset
(`t_out_fused`). Owner: this repository (`climate/data.py`, `climate/tout.py`, `climate/station.py`).

## Interfaces

- **In:** the Aquarea outdoor sensor, compressor frequency, a clear-sky proxy from the private site file,
  and the monthly reference-station files in the data directory (manifest-hashed).
- **Out:** `t_out`, `t_out_debiased`, `t_out_fused` and the filled-slot mask in `ClimateData`;
  `t_out_model` is the one the models read.
- **Live (`climate_shadow`):** `t_out_model` is the debiased series (no station live); with
  `climate_shadow.outdoor_fill` its unknown slots before the decision read the archived forecast plus the
  sensor's offset to it (`shadow.nowcast_outdoor`, `shadow.fill_outdoor`), else the last valid reading is held
  (`shadow.outdoor_series`). See [Live forecast fill](#live-forecast-fill-2026-12-10). The plan's forecast gets the
  same offset ([below](#plan-forecast-on-the-sensor-basis-2026-12-17)).
- **Consumers:** [cop-model](cop-model.md), [thermal-model](thermal-model.md). Nothing battery-side.

## Calibrated on

- Offset model fitted on **S1 and S2 only** (`signals.t_out_fused.fit_seasons`, a held-out season is
  refused); evaluated on S3 (October to April). Config `config/climate.yaml` v2, hash `22888468...`.
- Feature set `da6d678016ed`, station manifest hash `0183591c...` (parser version in the manifest).
- Plant regime: legacy heat-pump control, compressor on for the 10 to 15 permitted hours.

## Assumptions

- A slot is a trusted reading once the compressor has been off 30 minutes; a longer running period is
  interpolated only up to 6 h, else unknown (`signals.t_out_debias`).
- The sensor-minus-station offset is observed only in the dark (clear-sky proxy below 0.05) and is a
  constant plus a slowly varying AR(1) term.
- Station gaps up to 3 h can be bridged; the station represents the site.
- Result on S3: on hidden trusted blocks the fused series has a **higher** RMSE than the interpolated
  debiased series, so `t_out_source: debiased` stays and fused only fills unknown slots
  (`t_out_fill_unknown_from_fused: true`). Evidence: the station `evaluate` report in the data directory,
  [architecture](../architecture.md#fused-outdoor-temperature-stationpy-toutpy).

## Invalidated when

- The heat pump's outdoor sensor is moved, shielded or replaced (the bias and the offset change).
- The compressor duty rises. Longer, gentler runs (efficiency-first or comfort-schedule control) leave
  fewer trusted off-slots: in S2/S3 about 60% of slots were trusted and about a third interpolated, so
  the unknown share grows and the fill matters more.
- The reference station changes, relocates or stops reporting; the parser or the raw months change
  (the manifest hash changes, so `input_sha256` and every dependent `model_id` change).
- The fit seasons change, or a new season is added to the offset fit.

## Recalibrate by

1. `uv run python hack/climate_station.py fetch --stations <WMO>` for the new months (5 s between
   requests, each month kept immutable).
2. `uv run python hack/climate_station.py evaluate --feature-set <id> --dataset <dir>`
   ([architecture](../architecture.md#fused-outdoor-temperature-stationpy-toutpy)).
3. Acceptance: the predeclared switch rule. Fused replaces debiased only if its RMSE is lower on held-out
   trusted readings of a season the offset fit has not seen; otherwise keep debiased and report the
   unknown share and the filled share of the new regime.

## KPIs

Observability only. The series the models read (`t_out_model`) is built offline, so the live part is what the
rule depends on: how often the unit sensor is trustworthy and the availability of the forecast archive the MPC
horizon reads. The shares below are approximations from the compressor frequency, not the model's 15 minute
slots. Dashboard: `Climate: outdoor temperature` (uid `climate-outdoor-temperature`).

| KPI | Where |
|---|---|
| Trusted share (compressor idle for 30 min; about 60% of slots in S2/S3) | `avg_over_time(max(min_over_time(hass_sensor_unit_hz{entity="sensor.aquarea_compressor_frequency"}[30m]) == bool 0)[1d:5m])`; offline the exact shares from `uv run python hack/climate_station.py evaluate --feature-set <id> --dataset <dir>` |
| Unknown share (a run longer than 6 h, filled from the station) | `avg_over_time(max(min_over_time(hass_sensor_unit_hz{entity="sensor.aquarea_compressor_frequency"}[6h]) > bool 0)[1d:5m])` |
| Compressor duty (what shrinks the trusted share) | `avg_over_time((max(hass_sensor_unit_hz{entity="sensor.aquarea_compressor_frequency"}) > bool 0)[1d:5m])` |
| Fused against debiased RMSE on held-out trusted blocks (the switch rule) | offline `hack/climate_station.py evaluate` (leave-block-out test, coverage); per candidate station bias and RMSE: `hack/climate_station.py compare` |
| Forecast archive availability | `sum(increase(battery_optimizer_weather_forecast_fetches_total{result="ok"}[1d]))` against `result="failed"`; `time() - max(battery_optimizer_archive_last_success_timestamp_seconds{archive="weather_forecast"})` (hourly at HH:05 UTC) |
| Unit sensor | `hass_sensor_unit_celsius{entity="sensor.aquarea_outside_ambient_temperature"}` against the compressor frequency (the self-heating dip) |

Not yet measured: the outdoor temperature **forecast error** (MAE and bias per lead against the measured
series): the forecast is archived and the plan records the horizon it used, but nothing joins it with the
debiased series as a metric (the private `climate_scores` carry the `heat_plan_weather` diagnostic only); the
debias offset against the reference station; the trusted, interpolated and unknown shares of the model's own
slots as a metric.

## Live forecast fill (2026-12-10)

**Found.** Since the first vacation (2026-12-03) the compressor runs most of the night: the live history's slots
were 30 % trusted, 25 % interpolated and 45 % unknown (55 %, 38 % and 7 % before 11-25). An unknown slot held the
last valid reading, so a night's falling temperature was not seen. Against the AEMET station 08220 (SYNOP,
`hack/climate_station.py`), 2026-12-03 to 12-10 (bias and RMSE, K): the held unknown slots +2.54 and 4.78
(night +4.98 and 5.64), the valid sensor slots +1.89 and 2.90 (the sensor's own basis, which the models were
fitted on), the archived forecast -0.41 and 1.60.

**Change.** `climate_shadow.outdoor_fill` (on by default): an unknown slot before the decision
reads the newest archived forecast issued at or before its start (at most `forecast_max_age_minutes` old) plus
the median sensor-minus-forecast offset of the valid, not interpolated slots of the last `offset_days` (7). The
series keeps the sensor's basis; the observer, the weekly refit and the scoring read it; the decision records
`outdoor_fill`. The station stays offline.

**Check** (live window 2026-10-25 to 12-10, offset recomputed daily): the unknown slots since 12-03 at +1.46 and
2.21 against the station (night +1.81 and 2.53); the 24 h open-loop air RMSE of the kept parameters on 11-10 to
11-24 from 0.414 to 0.377 K, of the 12-10 refit candidate from 0.353 to 0.306 K (12-04 to 12-09: unchanged for
the kept parameters, 1.25 K; that bias is the refit's, not the outdoor's). The 12-10 candidate moves from `ua`
0.210, `q0` 1.746 to 0.185, 1.498.

## Plan forecast on the sensor basis (2026-12-17)

**Found.** The thermal model and the COP table are fitted on the sensor's basis, but the live plan read the raw
archived forecast, 3.4 K colder on average over 2026-12-10 to 12-17 (about 1.6 K at midday, 3.6 K late in the
evening). The plan expected a colder house than the one it was fitted on and heated for it.

**Change.** With `climate_shadow.outdoor_fill.horizon_offset` (on by default) the plan adds the same `offset_k` of
the [live forecast fill](#live-forecast-fill-2026-12-10) to every horizon slot (`inputs.horizon_offset_k` of the
decision; `inputs.t_out` is the sum, `forecast_minus_observed_k` still compares the raw forecast). Not added: while a
vacation is active (its model, warm-up and recovery check were set on the raw, colder forecast, and a colder
forecast starts the warm-up earlier), without `min_offset_slots` valid slots, or when the plan holds the last reading.

**Check** (recorded data from 2026-12-10, parameters in force): the 24 h open-loop air error of the plan's weather
from -0.79 K bias and 0.84 K RMSE to +0.25 and 0.44 K (measured weather: +0.29 and 0.39 K); the horizon weather's
bias from -3.43 to -0.26 K. Closed-loop replay of 2026-12-11 to 12-15 (five days, simplified house): 9.63 to
8.80 kWh/day, hall mean 25.2 to 24.9 degC, 2.7 % of the day window below 24.5 degC instead of none: the cold error had
been a hidden comfort buffer. An offset by hour of day was not needed (perfect weather gains 1 to 2 % more).

## Status

**valid** (2026-10-30) for the legacy compressor duty. Re-run `evaluate` once the comfort schedule has
produced 28 days of data and record the trusted, interpolated and unknown shares.
