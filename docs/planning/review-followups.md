# Review follow-ups

Open threads between [review sessions](../../.opencode/skills/review-session/SKILL.md): what to check at the
next one. Close an item by removing it once it is checked or fixed (the regime log and the PRs keep the
history).

## Open

- **Climate refit back toward the prior (2026-12-17).** The first weekly refit under the 12-14 guard was rejected
  (gain 15.8 %, 20 % needed) and kept the 12-10 model; with `refit_guard.return_gain` (0.25.1) it shipped `ua` 0.144, `q0` 0.745. Check the next
  weekly refits: `guard_holdout.choice`, the gauge `climate_shadow_model_free_rise_kelvin` (5.15 K at the deploy, 8.15 K
  before, 4.0 K prior) and that the 24 h air error did not grow. See the
  [ADR-0010 amendment](../adr/0010-vacation-mode.md#amendment-2026-12-17-a-way-back-toward-the-prior).
- **Heat-pump plan calibration factor in the battery load forecast.** 0.81 at the 0.24.1 deploy (3-day window,
  37.2 kWh planned against 30.1 kWh measured). It should move toward 1.0 if the refit improves the climate
  plan; a factor pinned at a clamp (0.7 or 1.3) means the plan's electricity is off by more than the
  calibration can fix.
- **COP lift table live refit (0.25.0, deployed 2026-12-15).** First refit at the deploy: 234 hours in 9 bins,
  window ratio 1.004 (the prior's table 1.057); `battery_optimizer_climate_shadow_cop_live` 1. Check that the
  weekly refit keeps `refitted: true` in `/status` `climate_shadow.cop.refit` and that the heat-pump plan
  calibration factor (0.83 right after the deploy) moves toward 1.0.
- **Plan forecast on the sensor's basis (0.25.1, deployed 2026-12-17).** The first 24 h plan fell from 8.4 to 4.1 kWh
  for the same slot (milder weather, the new model, and stored heat used up), far more than the replay's 9 %, so look
  at the hall on the first mornings. Check after a week: `inputs.horizon_offset_k` of the
  decisions, the hall's share of the day window below 24.5 degC (none from 12-11 to 12-17; 2.7 % expected from the
  replay), heat-pump kWh per degree-day (about 9 % less expected) and the calibration factor. Rollback
  `climate_shadow.outdoor_fill.horizon_offset: false`. A vacation still plans on the raw forecast: replay its warm-up
  with the offset before changing that. See
  [outdoor-temperature](../components/outdoor-temperature.md#plan-forecast-on-the-sensor-basis-2026-12-17).
- **Decisions' `prior_id` fixed (0.25.2, deployed 2026-12-17).** From the COP refit of 2026-12-15 to the deploy the
  decisions carry `698acf19acce` or `a17967b5301a` instead of `2311c010392f`; no alias: the MPC config hash changed
  at the same deploy, so that lineage ends there anyway. The first decision after it carries `2311c010392f`. Check at
  the next restart that the last plan is republished (no `no_plan` fallback in the log).
- **Compressor cycling (0.25.2, deployed 2026-12-17).** 21.1 starts a day on 3 to 16 December; the plan now leaves out water levels
  below the 2.5 kW minimum output (`machine.min_output_kw`) and the actuator does not lower the target during a run
  (`hold_water_while_running`). Check after a week: starts per day (8 simulated), the median run (32 min before),
  holds `water_running` in the actuator records, the hall's day-window comfort and kWh per degree-day. Rollback:
  `min_output_kw: 0` (an override of `climate-mpc.yaml`) and `hold_water_while_running: false`. See
  [heat-pump-controller](../components/heat-pump-controller.md#compressor-cycling-2026-12-17).
- **Section B provisional reading (2026-12-15, `climate-regime-report`).** UNDETERMINED: 12 of 28 valid days
  (the vacation days are out). Provisional FAILs for the owner to weigh: heat-pump electricity per degree-day
  about 2.2 times S3's (band-matched), hall_kitchen below its 24.5 degC day minimum 23 % of the day window (0 %
  against the 23.5 degC default), tank maximum 52 degC (limit 50). The DHW-window share is not evaluable
  (declared deviation 9, owner to confirm at the season review). Re-run once 28 valid days exist (about
  2026-12-31).
- **Battery charge shortfall (not worked on yet).** Slots planned at 2 kW or more delivered about 67 % of plan;
  the battery ran at 47 to 53 degC with the temperature charge limit on. Ranked second in the 2026-12-14
  review. See [thermal-derate-aware planning](thermal-derate-aware-planning.md).
- **Omnibattery 2.0.1 (in effect since 2026-12-22 about 10:19 local; entities, bounds and guard verified after the restart).**
  Check the full charges on 2.x (the first is eligible from 2026-12-30): each should end `done` with a balance reading.
  A `failed_reached_unmeasured` followed within 3 days by `failed_unacknowledged` means we hit the
  [skipped retry](../known-issues.md#omnibattery-2x-may-skip-a-full-charge-retry): apply the fix described there.
  If they all end `done`, close this item.
