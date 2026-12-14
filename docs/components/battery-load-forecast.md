# Battery load forecast (LF-0 trailing slot mean, causal)

## Purpose and owner

Predicts whole-house load per 15-minute slot for the battery optimizer. LF-0 (`trailing_mean`) is the
same-slot mean of the previous 28 days, cut at local midnight. The service runs it live; the benchmark
runs it as the causal mode of `day_ahead` and `rolling_horizon`. Owner: this repository
(`policies.py` `trailing_slot_mean_for_day`, `rolling_horizon.py`, `load_forecast.py`,
`service/history.py` `forecast_load`). Roadmap: [Load Forecaster](../planning/components/load-forecaster.md).

## Interfaces

- **In:** the whole-house meter history (channel 1, [data-pipeline](data-pipeline.md)), 28 days.
  Config `planning.load_forecaster: trailing_mean`, `planning.forecast_window_days: 28`.
- **Out:** kWh per slot over the planning horizon, with `forecast_meta` provenance. Inside an owner-set
  vacation window the away slots carry the [empty-house profile](#vacation-load-profile-2026-12-03) instead
  (`forecast_meta.vacation_load` says which). The trailing history itself leaves the recorded vacation days
  ([history hygiene](#history-leaves-the-vacation-days-2026-12-03), `forecast_meta.vacation_history`).
- **Also in:** the owner's Leave and Return helpers, read as the climate side reads them
  ([ADR-0010](../adr/0010-vacation-mode.md)), and the `climate_vacations` records. Config
  `planning.vacation_load` ([configuration](../configuration.md#vacation-load-profile-planningvacation_load)).
- **Consumers:** [battery-optimizer](battery-optimizer.md) (charge is capped at the import limit minus
  forecast load). Optional input: [hp-consumption-forecast](hp-consumption-forecast.md), built
  (`planning.heat_pump_plan`, on by default): with it on and the climate actuation live, the slots the
  climate plan covers read LF-0 of the gross load minus the measured space heating plus the plan's heating
  electricity (`forecast_meta.heat_pump_plan`).

## Calibrated on

- Evaluated on the legacy heat-pump regime: 2025 and 2026-01 to 2026-09, dataset family `2e01620ba727`
  (frozen run `fe3cbfec46b6`) and the later cluster-store datasets. No fit: the window length was kept
  after 15 candidates failed gate G2.
- Results: per-slot WAPE about 47% with negligible bias; a perfect load forecast is worth about a fifth of
  the battery's net saving, mostly in the 18:00 to 21:00 expensive tercile ([plan](../planning/load-forecaster-improvement-plan.md)).
- Plant regime: no battery, legacy cheapest-hours heat pump (mostly night valle hours).

## Assumptions

- **Weekday-blind** and season-blind: it averages weekdays with weekends. `daytype` exists
  (`load_forecast.py`) but failed G2 on legacy data.
- The last 28 days resemble the next day. Heat-pump load is the largest slot-irregular component under the
  legacy rule, so it is what makes the forecast poor ([decompose-load](../cli.md#decompose-load)).
- Load is exogenous: the battery never changes it. Decoupling makes this more true.
- **The servers are in the forecast.** Gross load = grid - charge + discharge keeps the servers on the battery's
  backup port in, so the forecast already includes their flat load (about a third of the gross load, see
  [battery-model](battery-model.md)); no forecaster change is needed for them.

## Invalidated when

- **The comfort schedule goes live or the legacy rule is retired.** Heat-pump load moves from cheap night
  hours into 08:00 to 12:00 (weekday optimum start) and 09:00 weekend preheat. For up to 28 days the window
  mixes both shapes and the forecast under-reads exactly where discharge pays most.
- Weekday and weekend schedules differ (12:00 against 09:00): the weekday-blind mean is structurally wrong.
- **A clock change (summer time starts or ends).** The forecaster averages 28 days of local-time slots, but a
  heat-pump hot-water cycle that stays fixed in UTC moves one local hour. It then sits in the wrong slot for up to 28
  days: seen after 2026-10-25, correcting itself around 2026-11-22, and it will recur at the March 2027 change.
- **An always-on load changes after the recorded absence** (a server added or removed): the vacation profile
  then reads the old floor. Seen once already: the empty-house base rose by about 150 W in early October 2026.
- Boost runs: it smears rare large loads into the same clock slots of other days.
- C7-F alternating-arm weeks mix arms in one window; the battery is commissioned (gross-load rebuild
  needed); a large new load appears.

## Recalibrate by

After 28 days of new-regime data, plus the settling period (exclude the first 28 days after the switch and
alternating-arm weeks from every evaluation window):

1. `uv run battery-optimizer build` and `build-features` for the window.
2. `uv run battery-optimizer forecast-eval --dataset <dir> --name <run> --candidate daytype --candidate
   trailing_median:window_days=28 --p0-summary <new P0 summary>` ([CLI](../cli.md#forecast-eval)); the P0 gap
   is re-run first.
3. Acceptance: gate G2, pre-registered in the run: the 95% weekly-block bootstrap interval of the paired
   daily saving against `trailing_mean` lies above zero and the point estimate is at least 10% of the P0
   gap. Otherwise LF-0 stays. Resume triggers 2 and 3 of the plan both fire.


## Vacation load profile (2026-12-03)

**Why.** The trailing mean averages occupied days. In an empty house it over-predicts: the first vacation's away
phase (2026-11-25 to 2026-12-01, [regime log](regime-log.md)) measured 12.1 kWh a day of gross load
(grid - charge + discharge) against a forecast of 18.5 (+6.4 kWh a day, +53 %; per-slot MAE 353 W, bias +268 W).
Measured over the 19 occupied days before it (gross 19.5 kWh a day), the load splits as follows (the branch
meter, channel 2, is the heat pump's circuit):

| kWh a day | Occupied (11-05 to 11-24) | Empty (away days) |
|---|---|---|
| Gross | 19.5 | 12.2 |
| Heat-pump branch (channel 2) | 6.2 | 2.0 (standby and hot water) |
| Rest (servers and standing loads, people, appliances) | 13.3 | 10.2 |

The always-on floor is about 420 W: 78 % of the occupied rest. By hour the rest is 450 W against 422 W at night
(01 to 06), 542 against 445 W by day (09 to 18) and 532 against 382 W in the evening (19 to 23). The seven
earlier whole-house absences (before the battery) read 5.9 to 7.8 kWh a day for the rest: the floor rose by
about 4 kWh a day (150 W at night) in early October 2026, so only recent absences describe the house now.

**What.** While a valid vacation window is on (Leave to Return from the same helpers and read as the
climate side reads them, a rejected window does not count; the last window is held while the helpers are
unavailable) the forecast of every slot that starts in `[Leave, ready_at - warmup_hours)` (the *away phase*,
`warmup_hours` 36) is the empty-house profile. From there to the Return the heat pump warms the house up and the
normal forecast runs (its heat-pump part is the trailing history, as always); slots after the Return are the normal
forecast. The vacation profile does not read the climate plan: only the owner's window (ADR-0006 boundary); the
optional `planning.heat_pump_plan` input below the away phase is separate.

- **Profile.** The median by local hour of day of the whole-house gross load (kWh per slot) over the away slots
  `[start + 2 h, min(ready_at, end) - warmup_hours)` of the recorded windows (`climate_vacations`, including the
  elapsed part of the window under way, at most `max_age_days` 180 old), when at least `min_days` (2) of usable
  slots exist and every hour has 4. The median ignores the few hot-water runs of an empty week. Fetched from
  Prometheus with the history's own reconstruction, once per local day, only while an away phase is inside the
  planning horizon.
- **Fallback** (the first vacation, the first two days of a window, a failed fetch, data older than
  `max_age_days`): the 10th percentile by local hour of the trailing 28-day history, the occupied house's floor.
  On the four past absences with the heating off (the regime of vacation mode; the three before the battery
  and the first vacation) it was within -1.6 to +1.2 kWh a day of the measured away mean, where the trailing mean
  was 3.7 to 9.9 kWh a day high. The four with the heating left on are not that regime.
- **Record.** `forecast_meta.vacation_load` of every plan inside a window: `used`, `slots` replaced, `away_until`,
  the `profile` (`source` `recorded` or `fallback_quantile`, `slots`, `days`, `daily_kwh`, `windows`, notes) and a
  `reason` when unused (`disabled`, `no_profile`, `no_slot_in_away_phase`). `/status` carries `vacation_load`
  (the latest plan's record and the profile in hand), an event `vacation_load_profile` is recorded when the profile
  changes, and the gauges `battery_optimizer_vacation_load_profile{source}` (1 for the one the latest plan used,
  `none` for the normal forecast), `..._vacation_load_slots` and `..._vacation_load_profile_daily_kwh{source}`
  say the same. The load-forecast KPIs above score these plans like any other.

**Offline check** (`hack/vacation_load_profile.py`, what the planner would have forecast on each day of the first
vacation: the fallback on days 1 to 3, the recorded profile of the elapsed away days from day 4):

| Away phase, 6.3 days | Actual | Before (trailing mean) | After (profile) |
|---|---|---|---|
| kWh a day | 12.1 | 18.5 | 10.7 |
| MAE per slot | | 353 W | 117 W |
| Bias per slot (forecast - actual) | | +268 W | -58 W |

The first three days on the fallback alone: bias -78 to -86 W, MAE 103 to 155 W; the recorded profile on days 4 to 6:
bias -22 to -17 W (in sample: the profile is built from days of the same window). The warm-up days are unchanged
(12-01: actual 19.7 against 18.0 kWh forecast, 12-02: 23.5 against 18.0): the normal forecast does not see the
heat the warm-up needs. A day-ahead battery replay of the eight local days (`--replay`: the benchmark's
`policy_day_ahead`, one MILP per day, SOC rolled forward, measured load and realised PVPC price, the plan differs
only through the forecast): grid import 120.9 to 121.9 kWh, charge 21.4 to 26.3 kWh, discharge 16.8 to 20.8 kWh,
meter cost 26.85 to 26.28 EUR (-2.1 %). A sanity check, not a gate: the live planner replans every slot.

**Not done.** (1) The warm-up's heat is under-forecast; the climate plan's predicted electricity per slot is now
read with `planning.heat_pump_plan` on ([hp-consumption-forecast](hp-consumption-forecast.md)), not checked on a
warm-up yet. (2) The profile is refreshed once per local day: a vacation set mid-day plans on the fallback or
the older records until the next tick (at most a minute) and on the day's history until midnight.

## History leaves the vacation days (2026-12-03)

**Why.** After the Return the 28-day trailing mean still held the empty-house days (up to 28 days): the first
vacation's 8 days are 29 % of the window, so the forecast of an occupied day was about 2 kWh a day low for weeks.

**What.** The history the normal forecast reads (`ShadowService.forecast_history`, `vacation_load.exclude_vacation_days`)
has every slot of the recorded vacation days marked unusable: the local days from the Leave day to the Return day
inclusive of every window in `climate_vacations` (the helper the gate and the climate refit use,
`shadow_gates.vacation_days`), plus `planning.vacation_load.history_settle_days` (default 0) after the Return. The
days still feed the empty-house profile above (it reads its own fetch of the away slots). Switch
`planning.vacation_load.exclude_history` (default on; off, or `vacation_load.enabled: false`, is the unfiltered
history as before). Needs the climate shadow and its vacation mode, like the profile.

**Guard.** With fewer than `history_min_days` (14) days left that have at least half their slots usable, the
unfiltered history is used. **Record:** `forecast_meta.vacation_history` of every plan while a recorded vacation day
lies in the history: `applied`, `excluded_days`, `days_left`, `min_days`, and `reason: too_few_days` when not
applied; `/status` `vacation_load.history` and the gauge `..._vacation_load_history_excluded_days` (0 when not
applied); a log line when the filtered history is rebuilt. Nothing is recorded outside a vacation.

**Offline check** (`hack/vacation_load_profile.py --after-days 14 --settle N`: the trailing-mean forecast on each
day after the Return, history cut at that day's midnight, against the measured gross load; before = full history,
after = the window's own days left out):

| Return | Days | Actual kWh/day | Before | After | Bias before (W/slot) | Bias after | MAE before / after |
|---|---|---|---|---|---|---|---|
| First vacation (2026-12-02), the one day with data yet (0.67 day) | 1 | 28.7 | 17.7 | 19.4 | -459 | -389 | 656 / 657 W |
| An absence, October to November 2025 | 14 | 17.4 | 12.0 | 13.7 | -222 | -154 | 330 / 329 W |
| An absence, December 2025 to January 2026 | 14 | 20.4 | 15.3 | 17.5 | -213 | -120 | 426 / 430 W |
| An absence, February to March 2026 | 14 | 16.7 | 14.0 | 16.6 | -115 | -7 | 301 / 322 W |

(The Return day itself is excluded from the scored days, it is a warm-up day: 12-02 of the first vacation measured
23.5 against 18.0 forecast before and 19.6 after.) The exclusion removes 1.6 to 2.6 kWh a day of the under-forecast
(1.7 on the first vacation's one day) and most of the bias on the quietest absence; the per-slot MAE does not move
(a thinner history is a little noisier). What remains is the heat pump's post-return heating, which a trailing
mean of occupied days cannot see (first vacation: 28.7 kWh a day measured, 19.4 forecast). **Settling days did not
help:** 1 and 2 extra days left out made the bias 5 to 14 W worse than 0 on all three absences, so the default is 0.

## KPIs

Observability only (no calibration changes). The plan's `load_kwh` is the forecast of the day-ahead plan
(the first plan that covered the slot) and of the final plan (the plan of record at the slot open), scored at
every slot close against the measured gross load ([service](../service.md#day-ahead-and-final-plan)). Series
below use `plan="day_ahead"` or `"final"`; metrics are prefixed `battery_optimizer_`.

| KPI | Where |
|---|---|
| MAE, kWh per slot | `increase(load_forecast_abs_error_kwh_total{plan}[1d]) / increase(load_forecast_scored_slots_total{plan}[1d])`; offline `load.<plan>.mae_kwh_per_slot` |
| Bias, actual minus forecast | `increase(load_actual_kwh_total{plan}[1d]) - increase(load_forecast_kwh_total{plan}[1d])`; offline `bias_kwh_per_slot` |
| Daily energy error % | `100 * (increase(load_forecast_kwh_total{plan}[1d]) / increase(load_actual_kwh_total{plan}[1d]) - 1)`; offline `daily[].error_pct` (complete local days only in `mean_abs_daily_error_pct`) |
| Forecast vs actual power | `slot_load_forecast_watts{plan}` against the measured house load |
| Vacation profile in use | `battery_optimizer_vacation_load_profile{source}`, `..._vacation_load_slots`, `..._vacation_load_profile_daily_kwh`, `..._vacation_load_history_excluded_days` (vacation days left out of the normal forecast's history); the error KPIs above over the away phase (`hack/vacation_load_profile.py` offline) |

Offline, per slot and over a window: `uv run python hack/day_ahead_kpis.py --from <day> --to <day>`; compare the
two plans over the same window.

Offline headroom and candidate studies (read-only; reproduction commands in
[the improvement plan](../planning/load-forecaster-improvement-plan.md#7-re-check-after-the-battery-went-live-2026-11-18)):
`hack/load_forecast_value_replay.py` (value of a perfect forecast under the three actuator rules),
`hack/load_forecast_candidates.py` (nowcast, median, UTC-aligned and heat-pump-known candidates
against LF-0) and `hack/load_nilm_probe.py` (residual episodes, appliance cycles, identity probe).

## Live review (2026-11-07)

Live data 2026-11-03 22:45 to 2026-11-07 07:30 UTC, about 80 h, scored on the final plan.

- **Evening peak about 1 h late: a clock-change artefact, not a forecaster defect.** The roughly 1.4 kW, 30-minute
  heat-pump hot-water cycle stayed fixed in UTC after 2026-10-25, while the forecaster averages local-time slots
  over 28 days. It corrects itself around 2026-11-22. **Unverified:** whether the hot-water job in `dhw_control.py`
  (or in Home Assistant) is scheduled in UTC.
- Error on the final plan: about 0.08 kWh per slot. Bias: night heat-pump spikes are under-forecast, 20 to 23 h is
  over-forecast by about 65 to 85 W.
- **To do:** recheck forecast quality (gate G2) after 2026-11-22, the end of the 28-day settling window, and again
  after the March 2027 change. This was a diagnosis, not a recalibration: the status below is unchanged.

## Live review (2026-11-18)

Service counters 2026-11-04 to 2026-11-17, scored on the final plan. The day-ahead and final plans are
nearly identical.

- MAE about 280 W per slot. The forecast is low by about 76 W on a mean load of about 760 W.
- Worst hours: 03 to 05 local (night heat-pump spikes, under-forecast by 190 to 400 W) and 12 to 14.
  At 18 h the forecast is low by about 310 W and at 19 h high by about 360 W: the clock-change artefact
  of the review above is still visible.
- Mean absolute daily energy error about 11 % on the 7 complete days.
- **Value of a better forecast is low now.** A perfect load forecast is worth about 1 % of the battery
  saving under value-based load-following, and none of the cheap candidates (nowcast correction,
  `trailing_median`, UTC-aligned history, heat-pump ceilings) is worth a change: see
  [plan section 7](../planning/load-forecaster-improvement-plan.md#7-re-check-after-the-battery-went-live-2026-11-18).
  The recalibration below stays the way to refresh the page, but it is a low-value one while
  load-following is on.

## Status

**stale** (2026-12-14, deployed 2026-12-14 with release 0.24.1, homelab #5011: the climate plan's electricity in that input is calibrated online against the measured heat counter, LF-0 unchanged; deployed 2026-12-10 with release 0.24.0, homelab #4968: the climate-plan input is built, on by default, LF-0 itself unchanged; 2026-12-03: the vacation load profile is added, LF-0 outside a vacation window is unchanged and not recalibrated; 2026-11-03; 2026-11-18: the climate optimizer took over space heating, so the heat-pump load shape changes and the 28-day window mixes the legacy and the optimizer's regime until 2026-12-16, [regime log](regime-log.md); recheck the evening and morning slots then): the battery is commissioned, so the forecast now learns from reconstructed gross load
(grid − charge + discharge after `battery.commissioned_at`, the grid counter alone before). The battery is live
since 2026-11-03 23:45 (regime log), so the reconstruction now carries real charge and discharge; the load
shape is unchanged. Recalibrate once the [data-pipeline](data-pipeline.md) reconstruction passes its
acceptance check. It also becomes stale when the comfort schedule goes live (recalibrate after 28 days of
new-regime data). It matters now that the battery is live.
