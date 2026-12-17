# Review follow-ups

Open threads between [review sessions](../../.opencode/skills/review-session/SKILL.md): what to check at the
next one. Close an item by removing it once it is checked or fixed (the regime log and the PRs keep the
history).

## Open

- **First weekly climate refit under the amended guard (2026-12-17).** Release 0.24.1 (deployed 2026-12-14)
  ships the fit the held-out check tested. Check the `climate_models` record (`guard_holdout.choice`,
  `shipped`, `free_rise_k`) and the gauge `climate_shadow_model_free_rise_kelvin`: 8.15 K for the Dec 10 model
  still in use, 4.0 K for the prior. See the
  [ADR-0010 amendment of 2026-12-14](../adr/0010-vacation-mode.md#amendment-2026-12-14-held-out-check-ships-what-it-tested).
- **Heat-pump plan calibration factor in the battery load forecast.** 0.81 at the 0.24.1 deploy (3-day window,
  37.2 kWh planned against 30.1 kWh measured). It should move toward 1.0 if the refit improves the climate
  plan; a factor pinned at a clamp (0.7 or 1.3) means the plan's electricity is off by more than the
  calibration can fix.
- **COP lift table live refit (0.25.0, deployed 2026-12-15).** First refit at the deploy: 234 hours in 9 bins,
  window ratio 1.004 (the prior's table 1.057); `battery_optimizer_climate_shadow_cop_live` 1. Check that the
  weekly refit keeps `refitted: true` in `/status` `climate_shadow.cop.refit` and that the heat-pump plan
  calibration factor (0.83 right after the deploy) moves toward 1.0.
- **Plan forecast on the sensor's basis (2026-12-17).** Check after a week: `inputs.horizon_offset_k` of the
  decisions, the hall's share of the day window below 24.5 degC (none from 12-11 to 12-17; 2.7 % expected from the
  replay), heat-pump kWh per degree-day (about 9 % less expected) and the calibration factor. Rollback
  `climate_shadow.outdoor_fill.horizon_offset: false`. A vacation still plans on the raw forecast: replay its warm-up
  with the offset before changing that. See
  [outdoor-temperature](../components/outdoor-temperature.md#plan-forecast-on-the-sensor-basis-2026-12-17).
- **Section B provisional reading (2026-12-15, `climate-regime-report`).** UNDETERMINED: 12 of 28 valid days
  (the vacation days are out). Provisional FAILs for the owner to weigh: heat-pump electricity per degree-day
  about 2.2 times S3's (band-matched), hall_kitchen below its 24.5 degC day minimum 23 % of the day window (0 %
  against the 23.5 degC default), tank maximum 52 degC (limit 50). The DHW-window share is not evaluable
  (declared deviation 9, owner to confirm at the season review). Re-run once 28 valid days exist (about
  2026-12-31).
- **Battery charge shortfall (not worked on yet).** Slots planned at 2 kW or more delivered about 67 % of plan;
  the battery ran at 47 to 53 degC with the temperature charge limit on. Ranked second in the 2026-12-14
  review. See [thermal-derate-aware planning](thermal-derate-aware-planning.md).
