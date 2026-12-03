# ADR-0011: Three-node thermal model for vacation planning

- **Status:** **Accepted 2026-12-03** (owner's post-vacation plan, phase C). Built; on for vacations from the
  release that carries it (`climate_shadow.vacation.model: air_slab_walls`, the prior id in the homelab override).
- **Date:** 2026-12-03
- **Decision owners:** Homelab maintainers (owner's release policy of 2026-12-03 below)
- **Extends:** [ADR-0010](0010-vacation-mode.md) (vacation mode), the "Empty-house model" direction of its
  [After the first vacation](0010-vacation-mode.md#after-the-first-vacation).
- **Implementation:** `climate/walls.py` (model, datasheet heat law, observer, internal gains, prior file),
  `climate/shadow.py` (`planning_model`, `VacationModel`, `decide(vacation_model=)`), `service/climate_shadow.py`
  (the observer every decision, its state file, the gain series), `climate/vacation.py` and `service/config.py`
  (`climate_shadow.vacation.model`, `walls_prior`), `climate/plan_export.py` and `docs/schemas/climate-plan-v1.json`
  (`inputs.vacation.planning_model`). Fit and checks: `hack/vacation_thermal_fit.py` (private outputs under
  `<data_dir>/analysis/v1/vacation-thermal-model/`, the prior under `analysis/v1/climate-walls/priors/<id>/`).

## Context

The two-state model (air and slab, [thermal-model](../components/thermal-model.md)) plans every decision. The first
vacation and six past absences showed what it gets wrong for an empty house ([ADR-0010](0010-vacation-mode.md#data-from-the-first-vacation)):

- **Coasting:** too warm on days 1 to 2 and too cold after about 4 (open loop -2.7 K at 120 h on the first
  vacation); the empty house stays 7 to 13 K above outdoor where the model settles about 4 K above. A free refit of
  the two states fits the coasting but puts its capacity in a slow node and never completes a warm-up.
- **Warm-ups:** too slow even with the right heat (-0.6 K at `ready_at` on 2026-12-02; the safe-state warm-up of
  2026-12-01 took the room mean from 19.3 to 21 degC in 7.25 h where the model needed about 30 h).
- **Heat cap:** 4.0 kW in the law, 6.4 to 6.8 kW delivered in past warm-ups; weakly identified above 10 K of
  water minus slab.

**Owner's release policy (2026-12-03, binding).** No shadow runs or waiting periods. The new model ships behind a
config switch, **on for vacations**, and is used at the next vacation; failures there drive the next fix release.
Offline checks on existing data catch a clearly broken model. Release blocker only if the new model is worse than
the current one on the vacation data (coasting and warm-ups) or cannot complete a warm-up in planning; other misses
are recorded below. Normal days and the preregistered gate keep the current model untouched.

## Decision

### 1. Structure

Three nodes, 15-minute exact discretisation (`climate/walls.py`):

```
C_a dT_a/dt = k (T_s - T_a) + k_ae (T_e - T_a) + ua_a (T_out - T_a)
              + g_el P_el + q_c + g_s S + occ (q_occ + sum_i g_i D_i)
C_s dT_s/dt = Q - k (T_s - T_a)
C_e dT_e/dt = k_ae (T_a - T_e) + ua_e (T_out - T_e)
```

- **Walls** `T_e`: a slow node coupled to the air (`k_ae`) and to outdoor (`ua_e`); `ua_a` is the direct air path.
- **Measured internal gains** `P_el`: the whole-house gross load (grid power, plus the battery's discharge minus its
  charge from its AC counters, zero before commissioning) minus the heat-pump branch meter (channel 2), per slot, a
  hole of up to 4 h held. Over the horizon: the median by local hour of the trailing 7 days with the same occupancy;
  an empty slot without a day of empty history takes the fit's empty-house median (0.26 kW before the battery,
  0.42 kW on the first vacation). `g_el` is held at 1 (every kWh of non-heat-pump electricity ends as heat indoors).
- **Remainder and sun:** `q_c` (constant) and `g_s` (the clear-sky proxy; **no radiation or PV series exists**)
  are fitted, both bounded at 0 from below.
- **Occupancy:** `occ` is 0 inside a vacation window (recorded windows and the current one) and 1 otherwise; the
  occupied constant `q_occ` and the weekday/weekend diurnal gains `g_i` (24 h and 12 h harmonics, as the live prior)
  only apply to an occupied house.
- **Heat law:** `Q = valve(T_air) clip(h_e (T_water - T_s), 0, scale * capacity(T_out, T_water))`. The capacity
  is the manufacturer's table for the unit (outdoor WH-UD09JE5 with indoor WH-ADC0309J3E5: Panasonic service manual
  supplement PAPAMY1912202AE section 8.2.1 "Heating Capacity Table", identical in PAPAMY1905037CE 21.2.4; the
  owner's WH-ADC0309JE5C / WH-UD09JE5-1 are assumed equivalent, as in the heater facts of
  [heat-pump-controller](../components/heat-pump-controller.md)): 6.1 to 6.4 kW at -7 degC, 7.0 kW at 2 degC,
  9.0 kW at 7 degC for 25 to 35 degC water; bilinear, the edge held outside the table. The valve cap is the live
  prior's, on the measured setpoints.

### 2. Fit

`hack/vacation_thermal_fit.py`, one weighted least-squares problem (each group's residuals scaled to the same total):

- the **coasting windows** of the six absences with heating off for at least 24 h (2024-10 to 2026-11, Leave to the
  first heating slot, at most 168 h), open loop from the observer's state at Leave;
- the **two warm-ups** of the first vacation (2026-12-01 07:45 UTC, the safe state, and 2026-12-02 08:00 UTC, the
  plan), 24 h driven by the measured heat;
- the **live days** 2026-11-03 to Leave and after the Return: 139 origins every 3 h, 12 h driven by the measured heat;
- the **heat law** on 1091 live `Heat+DHW` slots (the vacation's telemetry gap left out), on the model's own
  filtered slab, a kW weighted as 0.25 K.

The first vacation's telemetry gap (2026-11-26 07:55 to 2026-12-01 07:39 UTC) is bridged as in the follow-up: no
space heat, the issued forecast as outdoor temperature. The cap never binds on the live slots (its least-squares
scale ran to its 1.5 bound), so the **scale is set low**: the 75th percentile of delivered heat over valve cap times
table on the 33 running slots with water more than 10 K above the room air (0.64 median, 0.98 at the 90th
percentile, 1.21 at most). Under-estimating the capacity only starts a warm-up early.

**Prior `b6c4c9af2de4`** (fit run `fit-20261203c`):

| `c_a` | `c_s` | `c_e` | `k` | `k_ae` | `ua_e` | `ua_a` | `g_el` | `q_c` | `q_occ` | `g_s` | `h_e` | scale |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 4.00 kWh/K | 1.57 kWh/K | 35.9 kWh/K | 0.815 kW/K | 0.331 kW/K | 0.004 kW/K | 0.094 kW/K | 1 (held) | 0 (bound) | 0.099 kW | 0 (bound) | 0.593 kW/K | 0.80 |

What the data chose: **the slow node is an internal mass** (`ua_e` near 0: walls, floors and partitions inside the
envelope), losing heat only through the air; the slab is small and fast (time constant with the water about 1.1 h),
so heat reaches the air within the hour; the house loses about 0.1 kW/K. Free variants (`g_el` and `q_c` free) fit
slightly better but trade a negative `q_c` against `g_el` 1.2 or a large `g_s`: not physical, not taken.

Reproduce (Prometheus read only through a port-forward; the absences list and the decision records are private
files in the data dir):

```bash
uv run python hack/vacation_thermal_fit.py --absences <absences.json> --prior 2311c010392f \
  --records <copied climate_decisions> --vacation 2026-11-24T23:00Z,2026-12-02T21:00Z \
  --gap 2026-11-26T07:55Z,2026-12-01T07:39Z --live-window 2026-10-20T00:00Z,2026-12-03T12:00Z \
  --warmups 2026-12-01T07:45Z,2026-12-02T08:00Z --prometheus-url http://localhost:19090
# the look-ahead replay and the solve times: the same arguments plus --lookahead --walls-prior <id>
```

### 3. Sanity checks (offline, current model side by side)

The current model is the live prior `2311c010392f` with the decisions' re-estimated `ua` 0.0744 and `q0` 0.378.
Errors are prediction minus measurement of the comfort-room mean.

| Check | Target | Current | New | |
|---|---|---|---|---|
| Coasting RMSE to 24 / 48 / 72 / 120 h (6, 6, 4, 4 absences) | 120 h at most 0.5 K | 0.64 / 0.77 / 0.62 / 0.62 | **leave-one-absence-out** 0.35 / 0.41 / 0.52 / 0.52 (in sample 0.29 / 0.34 / 0.42 / 0.40) | miss (0.52), better than current |
| Coasting error at 120 h (mean) | | -0.38 K | +0.01 K | |
| Warm-up 2026-12-01 (safe state): error at 12 / 24 h | within 0.5 K | -1.30 / -0.61 | -0.37 / -0.01 | pass |
| ... hours to a 21 degC room mean (measured 7.25 h) | | not within 24 h | 9.0 h | |
| Warm-up 2026-12-02 (plan): error at 6 / 12 h | within 0.5 K | -0.47 / -0.78 | +0.04 / +0.13 | pass (24 h: no complete room mean) |
| Predicted over measured heat, slots with water more than 10 K above the room air (33, the same for both) | 0.85 to 1.15 | 0.66 (MdAPE 29%) | 0.79 (MdAPE 20%) | miss, better than current |
| ... on each model's own slab spread above 10 K | | 0.68 (29 slots) | 0.87 (2 slots) | |
| Live days, room-mean RMSE at 6 / 12 h (139 origins) | 12 h at most +0.05 K | 0.265 / 0.317 | 0.262 / 0.324 | pass (+0.007; in sample) |
| MILP solve, 48 h look-ahead replay (largest single solve / whole decision) | at most 2x today's | 9.9 s / 12.2 s | 3.2 s / 4.7 s | pass |
| MILP solve, 72 h horizon (look-ahead 66 h, 3 decisions) | at most 2x | 1.3 s / 3.2 s | 2.9 s / 6.1 s | pass |

All solves `optimal`. The timings are from a shared workstation (noisy; the current model's 9.9 s is one outlier).

**48 h look-ahead replay of the first vacation** (`--lookahead`, the decisions from `ready_at - 48 h`, the gap
bridged; the house really coasted until 2026-12-01 07:39 UTC, so the 13 decisions to 07:00 are anchored on data;
the last anchored one is reported; both with the measured valve setpoints and the return target of ADR-0010):

| | Current | New | Measured |
|---|---|---|---|
| Warm-up start | 2026-12-01 10:00 UTC (33 h before `ready_at`) | 2026-12-02 02:00 UTC (17 h before) | (safe state from 07:39) |
| Predicted rooms at `ready_at` (bedroom / hall-kitchen / office T) | 24.2 / 24.6 / 24.8 | 24.3 / 24.6 / 24.8 | 23.5 / 22.9 / 24.0 reached |
| Electricity to `ready_at` | 26.8 kWh (1.8x) | 18.5 kWh (1.2x) | 15.0 kWh (safe state, then the live plan) |

Every replayed plan reaches the return comfort (the hall's 24.5 degC day minimum), so the new model completes a
warm-up in planning; it starts 16 h later and plans 30% less electricity than the current one.

**Heat table for a fast slab.** With the fitted slab, the MILP's heat table along the free-running reference (no
heat, a cold slab) promised about twice the heat a run delivers, and three re-linearisations did not converge (the
first replay planned the warm-up too late and missed the hall by 0.5 K). The three-node model's table
(`WallsComfortModel.heat_table`) therefore uses the warmer of the reference slab and the slab's quasi-steady
temperature while heating, `(h_e T_water + k T_air) / (h_e + k)`: it errs low, never high, and the third iterate
then matches its simulation (19.9 against 19.6 kWh-equivalent on the 2026-12-01 07:00 decision). The MILP and the
two-state model are unchanged.

### 4. Observer

A Kalman filter over the three states (`WallsObserver`; process noise 2.5e-3, 1e-3 and 1e-5 K^2 per slot for air,
slab and walls; 0.05 K on the air reading). It runs at **every decision**, vacation or not, so it is warm when a
vacation starts, and its state, covariance and time are written to `<data_dir>/service/v1/climate_walls_observer.json`
after each one. On restart it continues from the file: across slots with data it filters (no heat reading: no
heat and 25 times the slab noise; no outdoor reading: the last held; no room reading: no update), and a state older
than the decision's 30 days of data is propagated open loop with the first slot's outdoor temperature. Without a
state it starts from the measured air with the slab at the air and the walls at their empty-house balance, and has
the 30 days of history to settle. It is state estimation for the planner, not an evaluation: nothing is scored.

### 5. Wiring and switch

- `climate_shadow.vacation.model` (`air_slab_walls` default, or `air_slab`) and `climate_shadow.vacation.walls_prior`
  (the prior id, site specific, `null` by default). While a vacation is **active** (`[Leave, Return)`) and the model
  is selected, the decision plans with the three-node model: its observer state as `x0`, its inputs (measured and
  forecast `P_el`, occupancy) and its heat law; the same MILP, comfort schedule, horizon, valves and terminal rule.
  Outside the window, before Leave and from Return on, the current model plans, with its own observer, which never
  stops: the switch back at Return has no discontinuity.
- The record says which model planned: `planning_model` (`name`, `reason`: `vacation`, `no_vacation`, `config`, or
  the fall back `no_walls_prior`, `no_observer_state`, `walls_error`; the prior id and the three-state `x0`) and the
  contract's `inputs.vacation.planning_model` (additive, optional). A missing or unreadable prior, a stale observer
  state or a failure in its update falls back to the current model and says why.
- **The gate is untouched**: `origin` stays the current model's observer state, so scoring, the preregistered
  criteria and the weekly refit read exactly what they read before; vacation days stay out of the gate (ADR-0010).
- Phase B's recovery check simulates warm-ups through the `MpcModel` interface, so it uses whichever model the
  decision plans with.
- **Deployment:** the prior is a private, content-addressed file like the live prior: copy
  `analysis/v1/climate-walls/priors/<id>/` into the service's data directory and set `walls_prior` in the homelab
  override. The four gain series are read from the same Prometheus, no new credential.
- **Rollback:** `climate_shadow.vacation.model: air_slab` (or remove `walls_prior`) in the homelab override.

## Known misses (record, not blockers)

- **Coasting out of sample** at 120 h: 0.52 K RMSE against the 0.5 K target. The autumn absence (2025-10, outdoor
  about 15 degC) is 0.8 K too warm when left out: a too-warm empty house plans a warm-up late; in mild weather the
  warm-up is short and the hourly replan from the measured air corrects it. The first vacation left out is 0.4 K
  too cold (early).
- **Heat at large spreads** under-predicted (0.79), mostly below the cap (the slab law), so the plan heats more or
  earlier than needed. The cap scale is a judgement (0.80, low-biased), not an identified parameter: no live slot
  reached it. A cold-house recovery at 35 degC water would identify it.
- **Physics beyond the data.** `q_c` and `g_s` sit on their lower bound: no sun and no remainder gain was found.
  The long-run empty house would settle at outdoor plus `P_el / 0.098`, about 3 K above, while the data (up to
  8.5 days) show 7 to 13 K carried by the slow mass: for an absence much longer than 8 days the model drifts cold,
  i.e. an earlier warm-up; the observer pulls the walls back with each measured hour.
- **The live days are in the fit** (the occupied diurnal gains were refitted on them), so the live 12 h figure is in
  sample; the current model's diurnal gains are from S3.
- Not modelled: hot-water tank losses and battery losses (in the remainder), door and shutter states, humidity.

## Alternatives considered

- **A vacation-only `q0`/`ua` tweak of the two-state model:** no single value fits day 1 and day 5 (ADR-0010).
- **The free two-state coasting refit:** fits coasting, never completes a warm-up.
- **A shadow period before use:** rejected by the owner's release policy.
- **A cap linear in outdoor temperature at a low quantile:** the fallback had no datasheet been found; the table
  carries the outdoor dependence with one scale.
