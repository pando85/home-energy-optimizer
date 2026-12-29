# ADR-0012: Optimizer DHW force control

- **Status:** Implemented (code PR); deploy pending.
- **Date:** 2026-12-29
- **Decision owners:** Homelab maintainers (the owner took the decisions below)
- **Supersedes in part:** [ADR-0009](0009-live-climate-control.md) decision 3 ("DHW stays with
  AppDaemon `dhw_control.py`") and [dhw-price-scheduling](../planning/dhw-price-scheduling.md)
  section 8. The optimizer now writes DHW.
- **Extends:** [ADR-0009](0009-live-climate-control.md) (climate control architecture) and
  [ADR-0007](0007-live-battery-control.md) (allowlist pattern).

## Context

The heat pump's DHW reheat was controlled by AppDaemon `dhw_control.py`, which turned on
`switch.aquarea_force_dhw_mode` in the cheapest hour of each 12-hour block. The tank target
(`input_number.heishamon_tank_temp`, 50 °C) was manual and never written. The optimizer planned
space heating only; DHW was transparent to its limits and stayed in the load-forecast residual.

The force switch is a **timing shift**, not a boost: it moves reheat into cheap hours. The unit's
own thermostat is the comfort floor (the tank target is never written). The 3 kW heater never
starts because the tank target stays at 50 °C (the heat pump alone covers it).

## Decision

1. **One-entity allowlist widening.** The guard admits exactly `switch.turn_on/off` on
   `switch.aquarea_force_dhw_mode`, only when `dhw_control.enabled` AND `dhw_control.mode: live`.
   The tank target (`input_number.heishamon_tank_temp`) and the AppDaemon enable toggle
   (`input_boolean.appdaemon_dhw_enable`) are never written.

2. **Three modes, one section.** `dhw_control.mode: shadow | dry_run | live` in
   `config/service.yaml`, independent of the battery's `mode` and of `climate_actuation`. `shadow`
   (the code default) plans only and never writes. `dry_run` records intended writes under
   `<data_dir>/service/v1/dhw_actuation/`. `live` sends, and only when the service `mode: live`.

3. **One-writer gate.** While `input_boolean.appdaemon_dhw_enable` reads `on` (the legacy
   AppDaemon controller is active) the actuator writes nothing at all. A missing helper counts as
   off. The owner's kill switch (`input_boolean.battery_optimizer_live`) also blocks writes.

4. **Comfort floor.** The tank target is never written. The actuator reads it and forces only when
   the tank is below the target (so forcing actually does something). The unit's own thermostat is
   the comfort floor; the optimizer's role is to shift timing, not raise the bar.

5. **Legionella stance unchanged.** Off (owner decision 2026-10-31). The optimizer does not
   introduce sterilization cycles.

6. **DHW COP prior provisional.** The lift table (12-28 K) does not cover the DHW range (35-50 K
   lift). The DHW planner uses a constant `cop_prior` (default 2.4) for energy estimation. This is
   provisional and will be calibrated from live data.

7. **No-double-count load-forecast rule.** When `dhw_control.enabled`, the measured DHW
   electricity is removed from the load-forecast residual (so it is not counted twice: once in the
   plan and once in the trailing mean). When disabled or shadow, the existing behaviour is
   unchanged.

8. **AppDaemon `dhw_control.py` retired.** The homelab PR disables the AppDaemon app. The
   `input_boolean.appdaemon_dhw_enable` helper stays as the one-writer gate (when off, the
   optimizer owns DHW; when on, the legacy controller does). The vacation `dhw_switch.py` is left
   inert (the boolean stays off, the `already_off` path); the DHW planner handles vacation
   maintenance shifting.

## Safety layers

| Layer | Protects against | Does not cover |
|---|---|---|
| The unit's own protections and the tank thermostat | Tank over-temperature, the heater policy | Economics, timing |
| Our guard (allowlist, one-writer gate, kill switch) | Any write outside one entity, a second writer | Its own process death, HA loss |
| Bounded duration (≤60 min) | A stuck-on force switch | A thermostat failure |
| Tank < target check | Forcing when the tank is already hot (wasted kWh) | A bad sensor reading |

## Rollback

Set `dhw_control.enabled: false` or `dhw_control.mode: shadow` in the deployed config and roll
out. The force switch stays at its last state (off, the safe state). To bring the legacy
controller back, re-enable AppDaemon `dhw_control.py` and set `input_boolean.appdaemon_dhw_enable`
to `on`; the optimizer's one-writer gate blocks its writes.

## Consequences and risks

- **The DHW COP prior is provisional.** The lift table does not cover the DHW range; the constant
  `cop_prior` (2.4) is a placeholder. The first live runs will record the actual energy and refine
  the estimate.
- **Components go stale** at the switch (28-day settling clock): hp-consumption-forecast (DHW out
  of residual when live), heat-pump-controller (DHW now optimizer-controlled).
- **Interaction with the climate actuator.** The climate actuator writes the heat mode and water
  target; the DHW actuator writes the force switch. Both can run together (the unit's own priority
  handles DHW-over-heating). The import-limit guards (battery's 4500 W cap, HP plan price-blind)
  carry the overlap.

## Implementation

- `service/ha_guard.py`: `dhw_allowlist()` mirrors `battery_allowlist()` / `climate_allowlist()`.
- `service/config.py`: `DhwControlSettings` + `DhwControlEntities` dataclasses.
- `service/dhw_actuator.py`: tick loop, gates, bounded duration, safe state.
- `service/dhw_plan_load.py`: DHW plan in the load forecast (no-double-count).
- `climate/dhw.py`: pure DHW planner (price ranking).
- `config/service.yaml`: `dhw_control:` section.
- Tests: `test_dhw_planner.py`, `test_dhw_actuator.py`, `test_dhw_plan_load.py`.
