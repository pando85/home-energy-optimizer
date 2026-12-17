# Comfort MPC (price-blind, track B; offline replay and live shadow)

## Purpose and owner

Plans space heating for the comfort schedule with the fewest predicted heat-pump kWh, **ignoring
price**, as the second reference for the rule-based AppDaemon controller
([design](../planning/comfort-controller-design.md#13-track-b-shadow-thermal-model-mpc) section 13,
[ADR-0006](../adr/0006-decouple-heat-pump-comfort-from-battery-price-optimisation.md) amendment). It only
plans; since [ADR-0009](../adr/0009-live-climate-control.md) its plan is also what the optimizer's own climate
actuator writes to the heat pump (code exists, `climate_actuation.mode: shadow`: nothing is written until the owner
switches it live). Owner: this repository (`climate/mpc*.py`, `b2d.py`,
`shadow*.py`, `service/climate_shadow.py`, `hack/climate_*`, [`config/climate-mpc.yaml`](../../config/climate-mpc.yaml)).

## Interfaces

- **MILP** (`climate/mpc.py`, HiGHS): one binary per slot and water level (curve plus 0 to +6 K,
  integer, 20 to 35 degC); minimises the COP electricity of the level plus a start penalty. Comfort
  minimums are soft (20 kWh-eq per Kh, a vacation's return comfort 10 times that) at the slot end; no heat where every modelled valve is shut.
  Minimum on 30 min; minimum off 20 min is 2 slots, so **effectively 30 min**. Starts and limits count
  space heating only (DHW transparent); stored heat is valued at the end. Heat per level comes from the
  heat table along a reference (free-running house, then three re-linearisations; best iterate kept).
  A level whose heat along the reference is below the compressor's minimum output (`machine.min_output_kw`, 2.5 kW
  since 2026-12-17; 0 or absent: every level) is not a choice: the floor cannot take what the unit makes at its
  minimum, so it would stop on its own thermostat and cycle; a slot that would lose every level keeps the one with
  the most heat ([heat-pump-controller](heat-pump-controller.md#compressor-cycling-2026-12-17)).
- **Comfort schedule** (`comfort:` of the MPC config; `mpc_replay.comfort_levels` / `comfort_minimum`): per room,
  the floor everywhere and `max(day minimum, floor)` in the shared day window. The config holds the single
  schedule (`floor_c`, `day_min_c` for `day_room`) and optional per-room maps `floor_c_by_room` and
  `day_min_c_by_room` that override it; without the maps the arrays are exactly the single schedule's (tested).
  Every room with a day minimum above its floor gets the optimum start and the raised setpoint, not only the
  day room. The live shadow additionally reads the controller's per-room helpers from Prometheus
  (`input_number.comfort_floor_<room>` and `comfort_day_minimum_<room>`, metric family `hass_input_number_state(_<unit>)?`, because HA's exporter appends the
  helper's unit to the name: a degC helper is `hass_input_number_state_celsius`, an hours helper
  `hass_input_number_state_h`, a unit-less one `hass_input_number_state`; read as
  `{__name__=~"hass_input_number_state(_[a-zA-Z0-9_]+)?", entity="..."}`):
  the value in effect at the decision, held over its horizon, replaces the config's per room and helper; absent
  (not yet deployed), stale (older than 2 h), or outside 18 to 23 degC (floor) / 18 to 26 degC (day minimum)
  means the config's value. Each decision records the levels used and which came from helpers
  (`inputs.comfort`), so a mid-evaluation change is logged. Read-only; no new write path.
  The shared **day window** has three more house-wide helpers, `input_number` hours:
  `input_number.comfort_day_start_weekday_hour`, `input_number.comfort_day_start_weekend_hour` and
  `input_number.comfort_day_end_hour` (create them with min 0, max 24, step 0.25). They are `input_number`s, not
  time-only `input_datetime`s, because HA's Prometheus exporter publishes no state for an `input_datetime`
  (only its last-update time, checked 2026-11-18 on the heartbeat helpers), so a time could not be read.
  Same rules as the per-room helpers (value at the decision held over the horizon, scrape older than 2 h, absent
  or outside 0 to 24 h means the config's `day_start_weekday_hour` / `day_start_weekend_hour` / `day_end_hour`),
  plus the window checks of `mpc_replay.comfort_window`: a value is rounded to the 15-minute slot, and each
  start must be before the end. A start that is not goes back to its config value; if a config start is
  still not before a helper end, that end goes back to the config too (the helper starts are then checked against
  the config end). The effective window drives both the comfort minimum and the optimum start (the lead table
  counts back from the effective start). The decision records the hours used as `inputs.comfort.window_h` and the
  fields that came from helpers under `from_helpers.window`. Helper values are inputs, never part of the
  configuration: the MPC config hash does not change. Read-only; the actuator allowlist is not touched.
- **Valve input** (`comfort.valve_setpoints`, committed `measured` since the first vacation follow-up of 2026-12-03):
  the valve cap of the plan reads each comfort room's last measured thermostat setpoint before the decision (within
  24 h), held over the horizon, because nobody writes the setpoints (they are manual, ADR-0009 decision 4); a room
  without a reading keeps the schedule's setpoint and is listed in `inputs.valve_setpoints.fallback_rooms`. `schedule`
  (the default when the key is absent) is the design's minimum + margin with the optimum start. The comfort minimums
  are the schedule either way. The heat law was fitted with, and the gate's heat criterion is scored with, the
  measured setpoints, so `measured` makes the plan consistent with both.
- **Model interface** (`climate/mpc_model.py`, `MpcModel`): `dynamics()`, `drive()`, `room_outputs()`, `heat_table()`, `valves()`, `simulate()`, `capacities`. Implementations: `b2d` (default) and `c2`.
- **In:** climate feature set, [outdoor-temperature](outdoor-temperature.md), [cop-model](cop-model.md),
  comfort rooms and offsets as in [thermal-model](thermal-model.md); setpoints from design sections 3
  and 6 (`optimum_start`). **Out:** `<data_dir>/analysis/v1/climate-mpc/<run-id>/`. **Consumers:** B2, B3.
- **Live shadow (B2,** [ops](../service.md#climate-shadow-track-b2)**):** the same model and MILP hourly on
  live data (prior from `hack/climate_shadow_prior.py`, forecast weather, today's DHW plan); out:
  `service/v1/climate_*`, `climate_shadow_*` metrics, `climate-shadow-report` (preregistration section A).

- **Plan export (advisory, off by default,** [contract](../climate-plan-contract.md)**,**
  [ADR-0008](../adr/0008-climate-plan-handoff-to-the-comfort-controller.md) **proposed):** each live decision is shaped
  into a ClimatePlan v1 (`climate/plan_export.py`) and served read-only by `GET /climate/plan` when the owner's
  mode (`input_select.climate_optimizer_mode`, else `climate_shadow.optimizer_mode`, default `"off"`) is `shadow`
  or `live`. It exports exactly the two levers the MPC plans: space heating on/off per 15-minute slot and the
  absolute water target (curve plus offset, clamped to 20 to 35 degC), plus predicted room temperatures for
  monitoring. It changes neither the MPC nor its model, config or scoring (no recalibration trigger), and turning it
  on lets nothing act on the heat pump: the effective mode is `live` only with `climate_actuation.mode: live`
  ([ADR-0009](../adr/0009-live-climate-control.md)), whose actuator is the only writer.
- **Actuator (ADR-0009,** [ops](../service.md#live-climate-control-adr-0009)**; code exists, mode `shadow`, nothing
  is written):** `service/climate_actuator.py` turns the 15-minute slot of the plan this process solved into
  `Heat+DHW` / `DHW` and the integer water target (direct mode), behind the owner's select, the legacy toggle, the
  machine limits (min on 30 min, min off 20 min, water steps of 1 K and 15 min), the comfort floors (default 21
  degC, helper `comfort_floor_<room>` when available and in 18 to 23 degC, no age test: it is static owner configuration) and the safe-state fallback. It changes neither the MPC nor its
  model, config or scoring (no recalibration trigger). The first run after a restart decides its boundary again
  (record flagged `redecision`) so there is a plan of this process. Since 2026-11-20 the actuator keeps a steady
  thermostat reading (6 h backstop), holds a restarting HA for 10 min before the safe state and ignores a 1 K
  flip-flop of the planned water target (ADR-0009 amendment); the plan itself is unchanged.

## Calibrated on

- `b2d`: B0's 2-state model with weekday/weekend diurnal gain; prior, heat law and COP table from the
  *other* season (S2 scored with a later-season prior), weekly `ua`/`q0` refits. `c2`: S2 in-sample.
- Replays `b1r2-20261031-*` (code `84b05f0`, MPC config `f1c25db4`, dataset `cdd448abb006`, feature set
  `da6d678016ed`), legacy regime, S2 and S3 November to March; [results](../planning/comfort-controller-design.md#b1-result-offline-replay). The first replay `b1-20261031-*` is **withdrawn** (artefact of the setpoint assumption plus the placeholder `phi`).

## Assumptions

- **Planned kWh and comfort are model predictions of plans never executed**; each day starts from the
  legacy-run house; no model is accepted. Valves follow the measured thermostat setpoints held from the decision
  (`valve_setpoints: measured`; before 2026-12-03 the design's schedule, which nobody writes); a room is
  the comfort-room mean plus its hourly offset (office A not modelled); `phi` 0.3 is a placeholder.
- `perfect` weather is declared foresight and the observer reads it too (fused station series in long
  gaps); `persistence` holds the last valid reading; the DHW mask is known. Beyond about 12 h
  predictions are low-confidence. Lifts outside the COP table read the nearest bin, which understates
  the cost of high water (13 to 22% of planned slots at +6 K).
- The live observer (B2) holds the last heat reading over up to 4 consecutive slots without one (a scrape or
  Home Assistant outage; `shadow.MAX_BRIDGE_SLOTS`), so a short outage no longer restarts it; a longer one
  does, and since 2026-12-03 the live decision plans again once the observer is `live_min_observer_slots` (8, 2 h)
  old instead of 96 (24 h): a **warm start**, `origin.warm_start`, never scored. The observer error decays by about
  0.8 per slot; on 722 replayed restarts the 8-slot state's 24 h prediction was within 0.1 K of the long-running
  one ([ADR-0010 amendment](../adr/0010-vacation-mode.md#amendment-2026-12-03-observer-fast-restart-telemetry-freshness-and-the-hold-on-telemetry-loss)).
  Live path only: the calibration, the offline replay, the scoring and the gates keep 96 slots.
- The live decision treats the heat pump's inputs as **unknown where its telemetry is stale**
  (`climate/hp_telemetry.py`): the newest HA `last_updated` of the water-circuit sensors and the bridge's power
  topics older than 30 min at a slot's end (the bridge froze for about 68 h from 2026-11-26 while HA kept the last
  values). Healthy, that age never exceeded 12.2 min from 2026-09-15 to 2026-12-03. Decision inputs only.
- The live observer and plan read the room temperatures through the **spike guard** (`climate/room_guard.py`,
  [service](../service.md#climate-shadow-track-b2)): a rise of more than 2 K in 30 minutes above the room's own lowest
  reading (the hall-kitchen thermostat beside the cooker; none of the other rooms in four weeks) is replaced by the
  level before it for at most 2 h. Live decision inputs only: the calibration, the offline replay, the refit and the
  gate scoring read the raw thermostat. Each decision records what was replaced (`inputs.room_guard`).
- The live record's `regime` follows the owner's `input_select.climate_optimizer_mode` while
  `climate_actuation.mode` is `live` (`live` is `comfort`), no longer the removed comfort-control helper.
- Residual: a slot forced on by a minimum on time in progress may be planned against shut valves, where the MILP credits `phi` heat that `simulate` does not deliver (run logic).

## Invalidated when

- The schedule, lead table, setpoint margin, water curve or machine limits change (edit the MPC config: a new
  hash starts a new lineage; the live helper values do not change the hash, they are recorded per decision).
- The comfort controller goes live (legacy heat law, offsets and COP no longer hold), a successor to B0's model is accepted, or the outdoor source or heat measurement changes.

The spike guard and the regime tag are changes of the live inputs and of the record's label, not of the plant or of the
model: no recalibration trigger and no component goes `stale` for them (they are in the [regime log](regime-log.md)).
The same holds for the observer fast restart and the telemetry freshness check of 2026-12-03: they change when the live
decision plans and which live inputs it believes, not the model, the MILP or the scoring (a warm start is never scored).

**Vacation mode** ([ADR-0010](../adr/0010-vacation-mode.md), v1) changes the live schedule only inside an owner-set
window: no comfort minimum while the house is empty (the 12 degC guard), the return comfort from Return minus 2 h, a
horizon up to 72 h near the return and no terminal term while the horizon ends in the absence. Since 2026-12-03 the
return comfort is the day minimum for a Return inside or at either edge of the day window (the first Return, at the
window's end, was asked for the floor only) and its slots carry a comfort penalty `return_penalty_factor` (10) times
the normal one, a per-slot weight on the soft slack (`MpcProblem.penalty_weight`; `inputs.vacation.return_minimum_c`,
gauge `climate_vacation_return_shortfall_kelvin`). The **recovery check** of the same day (`climate/recovery.py`)
simulates, at every decision in `[start, ready_at)`, the fastest warm-up with the plan's own model, observer state and
inputs (every non-DHW slot at the top water level, the run logic on), and extends the horizon to the return (up to
72 h) or makes the return comfort due at once when `ready_at - 1.5 t_fast` is too close (`inputs.vacation.recovery_check`,
gauges `climate_vacation_recovery_slack_hours` for planning and `climate_vacation_recovery_margin_hours`, `ready_at - now - t_fast`, for the alert); it simulates the model that plans (the three-node vacation model of ADR-0011 when it does).
Outside a window the MILP and its inputs are unchanged (tested),
so it is no recalibration trigger. **A vacation is a plant regime of its
own** (no occupancy gains): its decisions carry `inputs.vacation` and its scores `vacation_phase`, the weekly refit
leaves those days (and the day after the Return) out of its window instead of pausing
([ADR-0010 amendment](../adr/0010-vacation-mode.md#amendment-2026-12-03-refit-leaves-the-vacation-days-out), declared
deviation 3 of the preregistration), and the gate leaves them out too (declared deviation 2). The model
keeps `q0` and the diurnal gain of an occupied house in v1, so it predicts the empty house warm and the warm-up late:
the first vacation's predicted against measured cooling and warm-up is its first test.

**First vacation follow-up (2026-12-03, [ADR-0010](../adr/0010-vacation-mode.md#data-from-the-first-vacation)).**
The plans under-predicted the delivered heat by about 1.7x. Cause: the valve input, not the heat law. The
thermostats sat at 25/27/24 degC (bedroom/hall-kitchen/office T), so their valves stayed open, while the plan's
valve cap assumed the schedule's 21.5/25.0/21.5 and shut the bedroom and office T valves (factor 0.53 or the
run logic) as soon as those rooms passed 21.25 degC. Check (`hack/climate_vacation_followup.py heat`): the model
from each recorded decision origin, driven by the heating the unit actually executed (mode code and measured water
target), against the measured space heat and room mean. Predicted over measured heat, 12 h horizons:

| Origins | Schedule valves (old) | Measured valves (new) | Refit law, leave-day-out, measured valves |
|---|---|---|---|
| Live before the vacation (119) | 0.59 (MdAPE 38%) | 1.00 (10%) | 1.01 (10%) |
| After the telemetry gap, 12-01 to 12-03 (12) | 0.56 (44%) | 0.95 (7%) | 1.13 (10%) |
| The 12-02 warm-up, 08:00 to `ready_at` | 0.66 | 1.05 | |

The prior's heat law (S3 legacy fit, `h_e` 0.466 kW/K, cap 4.0 kW, never fitted on live data) predicts the live
heat within 0 to 5% once the valves are right; a three-parameter refit on the 411 live `Heat+DHW` slots (10 days;
`h_e` 0.475, `qm0` 4.6, `qm1` 0.037) is no better out of sample, so **the heat law is not recalibrated** and the prior
(`2311c010392f`) stays. Open: the cap is weakly identified (20 live slots above 10 K of water-minus-slab, measured
about 30% above the capped law), so a cold-house recovery at high water is still modelled slow (fail-safe:
extra kWh). Room-mean errors with the right heat are the thermal model's own (12 h bias +0.25 K before the
vacation, -0.36 K after it, -0.63 K on the 12-02 warm-up): its structure, not a planning input.

**Three-node vacation model (2026-12-03, [ADR-0011](../adr/0011-three-node-thermal-model-for-vacation-planning.md)).**
While a vacation is active (`[Leave, Return)`) the plan is made with the three-node model when
`climate_shadow.vacation.model` is `air_slab_walls` and a `walls_prior` is deployed: the same MILP, comfort, horizon
and valve input, with that model's matrices, its observer state, measured and forecast internal electricity and
occupancy as exogenous inputs, and its datasheet heat cap. Its heat table takes the warmer of the reference slab and
the slab's quasi-steady temperature while heating (the fitted slab answers within about an hour, so the free-running
reference alone over-promises heat and the re-linearisation did not converge). Replay of the first vacation's 48 h
look-ahead: warm-up start 17 h before `ready_at` instead of 33 h, every room at its return comfort, 18.5 kWh of
electricity to `ready_at` against 26.8 kWh (15.0 kWh were really used, the hall 1.6 K short); largest solve 3.2 s
(48 h) and 2.9 s (72 h). Decisions outside a vacation, the scoring and the gate are unchanged (the record's `origin`
stays the two-state model's; `planning_model` names the model that planned). Not a recalibration trigger of this
page: no MPC config change.

## Recalibrate by

`uv run python hack/climate_mpc_replay.py --feature-set <id> --dataset <dir> --workers 30` (options
`--weather persistence`, `--model c2`, `--offsets 0,1,2,3`) on new-regime data after the 28-day
settling period. Acceptance is section A of the [2026-27 preregistration](../planning/climate-preregistration-2026-27.md)
on live data (the B2 shadow; B3); this offline replay grants nothing. The plan's heat (valve input and heat law)
is checked on live data with `uv run python hack/climate_vacation_followup.py heat --records <copied
climate_decisions> --prior <id> --start <UTC> --end <UTC> --vacation <leave>,<return> --gap <start>,<end>
--prometheus-url <port-forward>`; acceptance, on the 12 h horizons of the origins outside a vacation: predicted over
measured space heat within 0.85 to 1.15 and its median absolute percentage error at most 15% (the preregistered
heat criterion's limit). TODO (future extension, not code): schedule the legionella cycle (owner wish, design section 7.2).

## KPIs

Observability only (no calibration changes). The comfort MPC runs in shadow, so these are the health of the
plan production and its inputs; nothing measures a plan that was never executed. Metrics are prefixed
`battery_optimizer_climate_shadow_` (service, [climate shadow](../service.md#climate-shadow-track-b2)).
Dashboard: `Climate: comfort MPC` (uid `climate-mpc`).

| KPI | Where |
|---|---|
| Plan production | `sum(increase(runs_total{result="planned"}[1d])) / sum(increase(runs_total[1d]))`; `no_state` for the first `live_min_observer_slots` (2 h) after an observer restart, or while the heat-pump telemetry is stale, is expected, `no_inputs`, `plan_failed` and `error` are not; telemetry age `battery_optimizer_climate_heat_pump_telemetry_age_seconds` (above 1800: the heat-pump inputs are unknown); `last_run_timestamp_seconds` (hourly) |
| Solver health | non-optimal share `sum(increase(solves_total{status!="optimal"}[1d])) / sum(increase(solves_total[1d]))` (`infeasible` and `error` should be 0); duration `histogram_quantile(0.95, sum by (le) (rate(solve_duration_seconds_bucket[6h])))` against the 20 s limit |
| Plan shape: share of heating slots at the top water offset | `last_plan_top_offset_share_ratio`, per window `top_offset_share_ratio{window}`; offline `top_offset_share` of `battery-optimizer climate-shadow-report` (a high share leans on lifts the [COP table](cop-model.md) extrapolates) |
| Planned against rule electricity (descriptive, grants nothing) | offline only: the plan-over-rule ratio of `battery-optimizer climate-shadow-report`; offline replay `uv run python hack/climate_mpc_replay.py` |
| Comfort the rule delivered in the MPC's rooms (the reference for the plan's deficit) | degree-hours below the 21 degC floor per room, `sum_over_time(clamp_min(21 - max by (entity) (hass_climate_current_temperature_celsius{entity=~"climate.thermostat_(bedroom\|hall_kitchen\|office_t)"}), 0)[1d:5m]) / 12`; offline `uv run python hack/comfort_history.py` |
| Accuracy of the model underneath | [thermal-model](thermal-model.md) KPIs (`rmse_kelvin`, `skill_ratio`, `abs_bias_kelvin`, `gate`) |

Not yet measured: the plan's own comfort deficit (degree-hours outside the band, per plan), planned against
actual heat-pump energy per day and the plan's electricity cost. The plan carries the deficit and the
predicted electricity per slot in the private `climate_decisions` records and no metric exposes them (energy
figures stay in the store); the MPC is price-blind, so no cost is computed; its realised comfort cannot be
observed because it never acts.

## Status

**stale** (2026-11-18; provisional before): offline replay; the live shadow (B2) runs since 2026-10-31. Exploratory model, no gate yet.
2026-12-03: the plan's valve input switched to the measured setpoints (MPC config change, new lineage; prior unchanged,
[regime log](regime-log.md)); stays `stale`.
Since 2026-11-18 about 14:28 local its plan is executed: the optimizer's climate actuator writes the heat mode and the
Z1 water target (`climate_actuation.mode: live`, owner approval, [regime log](regime-log.md),
[ADR-0009](../adr/0009-live-climate-control.md)), so the legacy heat law, offsets and COP it was calibrated on no longer
hold. The 28-day settling clock runs until 2026-12-16; the legacy window of the preregistration closes at the switch.
2026-12-15: the plan's COP lift table is refitted weekly on the live window (`climate_shadow.cop_refit`,
[cop-model](cop-model.md#live-refit-of-the-lift-table-2026-12-15)); the prior's S3 table predicted the
plan's electricity 5.7 % high and about twice as steep in the lift as measured, so the plan priced raising
the water (a warm-up at a higher offset) as costlier than it is.
2026-12-17: the live plan's forecast is on the sensor's basis (`climate_shadow.outdoor_fill.horizon_offset`,
[outdoor-temperature](outdoor-temperature.md#plan-forecast-on-the-sensor-basis-2026-12-17)), so it no longer heats for
a house 0.8 K colder than measured at 24 h; about 9 % less electricity in a five-day replay. Not the MPC config: same
lineage. Deployed 2026-12-17 (0.25.1), offset +3.5 K at the deploy. Stays `stale`.
2026-12-17: the refit guard accepts a tested fit back toward the prior with a 5 % gain
([ADR-0010 amendment](../adr/0010-vacation-mode.md#amendment-2026-12-17-a-way-back-toward-the-prior)). Stays `stale`.
2026-12-17: the plan leaves out the water levels below the compressor's minimum output (`machine.min_output_kw: 2.5`
in the MPC config: a new hash, so a new lineage; prior unchanged), and the actuator no longer lowers the water target
during a run ([heat-pump-controller](heat-pump-controller.md#compressor-cycling-2026-12-17)). Rollback:
`min_output_kw: 0` and `climate_actuation.hold_water_while_running: false`. Deployed 2026-12-17 (0.25.2, MPC config
hash `2a4c1d31ee89`); the first plan heats 35 slots at 32 to 33 degC instead of 76 at 26 to 32 degC. Stays `stale`.
