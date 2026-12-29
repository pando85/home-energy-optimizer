# Heat-pump consumption forecast (C6, optional HP-plan interface, LF-1)

## Purpose and owner

Tells the battery forecaster how much electricity the heat pump will draw and when, so the battery does
not learn it by lag. Two pieces: **LF-1 `structured`** (built, offline: replays the legacy AppDaemon rule,
`structured_forecast.py`) and the **HP-plan interface** (C6, built in process, `service/hp_plan_load.py`,
behind `planning.heat_pump_plan.enabled`, on by default). Owner: this repository on both sides: the plan is
the optimizer's own climate plan ([ADR-0009](../adr/0009-live-climate-control.md)), not the homelab's.

## Interfaces

- **LF-1 in:** prices, as-of outdoor temperature, climate features; **out:** a load forecast through the
  forecaster seam. The service refuses it.
- **Interface (built, in process, no HA entity or endpoint):** the climate job keeps the latest decision's
  `plan.plan_elec_slot` (96 slots, kWh, space heating only: zero in off and hot-water slots, no standby) with
  its `plan_id`. The HA entity first proposed here is not needed: planner and climate MPC run in one process.
- **Battery side:** `forecast = max(0, LF-0(gross - hp_heat_measured) + f * plan_elec_slot)` on every slot
  the plan covers; the other slots (past 24 h) stay plain LF-0. `f` is the plan calibration (below). Used only when the climate actuation is
  effectively `live`, the climate actuator applied the plan's slot on its last tick (at most 5 minutes old,
  every write confirmed; no fallback, safe state, vacation hold, restart hold or failed write:
  `ClimateActuator.not_following`) and the plan is this process's own, `planned` and before `valid_until`
  (`plan_ttl_minutes`, 90). Otherwise plain LF-0 with a reason (`actuator_write_failed` during a write-path
  outage like 2026-12-04/05). The vacation profile
  still replaces the away slots afterwards. Record: `forecast_meta.heat_pump_plan`.
