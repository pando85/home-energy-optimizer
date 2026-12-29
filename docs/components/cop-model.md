# COP model (heat-pump electricity from delivered heat)

## Purpose and owner

Predicts the heat pump's electricity for a given delivered heat, flow temperature and outdoor
temperature: `E_el = Q (a + b lift + c max(0, 5 - T_out)) + d starts + e hours_on`, with the COP table
binned by **lift** (`T_flow - T_out`, 2 K bins) as the declared model (`cop.model: lift_table`).
Owner: this repository (`climate/cop.py`, `hack/climate_cop.py`).

## Interfaces

- **In:** hourly heat-mode rows from the climate feature set without hot water: measured heat (HeishaMon),
  measured flow temperature, `t_out_model` ([outdoor-temperature](outdoor-temperature.md)), compressor
  starts and running slots. **DHW COP prior (ADR-0012, provisional; live since 2026-12-29, 0.26.1):** the
  lift table (12-28 K) does not cover the DHW range (35-50 K lift); the DHW planner uses a constant
  `cop_prior` (default 2.4) for energy estimation, to be calibrated from live data.
- **Out:** `CopModel` (versioned, hashable; `predict_electricity`), `cop.json` / `cop.md` in the data directory.
- **Consumers:** the legacy-replay electricity and cost criteria of [thermal-model](thermal-model.md);
  the heat-pump regime transfer of the [whole-system replay](system-replay-benchmark.md) uses measured
  COP bands, not this model; the [climate-mpc](climate-mpc.md) plans its electricity with the lift table (the
  prior `2311c010392f`'s, S3-trained, since the live shadow started; from 2026-12-15 the weekly live refit below).

## Live refit of the lift table (2026-12-15)

The live plan prices each heating slot at the electricity of the lift table (`water - T_out`). The table
in force until 2026-12-15 was the prior's, fitted on S3 (water 26 degC, legacy 10 to 15 h control). On the
live regime (2026-11-18 to 12-14, vacation and the 12-04 firmware outage left out, 243 eligible hours,
outdoor filled from the forecast archive) it predicted the plan's electricity 5.7 % high in all, with the
wrong slope: about 5.7 at 12 to 16 K lift against 4.8 to 5.0 measured, and 3.6 to 3.8 at 22 to 26 K
against 4.1 to 4.2 measured. A table fitted on the first half of that window predicted the second half
within 2.2 % (ratio 0.978, daily MAPE 2.2 %; the prior: 1.067, 7.2 %).

So the weekly ua/q0 refit now refits the lift table too (`shadow.refit_cop`, `cop.refit_lift_table`,
`climate_shadow.cop_refit`, on by default; rollback `enabled: false`):

- the eligible hours of `cop.hourly_rows` (heat mode, no hot water or cooling, every input known, heat at
  least `cop.min_q_kwh`, COP in `cop.cop_range`) over the same 28-day window as the ua/q0 refit (vacation
  days left out), measured flow temperature (live since this change: `flow_temp` and
  `compressor_starts` are read with the other live signals);
- 2 K lift bins of at least 10 hours as before, the COP made non-increasing in the lift by pooling
  adjacent violators (`monotone`), so a plan never gains by raising the water;
- at least 100 hours (`min_hours`) in at least 3 bins (`min_bins`), else the prior's table stays and the
  record says why (`reason`); lifts outside the refitted table read the nearest bin, as before;
- stored in the `climate_models` record (`cop`: the model, the bins, the hours, `base_ratio` and `ratio`,
  the electricity predicted by the prior's and the refitted table over the window divided by the
  measured); a model in force without one (written before) is backfilled at the next run, its
  `valid_from` unchanged;
- the plan reads it (`climate_decisions.cop_model`: `source` `live` or `prior`, `model_id`); the scoring of
  the thermal model and the gate do not use the COP and are unchanged ([declared deviation 8](../planning/climate-preregistration-2026-27.md#6-declared-deviations-after-go-live)).

On the window to 2026-12-15 (16 valid days, 209 hours in 8 bins) it gives 4.79 at 14 K, 4.66 at 18 to
22 K, 4.14 at 22 to 26 K and 3.84 to 3.81 at 26 to 30 K; the window ratio goes from 1.053 to 0.999.
Live: `/status` `climate_shadow.cop`, gauges `climate_shadow_cop_live` and `climate_shadow_cop_lift_table{lift_k}`.

## Calibrated on

- Trained on **S2** (2024-10-01 to 2025-04-30, fit months), validated on **S3** gate months (November to
  March). Config `config/climate.yaml` v2 (hash `22888468...`), feature set `da6d678016ed`, dataset
  `cdd448abb006`, thermal-model run `c1794f600291` (the run that carries the COP validation).
- Plant regime: flow target 28 then 26 degC (S2), 26 degC (S3), legacy 10 to 15 h control. **S1 (35 degC)
  is not in training**: it is a different regime. The lift table therefore covers lifts reached at about
  26 to 28 degC water only.

## Assumptions

- HeishaMon heat and electricity counters are the reference; the branch meter reads about 1.28 times
  higher and carries appliances ([climate plan](../planning/climate-optimizer-implementation.md)).
- Hot water and cooling slots are excluded (the DHW COP is reported for information only); defrost is
  not observable (the defrost temperature sensor is constant 0).
- `starts` and `hours_on` are quarter-hour upper bounds of true runtime; the flow target is a per-season
  constant, so the model must read the **measured** flow temperature.
- A bin with fewer than 10 training hours reads the nearest bin.

## Invalidated when

- The water target or heating curve changes outside about 26 to 28 degC (C7-F arms, a curve activation):
  lifts outside the table fall on nearest-bin extrapolation.
- The comfort schedule changes compressor behaviour (more starts, longer low-frequency runs): the `d`
  and `e` terms and the low-lift bins were fitted on 10 to 15 h legacy days.
- HeishaMon firmware, sensors or counters change; the outdoor series changes (`t_out_source`).
- Hot water begins to be boosted to 55 to 60 degC and is mixed into heat-mode rows.

## Recalibrate by

`uv run python hack/climate_cop.py --feature-set <id> --dataset <dir>` (or `battery-optimizer
climate-fit` for the validated record, [CLI](../cli.md#climate-fit)), training on the new regime's
season and testing on a later block. Acceptance, unchanged from the config: daily MAPE at most 8% and
season error at most 3% on the held-out block. Also report (flags, not gates) the share of lifts outside
the table (warn above 10%) and whether `d` and `e` sit in their plausible physical range.

## KPIs

Observability only. The model is not run live, so the live part is the **measured side**: the reference it is
validated against and the drivers of its terms. Metrics are Home Assistant's (`hass_*`, HeishaMon entities).
Dashboard: `Climate: COP model` (uid `climate-cop`).

| KPI | Where |
|---|---|
| Measured COP, the reference (heat, hot water) | `sum(increase(hass_sensor_energy_kwh{entity="sensor.aquarea_heat_energy_produced"}[1d])) / sum(increase(hass_sensor_energy_kwh{entity="sensor.aquarea_heat_energy_consumed"}[1d]))`, and `dhw` for hot water (the counters of the model's basis); the unit's own `hass_sensor_unit_x{entity="sensor.aquarea_heat_cop"}` while running |
| Model error: daily MAPE (at most 8%) and season error (at most 3%) on a held-out block | offline `uv run python hack/climate_cop.py --feature-set <id> --dataset <dir>`: `cop.json` / `cop.md`, `validation.<model>.daily_mape` and `season_error`; also `battery-optimizer climate-fit` |
| Lift, the table's bin variable (K) | `max(hass_sensor_unit_celsius{entity="sensor.aquarea_outlet_temperature"}) - max(hass_sensor_unit_celsius{entity="sensor.aquarea_outside_ambient_temperature"})` while `hass_sensor_power_w{entity="sensor.aquarea_heat_power_consumed"} > 0` |
| Starts and hours on (the `d` and `e` terms) | `sum(increase(hass_sensor_state{entity="sensor.aquarea_compressor_start_stop_counter"}[1d]))`; `sum(increase(hass_sensor_unit_hours{entity="sensor.aquarea_compressor_operating_hours"}[1d]))`; offline the fitted `d` and `e` against their plausible physical range in `cop.json` |
| Heat and electricity per day | `sum(increase(...heat_energy_produced[1d]))` and `...consumed` (the model's inputs and output) |

| Lift table the plan uses, and whether it is the live refit | `battery_optimizer_climate_shadow_cop_lift_table{lift_k}`, `battery_optimizer_climate_shadow_cop_live`; the weekly refit's window ratios in `/status` `climate_shadow.cop.refit` (`base_ratio`, `ratio`) |
| Share of planned heating slots outside the table | `plan_lift_outside_table` in `climate_decisions` |

Not yet measured: the model error of the plan's electricity as a metric (the battery load forecast's
calibration factor, `battery_optimizer_load_forecast_heat_pump_plan_calibration_factor`, is the nearest live
reading: it should move toward 1.0 with the live table).

## Status

**live refit** (2026-12-15, deployed with 0.25.0): the lift table the plan uses is refitted weekly on the live
regime (above); the first refit, at the deploy, used 234 hours in 9 lift bins (12 to 28 K, COP 5.2 down to 3.8;
window ratio 1.004 against 1.057 for the prior's table); the offline regression and the S2/S3 validation below stay a diagnostic baseline. Earlier status:
**provisional, stale for the new regime** (2026-11-18: the optimizer writes water targets of 20 to 35 degC, outside the 26 to 28 degC it was trained on, and changes compressor behaviour; [regime log](regime-log.md)); (2026-10-30): daily MAPE about 7.7% passes, season error about 5.0% fails the 3% limit.
Not accepted, not used live. It stays a diagnostic baseline until the water-temperature trial supplies
a wider lift range.
