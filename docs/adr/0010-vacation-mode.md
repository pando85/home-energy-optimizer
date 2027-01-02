# ADR-0010: Vacation mode: the optimizer plans the absence and the return

- **Status:** **Accepted 2026-11-23 for v1** (owner). v1 is built (this ADR's [Decision](#decision-v1)); the items
  under [After the first vacation](#after-the-first-vacation) are agreed directions, not built, except the observer
  fast restart, built by the [amendment of 2026-12-03](#amendment-2026-12-03-observer-fast-restart-telemetry-freshness-and-the-hold-on-telemetry-loss)
  together with a telemetry freshness check and the hold on telemetry loss, the empty-house load profile of the
  battery planner, built by the [amendment of 2026-12-03](#amendment-2026-12-03-vacation-load-profile), the
  empty-house model, built as [ADR-0011](0011-three-node-thermal-model-for-vacation-planning.md) (three-node model, on
  for vacations), and the recovery check, built by the
  [amendment of 2026-12-03 (recovery check)](#amendment-2026-12-03-recovery-check). Nothing here changes the write
  allowlist of [ADR-0009](0009-live-climate-control.md).
- **Date:** 2026-11-23
- **Decision owners:** Homelab maintainers (the owner took the decisions below on 2026-11-23)
- **Extends:** [ADR-0009](0009-live-climate-control.md) (live climate control: the optimizer writes space heating)
  and [ADR-0006](0006-decouple-heat-pump-comfort-from-battery-price-optimisation.md).
- **Implementation (v1):** `climate/vacation.py` (the window, the schedule, the horizon, the contract object),
  `climate/shadow.py` (`decide`, `decision_hours`), `service/climate_shadow.py` (window records, refit window,
  forced re-decision), `service/climate_actuator.py` (guard and vacation hold), `service/runtime.py` (helpers,
  re-decision on a change, summary), `climate/plan_export.py`, `service/metrics.py`, `service/config.py`
  (`climate_shadow.vacation`), `docs/schemas/climate-plan-v1.json`. The homelab half (the two helpers, a cancel
  script, the dashboard section, alert rules) is a separate repository's change.

## Context

The owner wants to mark an absence on the Climate optimizer dashboard ("out from 12-12 to 19-12") and have the
optimizer decide how to spend it: no comfort while nobody is home, and the configured comfort again on return, for
the least energy. Before v1 nothing did that:

| Fact | Consequence |
|---|---|
| The climate shadow read an `input_boolean.comfort_away` that was never created; when on, every room's minimum became its floor | Away would only drop the day minimums; the house would still be held at 18 to 23 degC |
| The actuator forces `Heat+DHW` for any comfort room below its floor (ADR-0009 decision 6); the floor helpers are bounded to 18 to 23 degC | Even a perfect plan could not let the house cool below 18 degC |
| The MPC is price-blind and minimises predicted heat-pump electricity plus a start penalty, comfort as soft minimums ([climate-mpc](../components/climate-mpc.md)) | With no minimum during the absence its optimum is to coast and heat as late as the return allows: a colder house loses less heat |
| The horizon is 24 h; the terminal term charges heat content below the initial one at its end | A 24 h plan cannot see a return days ahead, and the terminal term penalises the coasting the absence is for |
| Past absences with heating off (presence history, 2024 to 2026) took the comfort-room mean to about 17.5 degC in the coldest week and 19 to 21 degC in autumn and spring; the warm-ups after them took 1.5 to 2.5 days under the legacy controller | The warm-up can be longer than 24 h, so the horizon must reach the return |
| `q0` and the diurnal gain `D` of the thermal model stand for occupancy and internal gains, which an empty house does not have | The model predicts an empty house warmer than it is: it under-predicts the warm-up |
| The weekly causal re-estimation (`model.reestimate`) refits `ua` and `q0` on a trailing 28-day window | An absence in the window biases `q0` low for weeks after the return |
| A data outage longer than 1 h restarts the observer, which needs 24 h of data before it plans again; meanwhile the actuator falls back to `Heat+DHW` at 26 degC | An outage during an absence would heat the empty house for about a day |

### Owner decisions of 2026-11-23

1. **The optimizer owns vacations**, not a Home Assistant automation. The owner sets only when the house is empty
   (Leave, Return); the optimizer decides how cold it gets and when to warm up.
2. **No temperature knob for the owner.** How low the house goes should follow from the model and real data. v1
   has only a building **guard** of 12 degC, below anything the house has reached unheated, as a backstop; a
   data-driven damp limit needs room humidity sensors (after the first vacation).
3. **Ready 2 h before the return.**
4. **Thermostat schedules are not touched** (ADR-0009 decision 4 stands).
5. **Ship v1 before the first absence** (about 36 h after this decision) and improve it with that week's data.
6. **Hot water stays out of v1** (AppDaemon `dhw_control.py` runs unchanged); see after the first vacation.

## Decision (v1)

### 1. Interface: two dates, read only

- Two Home Assistant helpers, created by the homelab: `input_datetime.climate_vacation_start` (**Leave**) and
  `input_datetime.climate_vacation_end` (**Return**), date and time, local time.
- A window is **valid** when both parse, `end > start`, `end > now` and `end - start <= max_days` (60). There is
  no on/off boolean: the dates are the only source of truth.
- **No vacation** without an error: both equal (the owner's cancel, and fresh helpers) or `end` in the past.
- **Rejected** (`invalid_reason`): `unparseable`, `end_before_start`, `too_long`; `helpers_unavailable` when a
  helper is missing or unavailable. The contract echoes a rejected window's helper values so the owner sees what
  was rejected. Every rejection means the normal schedule: the failure mode is heating an empty house, never a
  cold return. Exception: while the helpers are **unavailable** (a restarting Home Assistant) the decision and the
  actuator keep the last valid window until its end, so a restart does not end a vacation for an hour.
- Read through the Home Assistant session (entity store): availability, **no age test** (ADR-0009 amendment of
  2026-11-18). The optimizer **never writes** them; the allowlist is unchanged.
- A change of either helper (not the first state of a sync) decides the current boundary again 60 s later
  (flagged `redecision`, never scored twice) and wakes the actuator, which reads the helpers on every tick.

### 2. Comfort schedule of a vacation

With `ready_at = end - ready_margin_minutes` (120), by the slot's **end** time (the MILP compares the minimum with
the end-of-slot state):

| Slot end | Comfort minimum per room |
|---|---|
| before `start` | the normal schedule |
| `[start, ready_at)` | only the guard `guard_c` (12 degC) |
| `[ready_at, end)` | the normal schedule's minimum **at `end`** (floor, and the day minimum if `end` is in the window); amended 2026-12-03: up to and including `end`, the day minimum also at either edge of the window, and a firmer penalty ([amendment](#amendment-2026-12-03-return-target)) |
| from `end` | the normal schedule |

The valve model keeps the normal schedule's setpoints (the thermostats are not touched), not the old away
override. A window that starts inside the horizon is the mirror of optimum start: nothing is required after Leave.

### 3. The horizon covers the return

- Once `ready_at` is within `lookahead_hours` (48), the decision's horizon is `end + 6 h` (whole hours, at least
  the configured 24 h, at most 72 h). The decision record keeps every slot of it (`plan_on`, `plan_temps`,
  `horizon_hours`), so the warm-up can be scored after the trip; the gate scoring still reads the first 24 h.
- **Terminal term off** when the horizon ends inside `[start, ready_at)`; on (normal) when it covers the return.
- The DHW mask beyond the first day repeats yesterday's measured slots day after day. Beyond the forecast the
  outdoor temperature holds its last value (as today).
- **Solve time** (synthetic house and prior of the tests, the committed solver settings: 7 water levels, three
  re-linearisations, 20 s limit; three decision times each): one MILP solve at most 5.4 s at 24 h, 3.0 s at 50 h,
  2.9 s at 56 h (the default configuration's longest), 3.6 s at 72 h; the whole decision at most 8.2 s. All
  `optimal`. No hourly blocks were needed. The live solve-duration histogram is the check on real data.
- **Warm-up start** (`recovery_start`, v1): the first planned heating slot inside `[start, ready_at)`. Once it has
  begun it is kept for the window, so a later plan that starts with a short pause (the minimum off) does not flip
  the phase back to `away`.

### 4. Actuator

- During `[start, ready_at)` every room's floor is the guard: a room below it forces `Heat+DHW` (a **guard
  override**, its own gauge; the floor-override counter is not touched). From `ready_at` the normal floors apply,
  so a late warm-up is caught by the floor override.
- **Vacation hold:** during `[start, ready_at - lookahead_hours)` a fallback caused by the plan (none, stale, not
  from this process, invalid, failed, no observer state) holds heating **off** (`DHW`) with the guard still
  forced, instead of the safe state. The heartbeat continues (the optimizer is alive and holding on purpose). It
  is counted in `climate_actuator_vacation_fallbacks_total`, never in `climate_actuator_fallbacks_total`.
- A missing room reading or mode sensor keeps the normal fallback (the guard cannot be proven), and so does any
  fallback from `ready_at - lookahead_hours` on: with the return near, the worst case is extra kWh again.
  **Amended 2026-12-03:** inside the hold window a missing mode sensor (or stale telemetry) is a hold too, see
  [below](#amendment-2026-12-03-observer-fast-restart-telemetry-freshness-and-the-hold-on-telemetry-loss); a
  missing room reading still keeps the normal fallback.
- Everything else of ADR-0009 is unchanged: machine limits, restart grace, legacy toggle, the owner's select.

### 5. Model and measurement hygiene

- The observer keeps running through the absence; the hourly replan from the measured rooms corrects the
  occupancy bias of the coasting prediction.
- The model is unchanged in v1 (`q0` and `D` kept). Its bias makes the warm-up late, not early; the 2 h margin,
  the hourly replan and the floor override from `ready_at` absorb it.
- Every window is recorded (`climate_vacations`, closed at a cancel or a change with its effective end), so a
  restart remembers it. The weekly refit of `ua`/`q0` first **paused** while a vacation overlapped its trailing
  window or was under way (the last parameters stayed); since 2026-12-03 it
  [leaves the vacation days out instead](#amendment-2026-12-03-refit-leaves-the-vacation-days-out).
- Decision records carry `inputs.vacation`, score records `vacation_phase`. Leaving vacation days out of the
  gate is a **declared deviation** from [the 2026-27 preregistration](../planning/climate-preregistration-2026-27.md),
  still to be written there (after the first vacation).

### 6. Contract (v1, additive)

`inputs.vacation` (and the flat summary's `vacation`, **always** present because it is read from the helpers at the
request) is `{phase, start, end, ready_at, recovery_start, guard_c, invalid_reason}` with `phase` one of `none`,
`scheduled`, `away`, `recovery`, `ready` ([contract](../climate-plan-contract.md)). `slots.n` is 96 normally and up
to 288 near a return. `inputs.away` stays for now.

### 7. Metrics

`climate_vacation_phase{phase}` and `climate_vacation_invalid{reason}` (one-hot, pre-labelled; an empty or finished
window is not invalid), `climate_actuator_vacation_fallbacks_total{reason}`,
`climate_actuator_vacation_fallback_active`, `climate_actuator_guard_override_rooms`
([service](../service.md#vacation-mode-adr-0010)).

### 8. Configuration

`climate_shadow.vacation`: `enabled` (true), `start_entity`, `end_entity`, `guard_c` (12.0), `ready_margin_minutes`
(120), `lookahead_hours` (48), `max_days` (60), and since 2026-12-03 `return_penalty_factor` (10), `recovery_factor`
(1.5) and `recovery_max_horizon_hours` (72) ([configuration](../configuration.md)).

## Safety

- No new write path, entity or service call; the allowlist of ADR-0009 is unchanged.
- Invalid dates, a missing helper or a disabled feature mean the normal schedule. A plan failure during the absence
  holds heating off with the guard enforced by the actuator independently of the plan; near the return, and
  whenever the rooms or the unit cannot be read, the normal safe state applies.
- The HA watchdog is untouched: the heartbeat continues during a hold, and stops only if the optimizer stops.

## Consequences and risks

- **Saving:** a week away spends most of the absence with space heating off.
- **Late warm-up** if the empty house is colder than modelled: mitigated by the margin, the hourly replan and the
  floor override at `ready_at`. Measured on the first vacation.
- **Solve time** at 48 to 72 h: measured on synthetic data only (section 3); watch the solve-duration histogram.
- **Battery planning:** the load forecaster does not know the house is empty (after the first vacation).
- **Dashboards:** a 72 h plan has three times the slots; consumers that assume 96 slots must not.

## Data to collect during the first vacation

What we already know, from five past whole-house absences with space heating off (2 to 8.5 days, autumn
to late winter; offline analysis `hack/absence_analysis.py`, private outputs in the data dir):

- **The empty house settles high.** About 1 to 1.5 K the first day, then slowly towards
  `T_eq ~ 13.8 + 0.49 T_out` (12 settled days, RMSE 0.4 K): about 17 to 18 degC in a cold week, 7 to 11 K above
  outdoor. The 12 degC guard is not expected to bind. The bedroom runs coldest when the house is empty.
- **The model fails safe, but for the wrong reason.** Open loop with `Q = 0` it is too warm for the first one to
  two days (+0.4 to +1.0 K) and too cold after about four (down to -1.7 K at 120 h): it settles at
  `T_out + q0/ua`, about 4 K above outdoor against the measured 7 to 11 K. Dropping `D` changes nothing and a
  refit of `q0` asks for *more* gain, not less: the error is structural (a slow envelope node the air + slab
  model lacks), not an occupancy gain.
- **Warm-ups are much faster than modelled.** Measured 3 to 6 h from about 19 degC to a 21 degC room mean, with
  6.4 to 6.8 kW of heat delivered at 27 to 29 degC water; the prior's heat law caps at 4.0 kW and the model
  predicts the same warm-ups 1.2 to 10 times slower. The model's worst plausible case (hall 24 degC from
  17.3 degC at 0 degC outdoor, 4 kW) is about 40 h, inside the 48 h look-ahead. So v1 starts warm-ups early:
  extra kWh, not a cold return.
- **An observer restart happens:** one absence had a 4 h thermostat data gap that restarted the observer; live,
  that is a `no_state` decision, which the vacation hold now turns into "heating held off".

What to collect on this vacation (most of it is already recorded; the gaps are marked):

1. **The decisions and their extended plans** (`climate_decisions`, `predicted_room_c` up to 72 h) against the
   measured rooms, every hour: the coasting and warm-up error of the model the plan actually used.
2. **One clean warm-up at the plan's water target** (up to 35 degC): heat delivered per slot, water target, flow
   and return, compressor, each thermostat's `hvac_action` and when each room reaches its floor and the hall its
   day minimum. All history is at 26 to 29 degC water, so this calibrates the heat cap (4.0 kW modelled, 6.5+
   measured) and the fast air response.
3. **Exact labels:** the window as the optimizer read it (`climate_vacations` records), any visit, window
   opening or shutter change (gap: logged by hand by the owner on return), interior doors left open or closed.
4. **Base internal gains while empty:** the servers circuit and the other base load (Shelly circuits), and the
   hot-water tank's losses (AppDaemon `dhw_control` off during the trip, so the tank runs on the unit's own
   control): a measured gain instead of `q0`.
5. **Solar:** a radiation or PV series (gap: the solar gain sits on its lower bound in the prior).
6. **Gap, hardware:** room humidity (for the data-driven guard) and a floor-surface temperature (to separate the
   heated slab from the slow envelope node). Not available for this trip.

## Data from the first vacation

The first window (Leave 2026-11-25 00:00, Return 2026-12-02 22:00 local, [regime log](../components/regime-log.md))
lost the heat-pump telemetry from 2026-11-26 about 08:21 to 08:30 UTC (the last updates of its topics) to
2026-12-01 about 07:39 UTC, so the 48 h look-ahead and the vacation hold never ran live and the warm-up started as the safe-state fallback. Follow-up analysis of
2026-12-03 (private outputs in the data dir; `hack/climate_vacation_followup.py`, `hack/absence_analysis.py`):

- **The plans under-predicted the delivered heat by about 1.7x, and the cause is the valve input, not the heat
  law.** The plan's valve cap assumed the design's thermostat setpoints (minimum + 0.5 K) while the real, manual
  setpoints were 25/27/24 degC, so it shut the bedroom and office T valves once they passed 21.25 degC. Driven by
  the heating the unit really executed from each decision's origin, the model gives 0.56 to 0.66 of the measured
  heat with the assumed setpoints and 0.95 to 1.05 with the measured ones (live days before the trip, the days
  after the gap and the 12-02 warm-up); the prior's heat law was not recalibrated: a refit on the live slots
  does no better out of sample. **Fixed:** the plan reads the measured setpoints
  (`comfort.valve_setpoints: measured`, [climate-mpc](../components/climate-mpc.md)). The heat cap above about
  10 K of water-minus-slab stays weakly identified (about 30% above the capped law in 20 live slots).
- **The thermal model is slow on warm-ups even with the right heat**: -0.6 K at `ready_at` on the 12-02 warm-up
  (11 h), -1.0 K at 24 h on the safe-state warm-up of 12-01 (room mean 19.3 to 21 degC in 6.75 h measured, about 30 h
  modelled). With the 2 h margin this errs early (extra kWh), not cold.
- **Coasting:** the hourly plans' 24 h-ahead room-mean error went from +0.1 K on day 1 to -0.4, -0.6, -0.7 and
  -0.8 K on days 2 to 5 (from day 2 the observer read the frozen outdoor value); open loop from Leave the model is
  +0.8 K at 24 h and -2.7 K at 120 h; the house settled at about 19 degC, 13 K above outdoor. This matches the five
  past absences: structural, not an occupancy gain (section above). A free refit of the two-state model on the
  coasting windows, left out one absence at a time, predicts this trip within 0.35 K up to 120 h (pooled over the
  six absences about 0.4 K RMSE), but it puts the capacity in a slow node and never completes a warm-up, so it is
  no planning model. The hourly re-anchoring keeps the effect on a 24 h plan small; it matters for the 48 h
  look-ahead (the model sees the house colder than it is and starts early). **Not changed now**; see the
  empty-house model below.
- **Replay of the 48 h look-ahead** (offline, `hack/climate_vacation_followup.py lookahead`: the decisions from
  `ready_at - 48 h`, 2026-11-30 19:00 UTC, with the recorded forecasts, helper levels and model parameters, the
  telemetry gap bridged with no space heat and the issued outdoor forecast, the observer on the measured rooms,
  the measured valve setpoints and the return target of the [amendment](#amendment-2026-12-03-return-target)).
  The house really coasted with heating off until the gap ended, as the replayed plans had it, so the 13 hourly
  decisions to 12-01 07:00 UTC are anchored on data. They agree: **warm-up start 2026-12-01 09:45 to 10:00 UTC,
  about 33 h before `ready_at`**, 132 to 133 heating slots to `ready_at` at 27 to 35 degC water (mostly 27 to 31),
  and predicted rooms at `ready_at` of 24.2 (bedroom), 24.5 to 24.6 (hall-kitchen, its day minimum) and 24.8 degC
  (office T). The predicted electricity to `ready_at` is about 1.8 times what the safe state from 07:39 UTC and the
  live plan from 12-02 08:10 UTC used, which reached 23.5/22.9/24.0 degC: the hall's 1.6 K more costs that much in
  the model because its warm-up is slow (above), so the real need is likely lower and the real rooms warmer than
  predicted (0.5 to 1 K). With the design's setpoints (the old valve input) the replay heats from the first
  decision on, 30% more slots, and still predicts the hall 0.7 K short at `ready_at`: the valve fix is what makes
  the 48 h plan reach the target at all.
- **Not collected:** visits, window and door states (owner's log), the base internal gains while empty, solar,
  room humidity and a floor-surface temperature (no hardware); the hot-water tank data cover only about 1.4 days.

## After the first vacation

Agreed directions, not built:

- **Recovery check** (built, [amendment 2026-12-03](#amendment-2026-12-03-recovery-check)): at every decision during
  the absence, simulate the fastest warm-up from the current state and extend the horizon (or start now) when it
  would not fit before `ready_at`; the look-ahead alone covers a one-week trip in late autumn.
- **Observer fast restart** (built, [amendment 2026-12-03](#amendment-2026-12-03-observer-fast-restart-telemetry-freshness-and-the-hold-on-telemetry-loss)):
  after hours with heating off the slab sits near the air temperature, so the observer can start from the measured
  rooms instead of waiting 24 h.
- **Empty-house model** (built: [ADR-0011](0011-three-node-thermal-model-for-vacation-planning.md), a three-node
  model with measured internal gains and the datasheet heat cap that plans while a vacation is active; the text
  below is the direction as agreed): the past absences and this trip show the error is structural, not an occupancy gain
  ([data](#data-from-the-first-vacation)). Plan: a third, slow envelope state between the air and outdoor (the
  free coasting refit's slow node), fitted jointly on the coasting windows and the warm-ups so it also fixes the
  slow modelled warm-up, validated on held-out absences (six so far) and on the live days, behind a config switch;
  then the heat cap on cold-house recoveries at high water. Not worth a vacation-only `q0`/`ua` tweak: no single
  value fits day 1 and day 5 (the refits of the earlier analysis). The gate's model is not touched by this (it
  would be a new candidate with its own preregistration).
- **Data-driven guard:** room humidity sensors, then a damp/mould limit computed from indoor humidity instead of
  the fixed 12 degC.
- **Gate exclusion:** write the declared deviation into the preregistration and leave vacation days out of the
  comfort and energy scores (done, [amendment 2026-12-03 (post-vacation plan)](#amendment-2026-12-03-post-vacation-plan)).
- **Retire `comfort_away`:** remove `climate_shadow.entities.away` and `inputs.away` (done, same amendment).
- **Hot water** (step 1 built by the [amendment 2026-12-03 (hot-water switch)](#amendment-2026-12-03-hot-water-switch):
  the optimizer switches the AppDaemon control off at Leave and on at `ready_at`; the rest stays open):
  recommended: move DHW into the optimizer (one writer of the heat pump, ADR-0009; DHW and space
  heating share the compressor; reheat by COP, not price, under ADR-0006, the battery covers price). The
  alternative, retiring AppDaemon `dhw_control.py` and letting the optimizer switch DHW off, needs a new allowlisted
  write anyway (`switch.aquarea_holiday_mode`, main power or a `Heat`-only mode). During an absence: no boost, and a
  sterilization cycle plus a reheat by `ready_at`. DHW costs about 1.5 kWh/day of electricity in an empty week.
- **Load forecast** (built, [amendment 2026-12-03](#amendment-2026-12-03-vacation-load-profile)): an empty-house
  load profile for the battery planner during a vacation.

## Alternatives considered

- **Home Assistant automation** that turns `comfort_away` on at Leave and off a fixed number of hours before
  Return, or that puts the optimizer in `shadow` and the unit in `DHW`: no optimizer change, but the floors keep the
  house at 18 degC or more (or nothing guards it at all) and the fixed lead is either wasteful or late. Rejected by
  the owner (decision 1).
- **An owner-set vacation floor** (for example 16 degC): simple, but the owner wants the model to decide (decision 2).
- **A permanently longer horizon** (48 to 72 h for every decision): covers the return without special cases, but
  plans further than the model is accurate (beyond about 12 h predictions are weak) every hour, for a feature used a
  few weeks a year.

## Amendment 2026-12-03: observer fast restart, telemetry freshness and the hold on telemetry loss

Owner decision 2026-12-03, after the first vacation (the window is in the
[regime log](../components/regime-log.md)). The heat-pump bridge (GoHeishaMon on the unit's CZ-TAW1B module) is being
fixed and is expected to stay up, so the handling below is deliberately simple. Nothing changes the allowlist, the
preregistered scoring, the gates or the refit.

### What happened

| UTC | Event | Consequence |
|---|---|---|
| 11-26 ~08:30 | The bridge stopped publishing (its last changing value, the discharge temperature, at 08:21; its power topics at about 08:29; the outdoor sensor had last changed at 07:55); Home Assistant kept every `sensor.aquarea_*` at its last value | For about 68 h the decisions planned on frozen inputs (outdoor 5 degC, heat 0); only availability was checked |
| 11-29 04:09 | A Home Assistant restart turned the frozen sensors `unknown` | The observer went `no_state`; the mode sensor was unavailable, which ADR-0010 v1 excluded from the hold: the normal fallback tried the safe state every tick, **1223 failed writes** (readback timeout), none landed |
| 12-01 07:39 | Module reboot, telemetry back | The first confirmed write was the safe state (`ready_at - 48 h` had passed, by design); the observer needed 96 unbroken slots, so **24.5 h of safe state** before the first plan (12-02 08:10) |

### 1. Observer fast restart (live decision only)

- New key `climate_shadow.live_min_observer_slots` (8, 1 to 96): the live decision plans once the observer is that
  many slots old after a restart, instead of `WARMUP_SLOTS` (96). The replay, the scoring, the gates and the refit
  keep 96 (the preregistration is frozen).
- **Evidence.** The observer's error dynamics `(I - L H) A` of the live prior have eigenvalues 0.33 and 0.81 per
  slot: an initial slab error shrinks to 20% in 8 slots and to 8% in 12. Replaying 722 restarts (every 1.5 h on
  2026-10-10 to 2026-12-03 live history, the outage excluded) and comparing with the long-running observer: 8 slots
  after a restart the slab differed by 0.033 K (median) and 0.078 K (95th percentile), and the 24 h open-loop
  prediction from that state by at most 0.096 K (0.065 K at the 95th percentile), against a 24 h prediction error
  of about 0.31 K RMSE; at 4 slots the largest difference was 0.23 K, at 12 slots 0.04 K. The long-running
  slab-minus-air ranged from -0.3 to +0.9 K.
- **Slab at restart:** the air temperature (the live prior's slab offset is 0), kept. Initialising it at the
  steady state of the recent heat (`air + Q/k`, Q averaged over the last 2 or 6 h) was no better after heating off
  and worse after heating on (95th percentile slab error 0.14 against 0.09 K at 8 slots): the heat is pulsed and the
  slab is not in steady state. After a long heating-off period, the case of a vacation, the slab is at the air.
- **Record.** `origin` gains `warm_start` (`true` below 96 slots) next to `age_slots`. A warm start is planned on but
  never queued for scoring (`shadow.scorable`). `no_state` now means an observer younger than
  `live_min_observer_slots` (or none).

### 2. Heat-pump telemetry freshness

- New block `climate_shadow.heat_pump_telemetry` (`enabled` true, `max_age_minutes` 30, `entities`); code
  `climate/hp_telemetry.py`. The age at a slot's end is the end minus the newest Home Assistant `last_updated`
  among the entities (Prometheus `hass_last_updated_time_seconds`, fetched with the other live series). Above the
  limit every heat-pump signal of the **decision** is unknown in that slot (scoring, the refit and the day records
  read the data as measured, like the room spike guard). The observer bridges an hour and restarts after a longer
  freeze, so a frozen bridge gives `no_state` instead of a plan on stale values.
- **The entity set is not the homelab alert's.** HA stamps `last_updated` only when a value changes: the four
  water-circuit sensors of the alert (outlet, inlet, flow, outdoor) were all older than 30 min in 281 runs between
  2026-09-15 and the outage while the bridge was healthy (the unit idle; up to 2.4 h, 99th percentile 58 min). The
  bridge's power topics (`sensor.aquarea_heat_power_consumed`, `_heat_power_produced`, `_dhw_power_consumed`) are
  re-stamped about every 5 min even at 0 W. With them added, the freshest age over 2026-09-15 to 2026-12-03 (one-minute
  steps, 106 000 healthy samples) never exceeded 12.2 min (99.9th percentile 5.4 min) and exceeded 30 min only in
  the outage, from 2026-11-26 09:00 UTC (the bridge's last publication about 08:29; the four water-circuit sensors
  alone would have crossed at 08:25, but also hundreds of times before). The homelab alert
  `BatteryOptimizerHeatPumpTelemetryStale` should take the same set (homelab change, open).
- An HA restart re-stamps every entity: it can hide staleness for `max_age_minutes`, never create it (11-29 04:09
  to 04:40). No sample at all (a Prometheus gap) is an unknown age, never stale.
- The decision records `inputs.heat_pump_telemetry` (`age_s` at `t0`, `max_age_s`, `stale`, `stale_slots` of the
  last 48 h); the gauge `battery_optimizer_climate_heat_pump_telemetry_age_seconds` is the age at the last decision.

### 3. Vacation hold on heat-pump telemetry loss

- Inside the hold window `[start, ready_at - lookahead_hours)`, when a room can be read, a missing mode sensor
  (`mode_sensor_unavailable`) is a vacation hold like a plan fallback, not the safe state. While the mode sensor is
  unavailable or the last decision found the telemetry stale (item 2) the hold **writes nothing** but the heartbeat:
  a write could not be read back, and a frozen mode sensor would turn every failed `DHW` write into a safe-state
  attempt. The guard override still applies: a room below the guard forces `Heat+DHW` and is written.
- No usable room reading keeps the normal fallback (the guard cannot be proven). Outside the hold window nothing
  changes (an unavailable mode sensor gets the restart grace, then the safe state).
- `climate_actuator_vacation_fallbacks_total{reason="mode_sensor_unavailable"}` counts the new entries.

## Amendment 2026-12-03 (return target)

**What the first vacation showed.** The first Return was 2026-12-02 22:00 local, which is exactly the end of the
owner's day window (12:00 to 22:00 local; the window is half-open, a slot is in it when its **end** is before 22:00).
The hall-kitchen day minimum (helper, 24.5 degC; the other rooms 21) is held only inside that window. Decision 2
took "the normal schedule's minimum at `end`", and at 22:00 sharp that is the floor (21), so the plan was asked for
21 degC in every room from `ready_at` to Return and never for 24.5 in the hall. The decision records show it: the
`plan_day_kh` of the 11:00, 14:00 and 19:00 UTC decisions (0.54, 2.79 and 0.64 K h) equals, to the digit, the hall's
shortfall against 24.5 in the next day's window slots (1, 13 and 33 slots) that the horizon had just reached, not a
shortfall at the Return. The hall reached 22.9 degC at `ready_at` and about 23.5 at Return, above the 21 that was
asked and 1.0 to 1.6 K below the 24.5 the owner expects on arrival. Nothing alerted: the late-warm-up alert measures
the floor overrides only. A soft penalty that was cheap for a few slots was not the cause (it was 20 kWh-equivalent
per K h, far above the heat it takes); the requirement itself was missing. The heat law of the thermal model
(under-predicting the delivered heat 1.7 times, 6.8 kW observed against 4 kW capped) is a separate model change.

**Decision.** Decision 1 of the owner stands: on return the house is back at the configured temperatures. From the
slot ending at `ready_at` up to and including the slot ending at Return:

1. **The return comfort is the day comfort at either edge of the window.** The per-room minimum is the maximum of
   the normal schedule's minimum at Return and one slot before it (`vacation.return_minimum_at`). A Return inside the
   day window, or exactly at its end (the case above) or its start, holds the day minimum; a later or earlier Return
   holds the floor. The state at Return itself (the slot ending at `end`) carries it, not only the slots before.
2. **A firm, soft target.** The comfort penalty of those slots is multiplied by `return_penalty_factor` (default
   10, `climate_shadow.vacation`, 1 to 1000, applied through a per-slot weight on the comfort slack of the MILP,
   `MpcProblem.penalty_weight`). The target stays a soft constraint (the slack has no upper bound), so the MILP is
   never infeasible, however far the house is from it or however large the factor; a shortfall is essentially never
   optimal while the heat pump can deliver the heat, and when it cannot (model limit, valves shut), the plan heats
   as hard as it can and the shortfall is the model's, visible below. A hard constraint was rejected: it would turn
   an unreachable day minimum (a helper can ask 26 degC from a house at 17) into `infeasible`, i.e. no plan and the
   safe state, in exactly the window where a plan matters most.
3. **The shortfall is visible.** `inputs.vacation.return_minimum_c` (per room, degC; additive to the contract,
   null without a window) and the gauge `battery_optimizer_climate_vacation_return_shortfall_kelvin{room}`:
   `max(0, return minimum - measured room temperature)` in phase `ready`, 0 in every other phase, no sample for a
   room without a usable reading or without a known return comfort (a restart before the first plan). The
   measured room is the thermostat's `current_temperature` read from the entity store, with the actuator's
   plausibility and `room_max_age_s` rules (the rooms are `climate_actuation.entities.rooms`; they are only tracked
   with `climate_actuation.mode` `dry_run` or `live`, as deployed). The homelab late-warm-up alert reads it.

**Solve time** (synthetic house and prior of the tests, the committed solver settings: 7 water levels, three
re-linearisations, 20 s limit; decision times from 08:00 to 20:00 local, a hall day minimum of 24.5 degC, factor 1
and 10 side by side). At the default configuration's longest horizon, 56 h: one MILP solve at most 4.0 s (factor 10;
3.5 s at factor 1) and the whole decision at most 5.8 s, every solve `optimal`; at 50 h at most 2.2 s and 3.4 s. The
factor moves neither the solve count nor the times beyond the run-to-run noise. Raising `lookahead_hours` beyond 50
reaches the 72 h horizon, where the same house shows one case of 14.9 s at factor 1 and one that hit the 20 s limit
at factor 10 (a plan is still returned, status `time_limit`): the default stays at 48, and the live
`solve_duration_seconds` histogram is still the check on real data. (The timings were taken on a shared
workstation, so they are upper-bound-ish and noisy; the 72 h numbers are the least stable.)

**Open.** The model's own error (the warm-up predicted 1 to 2 K too slow) is not addressed here: a firm target makes
the plan heat as hard as the model thinks it can, and the model's heat law is being recalibrated separately.

## Amendment 2026-12-03 (post-vacation plan)

Owner decision 2026-12-03, after the analysis of the first vacation ([data](#data-from-the-first-vacation)). It
records the approved order of work and the release policy for models; the phases are agreed directions, not built,
except phase A.

### Phases

- **Phase A: doc corrections, gate exclusion, retire `comfort_away` (this change).** The telemetry hang is dated
  2026-11-26 about 08:21 to 08:30 UTC (the last updates of its topics), not 07:55. Vacation days (the local days
  from the Leave day to the Return day inclusive of every recorded window) are left out of the gate's scores:
  declared deviation 2 of the [preregistration](../planning/climate-preregistration-2026-27.md#6-declared-deviations-after-go-live),
  implemented in `shadow_gates` and read from `climate_vacations`. `climate_shadow.entities.away` and the
  decision's `inputs.away` are removed; the ClimatePlan v1 field `inputs.away` stays, deprecated and always `null`,
  because the [contract](../climate-plan-contract.md) never removes a v1 field.
- **Phase B: recovery check** (built, [amendment](#amendment-2026-12-03-recovery-check)). At every decision during an absence, simulate the fastest warm-up (maximum
  heating) from the current state. Latest start = `ready_at` - fastest warm-up x 1.5; slack = latest start - now.
  Extend the horizon, up to 72 h, to cover `ready_at` when the warm-up would not fit in the 48 h look-ahead.
  Metric `battery_optimizer_climate_vacation_recovery_slack_hours` and a homelab alert when the slack is below 6 h.
- **Phase C: a new thermal model for vacation planning.** A third, slow walls node (air-walls-outdoor plus a
  direct air-outdoor path); measured internal gains (the servers circuit and the base load) and solar instead of
  the constant `q0`; the heat capacity from the unit's datasheet capacity table with one fitted scale, biased low;
  the observer state persisted across restarts and propagated over gaps. Fitted jointly on the six absences'
  coasting, the 12-01 and 12-02 warm-ups and the live days. Behind a config switch, on for vacations; normal days
  and the preregistered gate keep the current model.
- **Phase D: hot water and the load forecast.** The optimizer turns the AppDaemon hot-water switch off at Leave and
  on at `ready_at`; an empty-house load profile for the battery planner during a vacation. Optional, later: a
  lowered tank target or holiday mode with sterilization and a reheat by `ready_at` (needs a new allowlisted write
  and an owner sterilization policy); full DHW in the optimizer (its own ADR); a humidity-based guard once the
  sensors exist.

### Release policy (owner, 2026-12-03)

No shadow runs or waiting periods for new models. A new model ships behind a config switch and is used in
production at the next real event (a vacation). Offline checks on existing data are pre-release sanity checks that
catch a clearly broken model, not a bar for perfection. After each event the follow-up analysis
(`hack/climate_vacation_followup.py`) drives the next fix release. The safety nets are the 12 degC guard, the
recovery-slack alert, the late-warm-up alert, the 2 h margin and the config switch as the rollback.

## Amendment 2026-12-03 (vacation load profile)

**Problem.** The battery planner's load forecast is the trailing 28-day same-slot mean of the whole-house gross
load. In the first vacation's away phase it forecast 18.5 kWh a day against 12.1 measured (+6.4, per-slot MAE
353 W), because the days it averages are occupied. The empty house keeps an always-on floor of about 420 W (78 %
of the occupied non-heat-pump load), which rose by about 150 W in early October 2026, so the earlier absences
describe a different house ([data](../components/battery-load-forecast.md#vacation-load-profile-2026-12-03)).

**Decision.** Inside a valid vacation window (the same Leave and Return read as the climate side, a rejected
window does not count, the last window is held while the helpers are unavailable) the battery planner's load
forecast of every slot that starts in `[Leave, ready_at - warmup_hours)` (`planning.vacation_load.warmup_hours`,
36) is an empty-house profile: the median by local hour of day of the gross load over the away slots of the recorded
windows (`climate_vacations`, at most 180 days old, at least 2 days of data), else the 10th percentile by hour of
the trailing history. The warm-up (from `ready_at - 36 h` to the Return) and the days after it keep the normal
forecast, so the heat pump's own history still carries its warm-up and nothing is blended. Switch
`planning.vacation_load.enabled` (default on). The plan records say which profile was used
(`forecast_meta.vacation_load`, `/status`, three gauges).

**Boundaries.** Read-only and planning-only: no new write, the allowlist is unchanged. The battery side reads the
owner's window and its own measured history, never the climate plan (ADR-0006): the warm-up boundary is a
constant, not the plan's `recovery_start`. The profile is the whole-house load, heat pump included, because the
service has no separate heat-pump history and an empty house's standby and hot water (about 2 kWh a day) are real
load.

**Check** (offline replay of the first vacation, `hack/vacation_load_profile.py`): forecast
10.7 kWh a day against 12.1 measured, MAE 117 W (353 W before), bias -58 W (+268 W); a day-ahead battery replay
of its eight days: meter cost -2.1 %. Not a release gate: the profile is used at the next vacation and judged on
its own plan records.

**Open.** The warm-up's heat is under-forecast (no exported plan electricity); a changed always-on load makes an
old recorded profile wrong (`max_age_days`). The empty days after the Return that the 28-day window held are now
left out of the normal forecast's history ([amendment below](#amendment-2026-12-03-forecast-history-leaves-the-vacation-days)).

## Amendment 2026-12-03 (hot-water switch)

Owner decision 2026-12-03, step 1 of the hot-water direction of
[After the first vacation](#after-the-first-vacation). During the first vacation the owner switched the AppDaemon
hot-water control off by hand (`input_boolean.appdaemon_dhw_enable`): with it off no forced hot-water cycles run and
the heat pump keeps the tank on its own control, about 1.5 kWh of electricity a day in an empty house. The
optimizer now does it.

**Decision.** The climate actuator writes that one helper, edge-triggered:

1. **Leave.** At the first tick inside `[start, ready_at)` of a window whose `start` it has not handled, a switch
   that reads `on` is written `off`. One that already reads `off` is the owner's choice: left alone, logged
   (`already_off`), and never written `on` later.
2. **`ready_at`.** If, and only if, the optimizer switched it off, it is written `on` at `ready_at`, which makes the
   control register that day's cycles again (a cycle due in the current hour is forced at once; the tank is
   otherwise on the heat pump's own control) before the Return. A new Return (or `ready_at`) with an unchanged `start`
   is **not** a cancel: the switch stays off and is written `on` at the new `ready_at`, however far the trip is
   extended. A cancel, a rejected window (Return before Leave, one helper unknown while the owner edits) or a start
   moved into the future writes `on` only after it has lasted `debounce_minutes` (default 30; `window_cleared`,
   `window_changed`); the window valid again with the same `start` within that time writes nothing and the
   optimizer keeps the switch. After the `on` was written, a valid window with a new `start` is a new Leave edge
   (off again, owned again); the same `start` is not (the switch stays on). A due switch-on (`ready_at` passed) is
   never debounced, also when a failed write is retried after the window ended. Unavailable helpers keep the last
   window as before, so a restarting Home Assistant does not switch it back on.
3. **The owner wins.** A switch read `on` while the optimizer holds it off is the owner's toggle: the optimizer lets
   go and writes nothing more (`owner_override`). Nothing is written every tick, so a manual toggle sticks.
4. **Remembered.** `service/v1/state/climate_dhw_switch.json` records that the optimizer holds it off, and, before
   the write, that an off write is under way. A restart mid-vacation therefore neither writes `off` again nor
   forgets the `on`, and a write of unknown outcome is settled by what the helper reads next.
5. **Same guards as every actuator write.** Only with `climate_actuation.mode: live`, the owner's select `live`,
   the legacy toggle off, a synced session and outside the restart grace. With the select not `live` nothing is
   written and the gauge `climate_vacation_dhw_switch_intended{state}` shows the intent; `dry_run` records the
   intended write and sends nothing. A failed write (one attempt per tick, confirmed on the helper's own state)
   is counted in `climate_vacation_dhw_switch_writes_total{action,result}`, retried no sooner than 5 min later and
   stays owed until it lands; every write is a `climate_actuation_write` record with role `dhw_switch`.

**Allowlist (the one widening).** `input_boolean.turn_on`/`turn_off` on the one configured helper, no
`service_data`, only with `climate_shadow.vacation.dhw_switch.enabled` (config `dhw_switch: {enabled, entity}`;
default off in code, on in the committed file) and `climate_actuation.mode: live`. The kill switch, the legacy
toggle, the owner's select and every other `input_boolean` stay refused, and the config rejects any of them as the
entity. It does not touch the heat pump's DHW (the force-DHW switch, the tank target, sterilization): those stay
with AppDaemon. The write path stays one writer per entity: AppDaemon only reads the helper (its own cycles stop
and start on its changes).

**Not done.** No hot-water boost or sterilization planning; DHW still belongs to `dhw_control.py` outside the
absence. A sterilization cycle before the Return, the heat pump's own control while the helper is off, and moving DHW
into the optimizer remain the open directions above.

## Amendment 2026-12-03 (recovery check)

Owner decision 2026-12-03 (the first item of [After the first vacation](#after-the-first-vacation), now built;
`climate/recovery.py`). Nothing changes the allowlist, the scoring, the gates or the refit.

1. **Fastest warm-up.** Every decision inside `[start, ready_at)` with an observer state simulates, from that state,
   heating in every non-DHW slot at the plan's highest water level (the software curve plus the largest offset,
   clamped to the machine range), the valve cap on the setpoints the plan reads (measured) with the run logic, the
   decision's forecast outdoor temperature (its last value held beyond it) and the last day's sun, calendar and DHW
   mask repeated. `t_fast` is the time until every room is within 0.05 K of its return comfort (the
   [return-target amendment](#amendment-2026-12-03-return-target)), simulated up to a week. The check reads the
   plan's own decision inputs (model, state, series) through one function (`shadow._planning_inputs`): while the
   three-node model of [ADR-0011](0011-three-node-thermal-model-for-vacation-planning.md) plans, the check simulates
   it, with its observer state and gain columns; otherwise the current two-state model.
2. **Slack.** `latest_start = ready_at - recovery_factor x t_fast` (`climate_shadow.vacation.recovery_factor`, 1.5,
   1 to 5) and `slack = latest_start - now`. A warm-up that does not finish within the week is **unreachable**:
   slack `-inf` (it never fits). Without an observer state there is no check (no slack), never a comfortable value.
3. **Horizon.** While `ready_at` is beyond `lookahead_hours` and `latest_start` falls before `ready_at -
   lookahead_hours` (the look-ahead would begin too late), the horizon is extended to `end + 6 h`, at most
   `recovery_max_horizon_hours` (72, 24 to 72), as long as that covers `ready_at`. The live grid is fetched to that
   cap while away (`shadow.data_hours`).
4. **Cap reached: the warm-up is due now.** When no horizon up to the cap covers `ready_at` and `slack <= 0`, the
   plan's comfort minimum reads the return comfort (and its `return_penalty_factor` weight) from the decision on,
   as if `ready_at` were now, with the terminal term on; the phase, `recovery_start` and the actuator keep the real
   window. The plan then heats towards the return comfort at once and is re-checked every hour, so it heats while
   the slack stays at or below zero and coasts again once the warmer house brings it back above. Simplest correct
   mechanism: no new MILP term, the same soft target (never infeasible). An unreachable target (for example a
   thermostat setpoint below it, which shuts the valves) means holding the return comfort as far as the valves let
   the plan, extra kWh rather than a cold return, and the alert below.
5. **Visible.** `inputs.vacation.recovery_check` (`t_fast_hours`, `latest_start`, `slack_hours`, `margin_hours`,
   `reachable`, `factor`, `horizon_extended`, `warmup_due_now`; additive to the contract, `null` without a check)
   and two gauges from the latest decision, a sample only in phases `away` and `recovery` and only with a check,
   `-Inf` unreachable: `battery_optimizer_climate_vacation_recovery_slack_hours` (`latest_start - now`, the
   planning quantity) and `battery_optimizer_climate_vacation_recovery_margin_hours` (`(ready_at - now) - t_fast`,
   factor 1: negative when even full heating from now arrives late).
6. **Alert on the margin, not the slack** (coordinator decision of the same day, after the replay below). The
   plan starts its warm-up near `ready_at - t_fast` by its own model, where the slack is already about
   `-0.5 t_fast`: a slack alert (first built as `slack < 6` for 30 min) fired 11 to 12 h before every normal
   warm-up. The factor belongs to the planning decision (extension, warm-up due now); the homelab alerts on
   `margin < 0` for 15 min (`BatteryOptimizerClimateVacationRecoveryLate`).

**Replay of the first vacation** (the 188 hourly decisions from 2026-11-24 23:00 UTC to `ready_at` on the measured
house, the telemetry gap bridged as above, each hour's recorded forecast, helper levels and parameters, the live
observer age of 8 slots). Both planning models, since the check simulates the one that plans:

- **Three-node model** (ADR-0011, prior `b6c4c9af2de4`, the vacation default;
  `hack/climate_vacation_followup.py recovery --model air_slab_walls --walls-prior <id>`): it planned all 182 decisions with a state. `t_fast` grew from
  4.3 h at Leave to 9 to 12 h on days 3 to 5 and 12 to 16 h from 11-30; the slack was 181 h at Leave, 27 h at `ready_at
  - 48 h`, below 6 h from 12-01 15:00 UTC and about 0 (-0.1 h) at 12-02 03:00 UTC. **No extension and no warm-up due
  now**; the look-ahead plans start the warm-up at 12-02 02:00 to 03:30 UTC and reach every return comfort at
  `ready_at` (24.2/24.5/24.7 degC), so the plan's start and `latest_start` nearly coincide. A slack alert below 6 h
  would have fired from about 12-01 15:30 UTC, some 11 h before that start (hence item 6).
- **Two-state model** (`vacation.model: air_slab`, `hack/climate_vacation_followup.py recovery`): `t_fast` 4.5 h at
  Leave, 13 to 20 h on days 2 to 4, 24 to 28 h from 11-29 (it warms up slowly, above); 1.5 `t_fast` stayed below 48 h,
  so again no extension and nothing due now. The slack crossed 6 h at 11-30 21:00 UTC and 0 at 12-01 01:00 UTC while
  its plans start at 12-01 09:45 UTC, about 8 h after `latest_start`.

**Margin** (`hack/climate_vacation_followup.py recovery --model air_slab_walls --walls-prior <id>`, and the default
two-state run): three-node 184 h at Leave, 34 h at `ready_at - 48 h`, at least 20 h in every decision anchored on the
coasting house (to 12-01 07:00 UTC), two-state 184, 24 and at least 9 h. Along a plan that reaches the return comfort
at `ready_at` the margin cannot turn negative before it (full heating is at least as fast as the plan's), so the
margin alert stays silent through a planned warm-up. On the house's real trajectory, heated by the safe state at
26 degC from 12-01 07:39 and not by such a plan, the margin fell below 0 at 12-02 08:00 UTC with the three-node model
(0.25 h at 07:00, then -6.75 to -8 h: the hall's day minimum no longer reachable by `ready_at`) and at 12-02 03:00 UTC
with the two-state model (to -12 h): the margin alert would have fired about 11 h (three-node) before `ready_at`, a
true positive, since the real hall was 1.6 K short at Return. The 48 h look-ahead was enough for this one-week trip in
late autumn, as expected.

**Solve time** (real data, the committed solver settings, a shared workstation under load, so upper-bound-ish). The
replays above (24 h, and 49 to 56 h in the look-ahead): one MILP solve at most 5.1 s with the three-node model (15.6 s
with the two-state one, at 56 h), every solve `optimal`. To exercise the extension the replays were run from 11-29
15:00 UTC with a larger factor: with the three-node model and `recovery_factor` 5 (`t_fast` 10 to 15 h) the horizon is
extended from 11-29 19:00 UTC (`ready_at - 72 h`) in 23 decisions, eight of them at the full **72 h**: one MILP solve at
most 9.1 s, a decision at most 12.1 s; with the two-state model and factor 3, nine at 72 h: at most 1.3 s and 5.4 s.
All under the 20 s limit; the live `solve_duration_seconds` histogram stays the check.

**Decided: the plan keeps aiming at `ready_at`.** Inside the look-ahead the plan starts when its model says, later
than `latest_start` by design, so the slack can stay negative through a warm-up the model expects to finish in time.
Making the plan reach the return comfort `(factor - 1) t_fast` early was considered and rejected (coordinator,
2026-12-03): the 2 h ready margin before Return already exists, and the margin alert covers a warm-up that can no
longer make it.

## Amendment 2026-12-03 (refit leaves the vacation days out)

**Problem.** The weekly `ua`/`q0` re-estimation of the current two-state model paused while a vacation
overlapped its 28-day window, so after the first vacation (Leave 2026-11-25, Return 2026-12-02) the parameters
would have stayed until about 2026-12-30, four weeks of a changing season on a frozen fit.

**Decision.** The refit runs on schedule and takes the days of its window except the vacation days
(`shadow.refit(skip_days=...)`, `shadow_gates.vacation_days(..., settle_days=...)` over the recorded
`climate_vacations` windows, the same helper the gate uses):

- the local days from the Leave day to the Return day inclusive (the same days as the gate, declared deviation 2);
- plus `climate_shadow.vacation.refit_settle_days` (default 1) local days after the Return day. The refit is
  air-only with the slab projected out of every 48 h segment, so the warm-up's stored heat does not need a
  margin, but the day after the Return is the first occupied day of a house that was just brought to the hall's
  day minimum and whose slow walls (ADR-0011) are still releasing the warm-up's heat: not a normal day. One day,
  not more: the days after it are the ordinary occupied days the refit is for. (The Return day itself, which ends
  at the Return, already holds the warm-up.)

A cancelled or changed window counts to its effective end. **Minimum-data guard:** when the exclusion leaves fewer
than `climate_shadow.vacation.refit_min_days` (10) valid days in the window the last refit stays, nothing is
written, `/status` `climate_shadow.refit_paused` reads `vacation_too_few_days` (log line once) and the check is
repeated at the next decision. A window that is thin without a vacation is not the guard's business (the refit
behaves as before). The refit record carries `window.days` and `window.vacation_days_excluded`.

**Preregistration.** The weekly re-estimation is part of the model under test (section 2): declared deviation 3
in [the preregistration](../planning/climate-preregistration-2026-27.md#6-declared-deviations-after-go-live).
The gate's model, thresholds and scoring are unchanged.

**Offline check** (the cached live window 2026-10-20 to 2026-12-03, the data path of
`climate_vacation_followup.py`, refit at 2026-12-03 on the 28 days before it; prior `ua` 0.079, `q0` 0.315, live
refit of 2026-11-26 0.074 and 0.378): with the 8 vacation days in the window the fit gives `ua` 0.043 and `q0`
0.020 (the occupancy-gain bias this amendment removes; the telemetry-gap days make it worse), with them out (20
valid days) `ua` 0.129 and `q0` 0.894. Refits on clean windows in the same data move a lot as well (`ua` 0.057 to
0.092, `q0` 0.24 to 0.48), so the refit is noisy at this window length; the first refit after the deploy is
expected to shift the parameters visibly, and the settling day could not be checked (the data ends on the first
day after the Return). Both are read at the next vacation follow-up (every refit is a `climate_models` record).

## Amendment 2026-12-03 (refit guard)

**What was asked.** The first refit with the vacation days out gave `ua` 0.129 and `q0` 0.894 against 0.057 to
0.092 and 0.24 to 0.48 on clean 28-day windows of the same data. Checked offline on the cached live window:

1. **The window is clean.** The 20 days are 2026-11-05 to 2026-11-24, all complete and in a heating month; no
   2026-12-03, no partial, post-gap or warm-up day (11-25 to 12-02 are the vacation days, the Return day and the
   settling day are out).
2. **No segment crosses the exclusion.** The fit's 48 h segments live inside one window of two local days of the
   training mask and start where the slot before has a measured air temperature, so none spans excluded days
   (14 segments, 11 to 48 h).
3. **The exclusion code is not the cause.** The same days as a plain window with no exclusion logic (the refit at
   2026-11-25 on 20 days, 11-05 to 11-24) give the identical `ua` 0.1289, `q0` 0.8938.
4. **The cause is the model.** `ua` and `q0` trade off along a nearly flat valley: on these days the simulation
   RMSE of the air is 0.2384 K at (0.129, 0.894), 0.2500 K at the prior (0.079, 0.315), 0.2541 K at the live
   parameters (0.074, 0.378), 0.2499 K at (0.100, 0.500). A 4.6 % better fit moves `ua` +73 % and `q0` +136 % along
   the valley (the equilibrium offset `q0/ua` goes from 5 to 6.9 K). The window is mild days (outdoor 8 to 16 degC)
   with the heat three times higher after the optimizer took over on 11-18, so little constrains the pair. The
   28-day windows that gave the calmer values also held the days before. It is a poorly
   identified window, not a defect of the code, and it would have been applied to normal-day comfort control and
   to the gated model.

**Decision.** The refit has plausibility bounds (`climate/refit_guard.py`, `climate_shadow.refit_guard`, on by
default): a candidate whose `ua` or `q0` is more than `max_change` (0.5) from the last accepted refit (the prior
while there is none; the scale is at least half the prior's value), or more than `max_prior_deviation` (1.0)
from the season prior, is **rejected**. The last parameters stay, a record goes to `climate_refit_rejections`
(day, reasons, candidate, window, the hash that stays), `/status` `climate_shadow.refit_rejected` shows it, the
counter `climate_shadow_refits_total{result="rejected"}` counts it, and the candidate is retried once a day (the
data changes daily; a restart repeats at most one record). With no model yet the prior stands in, `refitted:
false` and `guard_rejected` in its record. On the cached data the bounds reject this candidate (+73 %, +136 %
and +183 % from the prior) and accept every clean-window refit (from -37 % to +27 % of the live
parameters). The valley is not removed, only fenced: if the bounds reject for weeks the parameters stay at the last
accepted refit and the rejections say how far the data wants to go; read at the next vacation follow-up.

## Amendment 2026-12-03 (forecast history leaves the vacation days)

**Problem.** The battery planner's normal forecast is the trailing 28-day same-slot mean. After the Return it still
held the empty-house days, so an occupied day was forecast about 2 kWh low for up to four weeks (the open item of
the vacation load profile).

**Decision.** The history that forecast reads leaves the recorded vacation days out: the local days from the Leave
day to the Return day inclusive of every window in `climate_vacations` (the helper of the gate and the climate
refit), `planning.vacation_load.history_settle_days` more after the Return (default 0). The days still feed the
empty-house profile. Guard: with fewer than `history_min_days` (14) days left that are at least half usable, the
unfiltered history is used; the plan record (`forecast_meta.vacation_history`), `/status` and a gauge say which.
Switch `planning.vacation_load.exclude_history` (default on). Read-only and planning-only: no write, the allowlist
is unchanged; the battery side still reads the owner's window and its own history, never the climate plan.

**Check** (offline, `hack/vacation_load_profile.py --after-days`): on the 14 days after the Return of three past
absences the under-forecast fell from 5.3, 5.1 and 2.8 kWh a day to 3.7, 2.9 and 0.2; on the first vacation's one
day with data (0.67 day) from 7.3 to 6.2 kWh over its slots. One or two extra settling days did not help,
so the default is 0 ([battery-load-forecast](../components/battery-load-forecast.md#history-leaves-the-vacation-days-2026-12-03)).

## Amendment 2026-12-10 (held-out check)

**What was asked.** The refit guard of 2026-12-03 rejected every candidate from 2026-12-04 on (`ua` 0.19 to 0.21,
`q0` 1.5 to 1.75 against the kept 0.074 and 0.378) while the scored 24 h prediction ran +1.2 K warm. The
amendment said to read such a run at the next follow-up; the owner asked for a fix instead (2026-12-10). Checked
offline on the live window 2026-10-25 to 2026-12-10 (prior `2311c010392f`, heat-driven open-loop prediction with
the measured heat and outdoor, the gate's basis, origins every hour whose observer is 96 slots old):

1. **The kept parameters are wrong for the plant since the vacation.** On 12-04 to 12-09 their bias and RMSE are
   +0.34/0.42 K at 6 h, +0.65/0.70 K at 12 h, +1.23/1.25 K at 24 h; the 12-10 candidate's are -0.02/0.30,
   -0.03/0.35 and -0.08/0.28. On 11-10 to 11-24, before the vacation, the candidate is no worse at 24 h
   (-0.08/0.35 against +0.08/0.41).
2. **Out of sample.** A refit without 12-04 to 12-09 (13 days, `ua` 0.129, `q0` 0.914, the valley candidate of
   12-03) predicts those days at +0.63/0.67 K at 24 h, half the kept parameters' error.
3. **The outdoor series is not the cause.** With the archived forecast (plus its November offset to the sensor)
   as the outdoor input, the kept parameters still run +1.11 K at 24 h on 12-04 to 12-09.

**Decision.** A candidate the bounds reject gets a **held-out check** (`climate_shadow.refit_guard.holdout_days`,
`min_holdout_gain`, `min_holdout_origins`; 7, 0.2 and 48 in `config/service.yaml`, off at 0;
`shadow.holdout_check`): the last `holdout_days` valid days of the refit window (vacation days stay out) are
left out, the rest is refitted, and that fit and the kept parameters (the prior while there is no refit) predict
the held-out days from every hourly origin, the 6, 12 and 24 h errors pooled into one RMSE. If the fit is at
least `min_holdout_gain` better on at least `min_holdout_origins` origins, the full-window candidate is accepted:
its record carries `guard_holdout` (the bounds' reasons and the check), the counter counts
`result="holdout_accepted"` as well as `refitted`, and the bounds then measure from it. Otherwise the rejection
stands and its record carries the check (`holdout`). A move along the flat valley predicts unseen days no better
than the kept parameters; a real change of the plant does.

**Replay** (7 days, 0.2, 48; the kept parameters as above): 12-03 gain -0.18 (91 origins: the valley
candidate of the 12-03 amendment stays rejected), 12-04 -0.19, 12-06 +0.09 (rejected), 12-08 +0.47 (105 origins,
accepted), 12-10 +0.33 (130 origins). With 5 days 12-06 would have passed (+0.45); with 10 days no day would
(the held-out days then reach back before the vacation). The check costs one more refit and two observer runs,
on rejected days only (at most once a day). Rollback: `holdout_days: 0`.

## Amendment 2026-12-14 (held-out check ships what it tested)

**What was found.** The first override (12-10, model `d0d894424bae7e92`) shipped the full-window fit (`ua`
0.194, `q0` 1.59), not the fit the check had scored (0.145, 1.10), and the bounds then measure from the
shipped one. Its 24 h bias fell from +1.2 K to +0.15 K, but its planned heat-pump electricity ran 20 to 100 %
above the measured on 12-10 to 12-13. Offline replay of the 12-10 refit on the live window (prior
`2311c010392f`, vacation days out, the check's pooled 6/12/24 h open-loop air RMSE), scored on the 7 held-out
days and on 12-11 to 12-13, which no fit had seen:

| Fit | `ua` | `q0` | `q0/ua` (K) | Held-out days | 12-11 to 12-13 |
|---|---|---|---|---|---|
| kept | 0.074 | 0.378 | 5.1 | 0.85 | 0.70 |
| full window, as shipped | 0.194 | 1.585 | 8.2 | (fitted on them) | 0.59 |
| held-out fit, as tested | 0.145 | 1.102 | 7.6 | (scored, gain 0.46) | 0.40 |
| `ua` held at the kept value, `q0` refitted without the held-out days | 0.074 | 0.277 | 3.7 | 0.75 | 0.61 |

(The replay's own fits differ a little from the live ones, `ua` 0.122 and 0.185, from the outdoor fill and the
window start; the ranking is the same.) The tested fit predicted the unseen days a third better than the
shipped one. The joint `ua`/`q0` move was real: it beat the fit that moves the gains alone by 35 %.

**Decision** (`climate_shadow.refit_guard`, on by default):

1. **`ship_tested`**: an override ships the parameters the check scored. The record keeps the full-window fit
   (`guard_holdout.full_window_params`) and says what shipped (`shipped`: `tested` or `full_window`).
2. **`hold_ua_check`, `joint_margin` 0.1**: the check also refits the other re-estimated parameters with `ua`
   held at the kept value and scores that fit on the same days (`held_ua`, `gain_over_held_ua`). The joint
   fit ships only when it passes `min_holdout_gain` against the kept parameters and beats the `ua`-held fit
   by `joint_margin`; otherwise the `ua`-held fit ships when it passes `min_holdout_gain`; otherwise the
   rejection stands. `guard_holdout.choice` is `joint` or `held_ua`. A slide along the flat valley that
   explains the days no better than a change of the free heat alone is not shipped.
3. **`max_override_deviation` 4.0**: no override ships a parameter more than 400 % from the prior (5 times it);
   the bounds measure from the last accepted refit, so a run of overrides had no ceiling. The tested 12-10 fit
   passes (`q0` +249 %); the shipped one would not (+403 %). A cap of 2 (3 times the prior, the first proposal)
   would have rejected the best fit, so the cap is a net for a clearly broken fit only.
4. **Free rise** `q0/ua`: how many K the internal gains alone hold the house above outdoor, the one figure
   the valley moves (prior 4.0 K). On every `climate_models` record (`free_rise_k`) and as gauges
   `climate_shadow_model_free_rise_kelvin` and `climate_shadow_model_parameter{name}` (the `ua` and `q0` in
   force).

The check costs one more fit and one more observer run, on rejected days only. Rollback: `ship_tested: false`,
`hold_ua_check: false`, `max_override_deviation: 0`. The model in force (12-10) is not refitted by this change;
the next weekly refit (12-17) is the first to go through it.

## Amendment 2026-12-17 (a way back toward the prior)

**Found.** The weekly refit of 2026-12-17 was rejected and the 12-10 model stayed in force (`ua` 0.194, `q0` 1.585,
free rise 8.2 K), although `q0` is +403 % from the prior, past the cap the 12-14 amendment added after it. The held-out
check on the 7 days up to 12-16 (103 origins):

| Parameters | `ua` | `q0` | Free rise (K) | Gain over the kept parameters |
|---|---|---|---|---|
| kept (12-10) | 0.194 | 1.585 | 8.2 | - |
| held-out fit, as tested | 0.143 | 0.725 | 5.1 | 15.8 % (9.9 % over the `ua`-held fit) |
| `ua` held, `q0` refitted | 0.194 | 1.424 | 7.3 | 6.6 % |

The bounds and the gains (20 %, and 10 % over the `ua`-held fit) are symmetric: they protect parameters an override
moved far out against the fit that undoes it.

**Decision** (`climate_shadow.refit_guard.return_gain` 0.05, on by default): a fit of the held-out check that is
**nearer the prior** than the kept parameters (no re-estimated parameter further from it, at least one nearer) needs
only this gain, in place of `min_holdout_gain` and of `joint_margin`. It must still predict the unseen days better,
on at least `min_holdout_origins` origins, and the outer cap stands. A fit away from the prior, or nearer in one
parameter and further in the other (a slide along the `ua`/`q0` valley), is judged as before.

The recorded 12-17 check then ships the tested fit; the rejected refits before 12-10 have no held-out record and are
not affected. In the five-day replay the fit adds accuracy (24 h RMSE on measured weather 0.39 to 0.32 K), not
savings. Rollback: `return_gain: 0`.

## Amendment 2027-01-02 (a stop while away)

**Found.** In the second vacation (Leave 2026-12-23, Return 2027-01-01) the redeploys of 2026-12-29 heated the empty
house. A stop always wrote the safe state (`Heat+DHW`), vacation or not. The new process went straight into the
vacation hold, but had to keep the unit on for the 30 min minimum, and the next plan started from a running unit and
heated one slot itself. Four restarts that morning left the unit in `Heat+DHW` for about an hour in total; it was the
only space heating of the absence before the warm-up.

**Decision** (`climate_shadow.vacation.hold_at_shutdown`, on by default): a stop inside the hold window
`[start, ready_at - lookahead_hours)` **writes nothing** and leaves the unit as it is. It is recorded as vacation hold
`shutdown`, not as a fallback.

- A room below the guard, or no readable room, still gets the safe state.
- From `ready_at - lookahead_hours` on a stop writes the safe state as before, like every other fallback there.
- If no new process takes over, the homelab `climate_optimizer_watchdog` writes the safe state once the heartbeat is
  10 min old: a service that stays down still cannot leave the house without heating.

Rollback: `hold_at_shutdown: false`.