- **Meter basis: HeishaMon on both sides.** The plan's electricity comes from the COP model fitted on the
  HeishaMon counters, so the residual subtracts `sensor.aquarea_heat_energy_consumed`
  (`heat_energy_entity`), not the branch meter (about 1.28 times HeishaMon, and it feeds other appliances):
  the excess stays in the residual's trailing mean, nothing is counted twice. **When `dhw_control.enabled`
  (ADR-0012, live since 2026-12-29, 0.26.1):** the measured DHW electricity is also removed from the residual
  (no-double-count: the DHW planner's slots are added to the forecast). **Hot water, standby and cooling stay
  in the residual** when `dhw_control` is disabled or shadow.
- **Plan calibration (`calibrate`, on by default, 2026-12-14):** `f` = measured over planned space-heating
  electricity (HeishaMon basis) on the slots a live `planned` decision ran (each decision's first hour, the
  climate job's `executed_elec`, rebuilt from `climate_decisions` at start) in the last
  `calibration_window_days` (3) days of the history with a known counter (vacation days out), clamped to
  `[0.7, 1.3]`, 1.0 with fewer than `calibration_min_slots` (96) such slots. Fixed per local day, like LF-0.
  Record: `forecast_meta.heat_pump_plan.calibration` (`factor`, `ratio`, `slots`, `reason`) and
  `applied_hp_kwh`. Rollback: `calibrate: false`.
- **Consumer:** [battery-load-forecast](battery-load-forecast.md).

## Calibrated on

Interface: no fit, one offline sanity check (below). LF-1 was evaluated on the legacy history only (periods of the
[load-forecaster plan](../planning/load-forecaster-improvement-plan.md)): it **failed gate G4 twice**; the heating season lost, mostly in the hot-water
part; only a cooling-season gain of about 10% of the P0 gap was seen. Rule versions
`climate_control@5af36d49` and `dhw_control@5af36d49`.

## Assumptions

- A perfect whole-house forecast is worth about a fifth of the battery's net saving
  ([load-forecaster plan](../planning/load-forecaster-improvement-plan.md)); the heat-pump share of that
  is smaller, and a clock-scheduled heat pump should be more slot-regular than the price-chosen one.
- Under a grid-target charge adapter forecast error becomes charge-energy error, not a safety problem,
  provided the target is capped below the import limit.

## Invalidated when

- **LF-1:** the legacy cheapest-hours rule is retired or its version changes. Its replay then describes
  a rule that no longer runs; keep the code for legacy-history evaluation only.
- **Calibration:** the climate model is refitted (the ratio lags a refit by the 3-day window); the climate
  actuator stops following the plan for days (the window then compares the plan with what the unit did on
  its own).
- **Interface:** the plan's electricity changes basis or scope (the COP model is refitted on another meter,
  or the plan starts to include hot water or standby); the HeishaMon heat counter changes (bridge firmware);
  the climate actuation stops being live for long; boost adds load the plan does not know.

## Recalibrate by

Decide on evidence, not by building: after 6 to 8 weeks of new-regime data run
`uv run battery-optimizer decompose-load --features <climate feature set dir> --dataset <dir>`
([CLI](../cli.md#decompose-load)) and read the heat-pump row of the price-weighted headroom. Predeclare
what share of the P0 gap counts as material before looking. The interface was built before this measurement
(winter under-forecast of about 20 %, offline check below, owner's model-release policy in AGENTS.md); acceptance
stays a paired forecast-eval against LF-0 on a window after the switch goes on.

## KPIs

Observability only. The forecast is **not built** (the HP-plan entity is specified, not published), so there is
no forecast error to read. What is measurable today is the load it must predict and the bar a real forecast has
to beat: a naive "same 15 minute slot yesterday" baseline. Basis: HeishaMon power (`sensor.aquarea_power_consumed`),
which is not the branch meter (they differ by about 1.28). Dashboard: `Climate: planned components`
(uid `climate-planned`, row on the heat-pump consumption forecast).

| KPI | Where |
|---|---|
| Load to predict, by kind (heat, hot water, cooling) | `hass_sensor_power_w{entity=~"sensor.aquarea_(heat\|dhw\|cool)_power_consumed"}`; per day `sum(increase(hass_sensor_energy_kwh{entity="sensor.aquarea_heat_energy_consumed"}[1d]))` (and `dhw`, `cool`) |
| Baseline MAE and bias per 15 min slot, kWh (the bar to beat) | with `A = avg_over_time(max(hass_sensor_power_w{entity="sensor.aquarea_power_consumed"})[15m:1m]) / 4000`: `avg_over_time(abs(A - A offset 1d)[1d:15m])` and `avg_over_time((A - A offset 1d)[1d:15m])` (write `offset 1d` on the subquery) |
| Heat-pump share of the house load | `avg_over_time(max(hass_sensor_power_w{entity="sensor.aquarea_power_consumed"})[1d:5m]) / avg_over_time(max(battery_optimizer_actuator_house_load_watts)[1d:5m])` (different meter bases; needs the actuator in `dry_run` or `live`) |
| Consumer: whole-house load forecast error | `sum(increase(battery_optimizer_load_forecast_abs_error_kwh_total{plan="final"}[1d])) / sum(increase(battery_optimizer_load_forecast_scored_slots_total{plan="final"}[1d]))` (and `plan="day_ahead"`) ([battery-load-forecast](battery-load-forecast.md)) |
| LF-1 against LF-0 on legacy history (offline) | `uv run battery-optimizer forecast-eval ...` ([CLI](../cli.md#forecast-eval)); headroom of the heat-pump part `uv run battery-optimizer decompose-load --features <dir> --dataset <dir>` |

Live: `battery_optimizer_load_forecast_heat_pump_plan_slots` (slots of the latest plan that read the climate
plan; 0 on fallback) and `forecast_meta.heat_pump_plan` (`source`, `reason`, covered slots, planned and replaced
kWh); with the switch on, the consumer's load-forecast KPIs score the combined forecast. The plan's electricity
against the measured heat counter: `battery_optimizer_load_forecast_heat_pump_plan_calibration_ratio` (measured /
planned over the window, unclamped), `..._calibration_factor` (applied) and `..._calibration_slots`. Not yet
measured: that error per slot.

**Offline check** (2026-12-10, scratch script, data private): LF-0 recomputed per local day as the service does
(vacation days out), against the same with the plan of record at each slot's final plan, scored on the measured
gross load. Bias = forecast - actual, per 15-minute slot.

| Window | Forecast | Forecast/actual | Bias kWh | MAE kWh |
|---|---|---|---|---|
| 12-03 to 12-09 (619 slots, firmware outage out) | LF-0 | 0.80 | -0.055 | 0.126 |
| | residual + plan | 1.04 | +0.011 | 0.103 |
| | same, plan scaled 1.28 | 1.11 | +0.029 | 0.108 |
| | residual + plan, 6 h lead | 0.92 | -0.022 | 0.118 |
| 11-19 to 11-24 (575 slots) | LF-0 | 0.79 | -0.050 | 0.107 |
| | residual + plan | 0.90 | -0.024 | 0.086 |
| | same, plan scaled 1.28 | 0.93 | -0.016 | 0.085 |

Per day the plan is not always right (12-06: +2.8 kWh over), and the day-ahead plan stays mostly LF-0 (the
climate plan covers 24 h). No scale factor: 1.28 was worse in December.

**Plan over-forecast after the 12-10 refit** (2026-12-14, scratch scripts, data private). From model
`d0d89442` on (the held-out check accepted the refit, `ua` and `q0` up), the executed plans' space-heating
electricity ran 1.21 to 1.27 times the HeishaMon counter per day (12-11 to 12-13; 0.84 to 1.20, about 1.03 over
the week before, model `f3fe6874`). Split: the plan's heat about 1.13 times the measured heat, and the plan's
mean COP about 0.9 of the measured one. The unit holds the written water target (outlet within about 1 K), and
the slots planned off draw little: it is the model's heat per slot and its COP, not the actuation. A fixed
scale would not survive the next refit, so the plan is calibrated online. Replay with the code (final-plan
lead as above, the 3-day factor, vacation days out), forecast / actual:

| Window | residual + plan | calibrated | MAE kWh per slot |
|---|---|---|---|
| 12-03 to 12-13 | 1.047 | 1.030 | 0.1035 to 0.1029 |
| 12-11 to 12-13 (model `d0d89442`), per day | +13.9 %, +6.3 %, +4.7 % | +11.8 %, +1.7 %, -1.6 % | |

Factors 0.84 to 1.05; the first day after a refit still runs high (12-11: the window is mostly the old model).
A window of the current model only was not clearly better on these days and is not built.

## Status

**provisional** (deployed 2026-12-10 with release 0.24.0, homelab #4968): the in-process interface is built behind
`planning.heat_pump_plan.enabled` (on by default); only an offline sanity check, no paired
forecast-eval against LF-0 yet ([regime log](regime-log.md)). 2026-12-14 (deployed 2026-12-14 with release 0.24.1, homelab #5011): the plan's
electricity is calibrated online (`calibrate`, on by default), offline replay only. Before: **planned** (2026-10-30). **LF-1 stale since 2026-11-18**: the legacy space-heating
rule was retired that day ([regime log](regime-log.md)), so its replay describes a rule that no longer runs; the plan
the HP-plan interface carries is the optimizer's own climate plan ([ADR-0009](../adr/0009-live-climate-control.md)); LF-1 is parked as a forward-looking forecaster either way.
