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
- **Battery charge shortfall (not worked on yet).** Slots planned at 2 kW or more delivered about 67 % of plan;
  the battery ran at 47 to 53 degC with the temperature charge limit on. Ranked second in the 2026-12-14
  review. See [thermal-derate-aware planning](thermal-derate-aware-planning.md).
