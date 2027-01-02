# Heat-pump controller (optimizer's climate actuator for space heating and DHW force control)

## Purpose and owner

Decides when the Panasonic Aquarea heats rooms and makes hot water. **Since 2026-11-18 (about 14:28 local) space
heating is run by this repository's climate actuator ([ADR-0009](../adr/0009-live-climate-control.md))**: it writes the
heat mode and the Z1 water target from the comfort MPC plan ([climate-mpc](climate-mpc.md)), in
`climate_actuation.mode: live` with the owner's `input_select.climate_optimizer_mode` at `live`. **Since 2026-12-29
DHW force control is run by this repository's DHW actuator ([ADR-0012](../adr/0012-dhw-control.md))**: it writes
`switch.aquarea_force_dhw_mode` in cheap hours to shift reheat timing, in `dhw_control.mode: live`. The tank target
(`input_number.heishamon_tank_temp`) is NEVER written; the unit's own thermostat is the comfort floor. AppDaemon
`dhw_control.py` is retired. Thermostat setpoints stay manual. The legacy cheapest-hours space-heating rule
(`climate_control.py`) is retired and archived in the homelab. The homelab still owns the HA helpers, the heartbeat
watchdog `climate_optimizer_watchdog` and the HeishaMon automations. Water-temperature control, its modes and the
commands the unit accepts are documented in the homelab repository at
`docs/user-guide/heat-pump-water-temperature.md`. The AppDaemon comfort controller of
[comfort-controller-design](../planning/comfort-controller-design.md) (drafts #4699 and #4746) was superseded by
ADR-0009 and not built. The owner's decisions on the tank target are in
[dhw-price-scheduling](../planning/dhw-price-scheduling.md).

## Interfaces

- **DHW force control (ADR-0012, LIVE since 2026-12-29, 0.26.1):** the optimizer's DHW actuator writes
  `switch.aquarea_force_dhw_mode` in cheap hours to shift reheat timing, only while `dhw_control.mode` is `live`
  and the one-writer gate (`input_boolean.appdaemon_dhw_enable`) is off. The tank target is never written. Bounded
  duration (≤60 min), safe state = turn_off. Rollback: `dhw_control.enabled: false` or `dhw_control.mode: shadow`.
  AppDaemon `dhw_control.py` retired (archired). Verified live 2026-12-29: mode=2, first force on/off ok
- **Space heating, legacy (retired 2026-11-18):** `climate_control.py` read the PVPC price,
  `input_number.appdaemon_climate_min_hours_per_day` and `input_boolean.appdaemon_climate_enable` and wrote the operating
  mode; its helpers and watchdog are removed.
- **Space heating, live since 2026-11-18 (ADR-0009):** the optimizer's climate actuator
  writes `input_select.heishamon_heatmode` (`Heat+DHW` / `DHW`, minimum on 30 min and off 20 min) and the integer
  Z1 water target `input_number.heishamon_heatshift_z1` (20 to 35 degC, direct mode only, steps of at least 1 K, 2 K
  while heating already runs, once per 15 min, never lowered while the compressor runs since 2026-12-17) and a heartbeat helper, only while `climate_actuation.mode` is `live` and the owner's
  `input_select.climate_optimizer_mode` is `live` (the legacy toggle no longer exists). DHW
  (`switch.aquarea_force_dhw_mode`, the tank target), the heater, setpoints and cooling stay out of its reach
  ([service](../service.md#live-climate-control-adr-0009)). Since 2026-11-20 (ADR-0009 amendment) a steady thermostat
  reading stays usable while HA is synced (backstop 6 h), a restarting HA is held for 10 min before the safe state
  is written, and a 1 K flip-flop of the planned water target is not written. Since 0.26.2 (live 2027-01-02) a stop of the service far
  from the return of a vacation leaves the unit as it is (`climate_shadow.vacation.hold_at_shutdown`,
  [ADR-0010 amendment 2027-01-02](../adr/0010-vacation-mode.md#amendment-2027-01-02-a-stop-while-away)).
- **Consumers:** the whole-house load that the [battery load forecast](battery-load-forecast.md) learns
  from; [cop-model](cop-model.md) and [thermal-model](thermal-model.md) data; LF-1
  ([hp-consumption-forecast](hp-consumption-forecast.md)) replays it.

## Heater facts (import-limit inputs)

From the Panasonic service manual (indoor WH-ADC0309J3E5 with outdoor WH-UD09JE5 documented; the owner's
WH-ADC0309JE5C and WH-UD09JE5-1 are assumed equivalent). Page details in the homelab
`docs/user-guide/heat-pump-water-temperature.md`.

- One integrated 3.00 kW electric heater (13.0 A) on its own supply (own 16 A breaker); backup for space
  heating and, with the tank heater set to Internal, the DHW booster (p.25-26, 138, 146).
- Heat pump alone at most 3.47 kW (about 2.0 kW rated at A7W35); **worst case with the heater is about
  6.5 kW**, above the 5.0 kW import limit, which the smart meter enforces by cutting supply (cuts have
  happened).
- Automatic starts: space heating below the outdoor "O/D temp for heater ON" (default 0 degC, live reading
  0 degC; p.144); defrost if the backup heater is enabled (p.145); hot water when the tank target exceeds the
  heat pump reach, about 51 to 55 degC (p.26, 107, 137-138); the **weekly sterilization**, default 65 degC for
  10 min, a scheduled 3 kW load (p.150); anti-freeze below 6 degC (p.152); a forced heater on a heat pump
  error only if "Force Heater" = Auto (default Manual; p.144, 147-148). SMART DHW (default 20:00 to 05:00)
  can suppress reheat (p.152).
- The current 49 degC tank target (2026-10-30) is within heat pump range. Any DHW target above about
  51 degC starts the heater.
- Power-limit inputs exist (demand control 0-10 V, external compressor switch, SG-ready, CN-THERMO; most need
  the optional CZ-NS4P board; p.92-93, 98, 103, 159-163). The manual does not say demand control limits the
  heater. Whether any is fitted is unknown.
- Observed (read-only, 2023-11-08 to 2026-10-25): no heater state or heater power signal is exported, and the
  tank temperature never exceeded 51 degC, so no 65 degC sterilization or heater-boosted hot water is visible;
  the outdoor temperature was below 0 degC on only 11 days (minimum -3 degC).
- HeishaMon observation of 2026-10-30 ([regime log](regime-log.md)): the legionella/sterilization function is
  **off** (`Sterilization_State` 0; the configured 65 degC / 10 min is unused; the tank never exceeded 51 degC
  from 2023-11 to 2026-10); DHW heater lifetime hours **0**; room/backup heater lifetime hours **29**; the
  heater-on outdoor temperature is 0 degC. So the booster has never run, and the backup heater has run for
  space heating or defrost for 29 h in total, over an unknown period and not attributable to a day.
- **Heater sensors (read-only, added in homelab on 2026-10-30/31, recorded in Prometheus):**
  `binary_sensor.aquarea_sterilization_state`, `sensor.aquarea_sterilization_temperature`,
  `sensor.aquarea_sterilization_max_time`, `binary_sensor.aquarea_force_heater_state`,
  `sensor.aquarea_room_heater_operating_hours`, `sensor.aquarea_dhw_heater_operating_hours`,
  `sensor.aquarea_heater_on_outdoor_temperature`, `sensor.aquarea_heating_mode` (0 curve, 1 direct),
  `binary_sensor.aquarea_tank_heater_enabled`, `binary_sensor.aquarea_room_heater_enabled`,
  `binary_sensor.aquarea_internal_heater_state`, `binary_sensor.aquarea_external_heater_state`. Before
  them there was no heater history; it starts on those dates.
- **Decision (owner, 2026-11-05): the backup heater stays under the unit's own control.** The controller
  only writes setpoints and operating modes, never the heater. Evidence: under the legacy control the
  heater ran only inside defrost (6 min on 2026-11-04, 8 min on 2026-11-05, all within
  `binary_sensor.aquarea_defrost_active`). The one warning sign is heater minutes **outside** defrost (KPI
  below); the lever against it is fewer cold starts, that is the unit's minimum on and off times.
  Size: about 0.4 kWh per defrost event. The 02:10 local grid peak of 4.9 kW (5 kW
  contract) was defrost plus heater; the battery's 4.5 kW import guard covers an overlap with charging. Lever: fewer cold
  starts, `MIN_ON` 30 / `MIN_OFF` 20 min in the comfort controller. Follow-up: only about 6 days of heater data exist;
  recheck after a cold week.

## Calibrated on

Not fitted: the rules and `min_hours` were chosen by the owner. What exists is the observed behaviour:

- Legacy rule: hours below two thirds of the trailing mean price, else the cheapest `min_hours`; hot water
  forced in the cheapest hour of each 12 h block. Versions `climate_control@5af36d49`,
  `dhw_control@5af36d49` ([regime log](regime-log.md)).
- Observed regimes: S2 11 h; S3 10 h then 15 h from 2026-01-02. Water target 28 then 26 degC; setpoints
  23.0 in S3. Feature set `da6d678016ed`.
- Comfort history, hall-kitchen (local time, whole winters Nov to Mar, slots with a reading; S1 coverage 92%,
  S2 100%, S3 97 to 98%). Temperatures in degC:

  | | S1 | S2 | S3 |
  |---|---|---|---|
  | Setpoint mean (weekday 12 to 22) | 24.0 | 24.8 | 23.0 |
  | Weekday 12 to 22: mean / p10 / p90 | 23.4 / 22.0 / 24.4 | 23.4 / 22.4 / 24.5 | 22.2 / 21.0 / 23.2 |
  | Weekday 12 to 22: share at or above 23.5 / 25 | 56% / 5.0% | 47% / 0.7% | 2.9% / 0.2% |
  | Weekend 09 to 22: mean, share at or above 23.5 | 23.7, 71% | 23.6, 59% | 22.2, 4.5% |
  | Night 00 to 07: mean | 23.1 | 22.9 | 21.7 |
  | Share of time below 21: bedroom / hall-kitchen | 6.4% / 5.2% | 2.5% / 1.5% | 15.5% / 12.3% |
  | Bedroom p10 | 21.5 | 21.8 | 20.4 |

  The 23.5 degC target of the comfort schedule was met about half the weekday afternoons under the S1 and
  S2 setpoints and almost never under S3 (setpoint 23.0), where the bedroom spent 15.5% of the winter below
  21 degC. Reproduce: `uv run python hack/comfort_history.py --feature-set da6d678016ed
  --data-dir <store>` (writes `<store>/analysis/v1/comfort-history/<run-id>/`).
- Comfort evidence is an **association**: 15 h days against 10 h days in S3 show about 12% against 39% of
  time below 22 degC for +16% heating electricity ([climate plan](../planning/climate-optimizer-implementation.md),
  [replay](../planning/system-replay.md)). Months apart, so confounded.

## Compressor cycling (2026-12-17)

Measured on 3 to 16 December 2026 (live actuator, `sensor.aquarea_compressor_frequency`, the start counter and the
actuator's writes):

- **21.1 compressor starts a day** (15.8 with defrost restarts merged); median space-heating run 32 min, 30 % of the
  runs 10 min or shorter. Start cost about 0.030 kWh each, about 0.4 kWh a day.
- **Why runs ended:** the unit's own water thermostat 40 %, a lower water target from the actuator 27 %, a switch to
  `DHW` 13 %, the end of a hot-water run 16 %, the safe state 4 %.
- **Minimum output:** the compressor does not modulate below 2.1 to 2.9 kW of heat. The floor circuits take about
  1.2 kW at 30 degC water and 2.5 kW at 33 degC, so at a low target the water reaches the request within minutes and
  the unit stops on its own thermostat. Share of planned heating time with the compressor off: 93 % of the slots at a
  target of 28 degC or less, 58 % at 31 degC, 8 % at 34 degC.

The fix has two parts, both on with a rollback switch:

1. The plan leaves out the water levels whose heat is below the minimum output (`machine.min_output_kw: 2.5` in
   `config/climate-mpc.yaml`, [climate-mpc](climate-mpc.md)): it plans fewer, warmer blocks that the floor can absorb
   instead of long low targets the pump cannot hold.
2. The actuator never lowers the water target while the compressor runs (`climate_actuation.hold_water_while_running`,
   [service](../service.md)): the lower request would end the run, and the next replan would start it again.

A closed-loop simulation (the repository's MILP each hour, the actuator's rules, a minute-level plant calibrated on the
live runs; 6 days from 2026-12-10, one seed, the model in force at the 0.25.1 deploy: `ua` 0.144, `q0` 0.745, forecast
on the sensor's basis) gave:

| | Starts a day | Electricity, kWh a day | Hall-kitchen mean / minimum, degC |
|---|---|---|---|
| As deployed in 0.25.1 | 19.2 | 7.55 | 25.1 / 24.4 |
| Minimum output only | 8.3 | 7.73 | 25.1 / 24.2 |
| Hold during a run only | 14.5 | 8.03 | 25.2 / 24.5 |
| Both (shipped) | 8.2 | 7.75 | 25.1 / 24.2 |

With both parts the planned heating time with the compressor idle fell from 2.7 h a day to none, and the electricity
rose about 2 % (2.1 % with the change of stored heat at the end counted), within what one seed resolves. The
simulation left every level out of a slot where none reached the minimum, which made 2 of 144 plans unusable; the code
keeps the warmest level in such a slot instead. Scripts and results stay outside the repository (energy data).
Long constant targets of 30 to 32 degC are the band where the unit cycles most: the plan should not prefer them.
Check after the deploy: compressor starts per day (KPI below; 21 before) and the run length.

Checked 2026-12-29 (local-day counter, deduplicated across HA exporter migrations): pre-fix Dec 3–17 median 21.0/day;
post-fix occupied Dec 18 – Dec 23 15:00 UTC median 15.5, mean 18.0 (Dec 19 warm-day outlier 33, 10.6 degC station mean;
excluding it median 15); vacation Dec 23 15:00 UTC – Dec 29 ~1/day, all DHW tank maintenance. Targets 32–33 degC only,
60 `water_running` holds Dec 18–22; reduction ~26 % vs simulated 8.2/day. Run length not verifiable from long-term
Prometheus storage. Next check at the Jan 1 recovery warm-up. See the
[review-followups thread](../planning/review-followups.md).

## Assumptions

- Mode command path `input_select.heishamon_heatmode` is reliable (years of operation, owner decision).
  It is only a request: the helper-to-MQTT automations carry it to the CZ-TAW1B bridge, and the bridge
  must accept commands. The GoHeishaMon v2.0.0 firmware (2026-12-04) enforces `Readonly` at a command
  policy gate; a read-only config blocked every write for about 13 h while the helpers still showed the
  requested values ([regime log](regime-log.md), 2026-12-05). The actuator's readback against the observed
  pump state detects a refused command (`readback_timeout`); the helper state alone does not.
- The pump runs a fixed direct water target; the stored heating curve is inactive
  ([C7-F](../planning/climate-flow-calibration-optimization.md)).
- Setpoints are manual and high enough that comfort-room valves stay open.
- The heater stays off in normal operation, apart from a few minutes a day inside defrost (hot water at or below about 50 degC, outdoor above 0 degC); the
  weekly sterilization, the one scheduled exception, is observed off on 2026-10-30 (the facts above).
- The comfort schedule ([ADR-0006](../adr/0006-decouple-heat-pump-comfort-from-battery-price-optimisation.md): hall-kitchen at least 23.5 degC from 12:00 on weekdays and from 09:00
  at weekends, all rooms at least 21 degC) can be met by optimum start with the fewest kWh. Untested:
  the schedule shape was never replayed.

## Invalidated when

- Any change of rule version, `min_hours`, enable flag, water target, curve or setpoint (log it first).
  A changed hour selection also needs a matching `structured_forecast.py` replay update.
- The comfort controller goes live, the legacy rule is retired (both done by the optimizer on 2026-11-18, regime log), the DHW rule changes (cheapest 2 h by
  price / COP, at most 50 degC) or boost starts: the load shape changes for every consumer listed above.
- The heater facts change (tank target above about 51 degC, sterilization or "Force Heater" enabled, a
  power-limit input fitted, a model difference from the manual).
- A fourth price reactor appears: there are three by design (battery optimiser, DHW scheduler, boost);
  the legacy rule or a battery with native price features would be extra.

## Recalibrate by

There is no fit; the check is measurement. After a change: wait 28 days, then
`uv run battery-optimizer build-features --signal-set climate` and `uv run python hack/climate_audit.py`
on the new window. Acceptance: all rooms stay at or above 21 degC, the hall-kitchen reaches 23.5 degC at
the scheduled time, and kWh per heating degree-day and Kh below 22 degC are no worse than the 15 h days
(replay: about 0.75 kWh/HDD, about 1.15 Kh/day).

## KPIs

Observability only; the KPIs come from Home Assistant's own `hass_*` metrics, and the actuator's own series are
`battery_optimizer_climate_actuator_*`. The thresholds are the section-B criteria of the
[preregistration](../planning/climate-preregistration-2026-27.md#3-b-comfort-controller-beforeafter-design-section-12);
the comfort controller will be judged on the same series. `{R}` stands for
the matcher `entity=~"climate.thermostat_(bedroom|hall_kitchen|office_t)"`. Dashboard: `Climate: heat-pump controller`
(uid `climate-heat-pump-controller`).

| KPI | Where |
|---|---|
| Tracking: room temperature minus setpoint, K | `max by (entity) (hass_climate_current_temperature_celsius{R}) - max by (entity) (hass_climate_target_temperature_celsius{R})` |
| Each room below 21 degC (at most 3% of time) | `avg_over_time((max by (entity) (hass_climate_current_temperature_celsius{R}) < bool 21)[1d:5m])`; offline `uv run python hack/comfort_history.py` |
| Hall-kitchen below 23.5 degC in the weekday day window (at most 10%) | `avg_over_time((max(hass_climate_current_temperature_celsius{entity="climate.thermostat_hall_kitchen"}) < bool 23.5 and on() (hour() >= 11 and hour() < 21 and day_of_week() >= 1 and day_of_week() <= 5))[7d:5m])` (UTC 11 to 21 is local 12 to 22 in winter time, an hour off in summer time) |
| Heating electricity per heating degree-day (at most +20% against the S3 baseline) | `sum(increase(hass_sensor_energy_kwh{entity="sensor.aquarea_heat_energy_consumed"}[1d])) / ((15 - avg_over_time(max(hass_sensor_unit_celsius{entity="sensor.aquarea_outside_ambient_temperature"})[1d:5m])) > 1)` (unit sensor, which reads low while running); offline `hack/climate_audit.py` and the replay's about 0.75 kWh/HDD |
| Compressor starts per day (median at most 20) | `sum(increase(hass_sensor_state{entity="sensor.aquarea_compressor_start_stop_counter"}[1d]))` |
| Rule activity: heating and hot-water hours against `min_hours` | `count_over_time((max(hass_sensor_power_w{entity="sensor.aquarea_heat_power_consumed"}) > 0)[1d:5m]) / 12` (and `dhw`) against the plan; the legacy `min_hours` helper, enable toggle and `automation.appdaemon_climate_watchdog` were removed on 2026-11-18, the optimizer's writes, fallbacks and heartbeats are `battery_optimizer_climate_actuator_*` |
| Heater safety (booster stays off) | `hass_binary_sensor_state{entity=~"binary_sensor.aquarea_(internal_heater_state\|external_heater_state\|force_heater_state\|sterilization_state)"}`; `sum by (entity) (increase(hass_sensor_unit_h{entity=~"sensor.aquarea_(room\|dhw)_heater_operating_hours"}[7d]))` (hot-water heater hours unchanged) |
| Backup heater minutes outside defrost (target 0 a day; early November 2026: 0 outside defrost, 6 to 8 min a day inside it) | `sum_over_time(((max(hass_binary_sensor_state{entity=~"binary_sensor.aquarea_(internal\|external)_heater_state"}) > bool 0) * on() (1 - max(hass_binary_sensor_state{entity="binary_sensor.aquarea_defrost_active"})))[24h:1m])`; dashboard panel `Heater minutes outside defrost`; the homelab alert `HeatPumpHeaterOutsideDefrost` fires on heater on and defrost off for 5 minutes (decision in the heater facts above) |
| Tank never above 50 degC | `max_over_time(max(hass_sensor_unit_celsius{entity="sensor.aquarea_tank_temperature"})[1d:5m])` |

Not yet measured: the share of hot-water energy inside the scheduled window (the window is not a metric;
section B reports it not evaluable, declared deviation 9), and what the controller decided and why (planned
hours, the mode it commanded): the legacy rule exports only the helpers above and the successor is not built.

## Status

**stale** (2026-11-18): space heating moved from the legacy cheapest-hours rule to the optimizer's climate actuator
(live since about 14:28 local, [regime log](regime-log.md)); DHW force control moved from AppDaemon `dhw_control.py`
to the optimizer's DHW actuator (live since 2026-12-29, 0.26.1; [regime log](regime-log.md)). The legacy-rule
calibration above (rule versions, `min_hours`, the S1 to S3 comfort history) describes the retired regime and is kept as
the baseline of the before/after comparison. The 28-day settling clock runs until 2026-12-16; recalibrate by the
section above on the window after it. Space heating is off for the season at the switch (operating mode `DHW` until the
owner's first heating day), so the first live ticks are a handover check, not a comfort result.
2026-12-05: the CZ-TAW1B bridge runs GoHeishaMon v2.0.0 (since 2026-12-04); its read-only trial config
blocked the write path from 2026-12-04 18:45 to 2026-12-05 07:53 local (pump stuck `Heat+DHW`, Z1 34 degC;
[regime log](regime-log.md)). Writable again since the owner-approved `Readonly=false` apply of 2026-12-05;
exclude the outage window from calibration and scoring windows. The settling clock is not restarted.
