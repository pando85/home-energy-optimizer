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
  (`hold_water_while_running`). Checked 2026-12-29 (local-day counter, deduplicated across HA exporter migrations):
  pre-fix Dec 3–17 median 21.0/day; post-fix occupied Dec 18 – Dec 23 15:00 UTC median 15.5, mean 18.0 (Dec 19 outlier 33
  on the warmest day, 10.6 degC station mean; excluding it median 15); vacation Dec 23 15:00 UTC – Dec 29 median 1/day,
  all DHW tank maintenance. The fix is engaged (0 planned targets below 31 degC vs 46 % below 30 before; writes at
  32–33 degC; 60 `water_running` holds Dec 18–22) but the reduction is ~26 %, not the simulated ~60 % (8.2/day). Likely
  causes: the post-fix week was warmer (9.7 vs 5.7 degC), the plan clusters at 32 degC — still in the 30–32 cycling band,
  where the floor takes about 2 kW against the compressor's 2.1–2.9 kW minimum — and defrost restarts (~20–25 % of starts)
  are untouched. Run length, kWh/HDD and hall comfort were not reliably measurable from long-term Prometheus (sparse
  frequency and outdoor series). Vacation verified correct: plant left in DHW at Leave (last write Dec 23 14:17:51Z), the
  DHW switch already_off skip was correct (boolean off throughout), ~1 tank start/day since. The Jan 1 recovery
  warm-up ran in long stretches (about 15 compressor hours with 5 starts across the data gap; hall at target on time not
  measured). Next: compare an occupied week at similar weather; if
  cycling persists, simulate `min_output_kw` ~2.9 or a floor-absorption recalibration at 32 degC before changing anything.
  Rollback: `min_output_kw: 0` (an override of `climate-mpc.yaml`) and `hold_water_while_running: false`. See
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
- **HA connectivity and heartbeat readback (2026-12-29).** Since the 0.25.2 deploy: ~39 HA reconnects, ~94 heartbeat
  readback timeouts (`input_datetime.set_datetime`), 78 connection errors clustered at the Dec 17 deploy and Dec 24–29;
  the pod restarted Dec 24 04:13 UTC (exit 255, external kill, reason Unknown) and its shutdown safe-state writes failed
  against the disconnected HA (no plant impact — it was already in DHW for the vacation). Check next session: whether
  heartbeat gaps risk the watchdog, and whether the reconnects are an HA/network issue or the service's session handling.
- **DHW force control (ADR-0012, LIVE verified 2026-12-29, 0.26.1).** Deployed ~09:05 UTC, homelab #5029
  (commit `d8f0951`, image `sha256:bef40cde68e5`). `battery_optimizer_dhw_control_mode=2` (live), first bounded
  force cycle completed (turn_on ok=1, turn_off ok=1), force switch back to 0, `appdaemon_dhw_enable=0`
  (one-writer gate), `climate_actuator_mode` live, no failed writes. AppDaemon `dhw_control.py` retired
  (archived). `planned_slots=0` at the verify instant (no cheap window then). Follow-ups:
  (a) confirm price-shifting savings over the coming weeks (DHW kWh in P1 peak vs P3 valley, €; the 18:15
  peak pattern should shrink);
  (b) fit a DHW COP from live force cycles (prior 2.4 provisional; lift table 12–28 K doesn't cover DHW
  35–50 K);
  (c) homelab config checksum/auto-roll gap: config-only overrides changes need a manual pod rollout (no
  checksum/config annotation); image bumps roll fine — add the annotation as a small homelab improvement;
  (d) vacation `dhw_switch.py` is inert with AppDaemon retired (boolean stays off, already_off) — consider
  simplifying later;
  (e) confirm `planned_slots` publishes across the horizon and forces land in cheap windows.
  Rollback: `dhw_control.enabled: false` or `dhw_control.mode: shadow`.
- **Lost readings during a vacation warm-up (found 2027-01-02, deferred by the owner).** At 2027-01-01 02:28 UTC, 8.5 h
  before `ready_at`, the room readings were gone and the actuator fell back to the safe state (water 26 degC), which can
  stall a warm-up (the first vacation ended 1.6 K short in the hall). The 26 was not written only because the
  direct-mode reading was missing too, so the unit kept 35 degC and the house got warm. Candidate fix: during the
  recovery hold the last planned water target until Return, then the safe state.
- **Recovery check jump (found 2027-01-02, deferred by the owner).** Between 2026-12-31 03:00 and 07:00 UTC `t_fast` went
  from 13.0 to 26.25 h and the margin from 19.0 to 1.75 h while the rooms barely changed. Cause unknown; compare the
  inputs of those decisions (forecast, state estimate). Run `hack/climate_vacation_followup.py` for the second vacation
  (Leave 2026-12-23 15:00, Return 2027-01-01 13:00 UTC, gap 2027-01-01 02:10 to 17:24 UTC) with it: not run yet.
- **Battery below its floor after the outage (2027-01-01).** The first reading after the data gap was 11 % state of charge,
  below the 20 % floor; back at 20 % within about 40 min. When and why it dropped is not known.
- **Home Assistant memory (2027-01-02).** Killed at its 2 GiB limit at 07:15 UTC, 11 h after its start; at least seven
  restarts from 12-24 to 01-01 with unknown cause. Limit raised to 4 GiB (homelab #5031). Check whether its memory keeps
  growing and whether the restarts stopped; the cause is not found.
- **Vacation stop hold (`climate_shadow.vacation.hold_at_shutdown`, live 2027-01-02, 0.26.2).** At the next deploy or restart during a
  vacation, more than 48 h before `ready_at`: no heat-mode write by the stop and a `vacation_hold: shutdown` record. Inside
  the last 48 h a restart still writes `Heat+DHW`, so avoid deploys then.
