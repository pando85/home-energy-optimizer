# Climate preregistration, winter 2026-27

- **Committed:** 2026-10-31, **before any 2026-27 heating data has been seen**. The last heating data in the
  feature set ends 2026-05-01 and space heating has been off since (see the [regime log](../components/regime-log.md)).
- **Covers:** (A) the shadow thermal model and MPC (track B, step B3), (B) the comfort controller
  before/after comparison ([design section 12](comfort-controller-design.md#12-evaluation)).
- **Review:** the owner reviews these criteria **together with the homelab comfort-controller PR before
  go-live**. Thresholds change **only before go-live**, through a dated, visible amendment (section 4). After
  go-live nothing here is edited except to add a result or a declared deviation (section 6).
- **Not in scope:** euro figures, savings and absolute energy totals. Every criterion is relative to a
  stated baseline or a physical unit.
- **Context:** [C2 recovery, section 7](climate-c2-recovery.md#7-status-2026-10-31-b0-results-r0-to-r2) and the
  [thermal model](../components/thermal-model.md) page. The numbers of B0 are exploratory and are not these
  criteria's result.

## 1. Shared definitions

- **Regimes.** *Legacy regime:* the shadow deployment until go-live of the comfort controller. *New regime:*
  go-live plus 7 days (settling) through **2027-03-31**. The days between are excluded from both.
- **Valid heating day.** A day with space heating running in at least part of the day, and with the
  thermostat-room temperatures, the heat-pump energy source and the outdoor series present for at least 90%
  of the 15-minute slots. The owner confirms this definition at review.
- **Room-mean.** The mean of the thermostat rooms listed in [design section 3](comfort-controller-design.md#3-comfort-schedule-and-setpoints).
  *Amended 2026-10-31 (section 4):* bedroom, hall_kitchen and office_t (`comfort.rooms`), office A excluded.
- **Persistence.** The last observed value held over the horizon. **Skill** is
  `1 - RMSE(model) / RMSE(persistence)` on the same forecast origins.
- **UNDETERMINED** means the data requirement was not met. It is never read as a pass.

## 2. A. Shadow thermal model and MPC (track B, B3)

The candidate is the 2-state, room-air-only model with a weekday/weekend daily gain and weekly re-estimation
(C2 recovery section 7.3), predicting from forecast origins in the live data. **Two separate windows, two
separate verdicts:** the legacy regime and the new regime. Each verdict needs **at least 6 weeks of valid
heating days**, otherwise **UNDETERMINED**.

| Criterion | Threshold |
|---|---|
| Room-mean RMSE at 6 h | at most 0.30 K |
| Room-mean RMSE at 12 h | at most 0.40 K |
| Skill versus persistence | at least 25% at **both** horizons |
| Mean bias at 6 h | absolute value at most 0.15 K |
| Daily heat-delivery error | median absolute percentage error at most 15%, on days whose heat is above 20% of the window's median daily heat |

**Verdict.** PASS on all criteria: the MPC becomes a **candidate** for a real alternating-arm trial in a later
season, which is a separate decision with its own preregistration. FAIL on any criterion: the MPC is not
promoted.

The MPC plan-versus-rule comparison (predicted kWh of the MPC plan against the realised kWh of the rule) is
**descriptive only** and grants nothing: the MPC never acts, so its realised comfort cannot be observed.

## 3. B. Comfort controller before/after (design section 12)

The **new regime** is compared with the **S3 legacy baseline** (winter 2025-26), **matched by outdoor-temperature
band** (the bands of the warm-up analysis: below 4, 4 to 8, 8 to 12 and 12 degC and above; a band with fewer than
10 days in either regime is pooled with its neighbour). Heat-pump electricity is taken on the **heat-pump
branch meter or HeishaMon basis, never the whole-house meter**. At least **4 weeks of valid heating days**
are required, otherwise **UNDETERMINED**.

| Group | Criterion | Threshold |
|---|---|---|
| Comfort | Hall/kitchen below 23.5 degC (per room since the amendment of 2026-11-05: each room with a day minimum above its floor, below its own day minimum) | at most 10% of the day-window time |
| Comfort | Each thermostat room below 21 degC (per room since the amendment of 2026-11-05: below its own floor) | at most 3% of all time |
| Efficiency | Heat-pump electricity per heating degree-day (base 15 degC, as `HDD_BASE_C` in `hack/system_sim.py:64`, so it stays on the replay's basis; daily mean outdoor) | at most +20% against the S3 band-matched baseline |
| Machine | Compressor starts per day | median at most 20 |
| Machine | Electric heater | no controller-caused activation (DHW heater hours unchanged) |
| DHW | Share of DHW heat-pump energy in the scheduled window | at least 80% |
| DHW | Tank temperature from the scheduler | never above 50 degC |

**Rationale for the efficiency margin.** The comfort target is about **1.3 K above** S3's realised day mean in
the hall/kitchen, so a higher use is expected: roughly **+8 to 13%**. The +20% limit allows that plus
estimation error and no more.

**Verdict.** **GO** (keep the controller) if every criterion passes. **NO-GO** if any fails: `git revert` in
homelab (design section 10). **UNDETERMINED** if the data is insufficient; the controller stays and the
period is extended or the comparison is repeated next winter.

**Strength of evidence.** A before/after comparison is **weaker than a randomised trial**. Weather, occupancy,
tariff, the setpoint and the water target all differ between periods, and the band matching and the
degree-day normalisation are imperfect. A GO means "no sign of harm against these limits", not a measured
saving. Every result is reported with this limit stated.

## 4. Amendments

Allowed only **before go-live**, one dated entry each, naming the threshold, the old and the new value and the
reason. The commit history of this file is the audit trail. Two amendments have been made, both **before
go-live** (the comfort controller is not live, so no new-regime data exists). The first, on
2026-10-31 (four rows): the shadow runner (B2) was not deployed; no threshold value changed, the rows fix
definitions the text left open or that disagreed with the evidence the thresholds came from. The second, on
2026-11-05 (one row), makes the comfort criteria per room; with the default helper values it reproduces the
old criteria exactly. Where a row and section 1, 2 or 3 differ, the row applies.

| Date | Criterion | Old | New | Reason |
|---|---|---|---|---|
| 2026-10-31 | Room-mean (sections 1 and 2) | The mean of the thermostat rooms of design section 3 (four rooms, office A included) | The mean of `comfort.rooms` of `config/climate.yaml`: bedroom, hall_kitchen and office_t, which is the model's `t_air` with zero offset; persistence is the same mean held. Office A is excluded as a server heat sink. The valid-day room coverage reads the same three rooms. The four-room mean is reported as a diagnostic only | The thresholds come from B0's 7.3 numbers (0.249 / 0.325 K), which are errors of `t_air` over these three rooms; a four-room mean would test something the thresholds were not derived from |
| 2026-10-31 | Prediction basis (section 2) | Not stated | The prediction is driven by the **measured heat and the measured outdoor temperature** (`t_out_model`, the last valid reading held where it is unknown), from the shadow's observer state at each forecast origin; the prior fit uses the same outdoor series. It tests the thermal model, not the operational weather forecast; the error with the forecast the plan used is a diagnostic | The B0 7.3 basis the thresholds came from |
| 2026-10-31 | Daily heat-delivery error, new regime (section 2) | Not stated (the legacy permission `u`) | Legacy regime: the heat law driven by the replayed permission `u`. New regime: driven by the **measured space-heating run**, because the rule and its `u` are retired. This is a weaker test of the heat law (it conditions on heat being delivered). The median APE and the 20%-of-median day filter are unchanged | `u` does not exist after go-live |
| 2026-10-31 | Go-live (section 1) | Not stated how it is fixed | The new window needs a configured go-live date (`climate_shadow.go_live`); without one there is no new-window verdict. A date taken from the records (the first `comfort` record) is reported as provisional only and never fixes a window | A window boundary must not move with the data |
| 2026-11-05 | Comfort criteria (section 3) | Hall/kitchen below 23.5 degC at most 10% of the day-window time; each thermostat room below 21 degC at most 3% of all time (one shared floor and one day minimum, hall/kitchen only) | **Per room, against the schedule in effect at each slot.** The controller holds `input_number.comfort_floor_<room>` and `input_number.comfort_day_minimum_<room>` for `hall_kitchen`, `bedroom`, `office_a` and `office_t`; the effective day minimum of a room is `max(day minimum, floor)`; the day window is shared and unchanged (weekdays from 12:00, weekends from 09:00, until 22:00). (1) Each thermostat room is below **its own floor** at most **3%** of all time. (2) Each room whose day minimum is above its floor is below **its own effective day minimum** at most **10%** of the day-window time; the share is taken over the slots of the window in which that room's day minimum in effect is above its floor in effect, and a room with no such slot in the evaluation window is not evaluated by (2). Values are the helper values in effect at each 15-minute slot (the series `hass_input_number_state{entity="input_number.comfort_floor_<room>"}` and `..._day_minimum_<room>`, last sample at or before the slot start). A slot whose series is missing, older than 2 hours, or outside the controller's ranges (floor 18 to 23 degC, day minimum 18 to 26 degC) uses the defaults (floor 21.0 in every room; day minimum 23.5 in `hall_kitchen`, 21.0 elsewhere) and is counted in the reported share of default-valued slots. **Defaults reproduce the old criteria exactly**: hall/kitchen is the only room with a day minimum above its floor, at 23.5 against 21.0, and every floor is 21.0. The thresholds (10%, 3%), the room-mean (bedroom, hall_kitchen, office_t) and the exclusion of office A from the room-mean are unchanged; office A stays one of the thermostat rooms of the comfort criteria as before. **If the owner changes a value during the evaluation**, each slot is judged against the value in effect at that slot (no retroactive re-scoring, no restart of the window); every change (time, room, helper, old and new value) is listed in the result, taken from the helper series and from the shadow's `inputs.comfort` record, and the result also states the shares against the default values as a diagnostic (reported, not a gate; owner decision 2026-11-05: information only) | One shared floor and one hall/kitchen day minimum no longer describe the controller: the owner chose per-room helpers (2026-11-05) so that, for example, an office can be kept warmer than the rest. Judging each room against the minimum it was actually set to keeps the criteria meaningful and tied to the controller, while the defaults keep them comparable with the S3 baseline and the diagnostic shows when a lowered setting is behind a pass |

## 5. Items for the owner at review

- The validity definition (section 1) and the room list (design section 3; for section A fixed by the amendment of 2026-10-31). The degree-day base follows `hack/system_sim.py`.
- The per-room comfort amendment of 2026-11-05 (section 4): the per-room wording, the denominator of the day-minimum share and the fallback to the defaults for a missing or out-of-range helper value. Reviewed by the owner on 2026-11-05: the shares against the default values are information only, not a gate.
- The go-live date: it fixes the start of the new regime and the end of the legacy window. It is set in the service config (`climate_shadow.go_live`); a date read from the records is never used (amendment of 2026-10-31).

## 6. Declared deviations (after go-live)

Thresholds and definitions are frozen after go-live (header). A change to the live system that affects which
records a verdict reads, or what they measure, is declared here with its date and its effect; the criteria above
are not edited.

| Date | What changed | Effect on the verdicts |
|---|---|---|
| 2026-12-03 | The live plan's valve cap reads the measured thermostat setpoints (`comfort.valve_setpoints: measured` in `config/climate-mpc.yaml`, first vacation follow-up, [climate-mpc](../components/climate-mpc.md)) | The model under test (the prior `2311c010392f`, the weekly refit, which the new lineage resumes, the observer), the prediction basis (measured heat and outdoor) and the heat-delivery criterion (which already reads the measured setpoints) are unchanged. The MPC config hash changes, so the live report's lineage (prior plus MPC config) restarts on the deploy day: section A's new-regime verdict reads the records of the new lineage, and the records of the old lineage in the new window (from 2026-11-25 to the deploy day, nearly all of them vacation days) are reported separately, never pooled. The heating the plans command changes (fewer, later warm-up slots), as any MPC config change does; section B compares regimes, not lineages, and is not affected beyond that |
| 2026-12-03 (entry 2) | Vacation days are left out of the gate's comfort and energy scores. A vacation day is a local day overlapping a recorded vacation window (`climate_vacations`, ADR-0010), from the Leave day to the Return day inclusive; a window cancelled or changed counts to its effective end. Reason: nobody is home, heating is deliberately off (guard 12 degC) or a warm-up toward the Return target runs, and the comfort targets of section 3 do not apply, so the days measure the vacation mode, not the comfort controller or the model's day-to-day accuracy (the first window, 2026-11-25 to 2026-12-02, was also a heat-pump telemetry outage) | Section A: `shadow_gates.evaluate` takes the days from `shadow_gates.vacation_days`: they are neither valid heating days nor origins of any window, so they enter no RMSE, skill, bias, heat-delivery or plan statistic and the 42-day requirement counts only the other days; the report lists them (`vacation_days_excluded`) and the CLI and the job read them from the records. Section B (comfort shares and heat-pump electricity per degree-day): the same days are not valid heating days of the new regime, whoever computes it. No threshold, definition of a valid heating day or other criterion changes; the exclusion removes days from the denominators only, the one-sided effect being that a heating day that is hard for the model but sits in a vacation no longer counts against it, which is intended: the vacation mode has its own checks (the guard, the recovery-slack and late-warm-up alerts) |
| 2026-12-03 (entry 3) | The weekly re-estimation of `ua` and `q0` (part of the model under test, section 2) leaves the vacation days out of its 28-day window: the local days from the Leave day to the Return day inclusive plus the day after the Return (`climate_shadow.vacation.refit_settle_days`), instead of pausing for the weeks the days stay in the window ([ADR-0010 amendment](../adr/0010-vacation-mode.md#amendment-2026-12-03-refit-leaves-the-vacation-days-out)). With fewer than 10 valid days left the last refit stays | Reason: an empty house has no occupancy gains, so a refit on it biases `q0` low (first window: `q0` 0.02 with the vacation days in, 0.89 without them), and the pause it replaced froze the parameters for about four weeks of a changing season. The model, its prior (`2311c010392f`), the prediction basis, the criteria and the gate's scoring are unchanged; only which days feed the refit changes, and it is the set the gate already leaves out (declared deviation 2) plus one day. The parameters the verdict scores therefore come from occupied days only. A refit that now runs where it was paused can move `ua` and `q0` visibly (every refit is a `climate_models` record with its window and the number of vacation days left out); the verdict reads the records as scored with the model in force at each origin, as before. Section B is not affected |
| 2026-12-03 (entry 4) | The weekly re-estimation has plausibility bounds (`climate_shadow.refit_guard`): a refit whose `ua` or `q0` is more than 50 % from the last accepted refit, or more than 100 % from the prior `2311c010392f`, is rejected and the last parameters stay; the candidate is retried daily and every rejection is recorded ([ADR-0010 amendment](../adr/0010-vacation-mode.md#amendment-2026-12-03-refit-guard)) | Reason: with the vacation days out the first candidate was `ua` 0.129 and `q0` 0.894 (+73 % and +136 % from the live refit) for a 4.6 % better air RMSE, a flat `ua`/`q0` valley of a poorly identified window, not a change of the plant; applying it would have moved the scored model abruptly. The model, prior, criteria and scoring are unchanged: the guard only keeps the model in force closer to what it was, which is the more conservative reading of "weekly re-estimation". The entry-3 reason (`q0` 0.02 with the vacation days in against 0.89 without) stands as the bias it describes; 0.89 itself was not used. Section B is not affected |
| 2026-12-10 (entry 5) | A refit the plausibility bounds of entry 4 reject is still accepted when a refit without the last 7 valid window days predicts those days at least 20 % better than the parameters in force (pooled 6/12/24 h open-loop air RMSE, at least 48 hourly origins), `climate_shadow.refit_guard.holdout_days` ([ADR-0010 amendment](../adr/0010-vacation-mode.md#amendment-2026-12-10-held-out-check)) | Reason: the bounds rejected every refit from 2026-12-04 on while the model in force predicted +1.2 K warm at 24 h (the candidate -0.08 K); a refit without those days predicted them twice as well. The model, prior, criteria and scoring are unchanged: the check only lets the weekly re-estimation, which the preregistration names as part of the model under test, resume when out-of-sample days support it. The verdict's lineage (prior plus MPC config) does not change. Section B is not affected |
| 2026-12-10 (entry 6) | Where the live debiased outdoor series is unknown before the decision it reads the archived forecast plus the sensor's 7-day median offset to it, instead of the last valid reading held (`climate_shadow.outdoor_fill`, [outdoor-temperature](../components/outdoor-temperature.md#live-forecast-fill-2026-12-10)); the prediction basis' "measured outdoor" is this series from the deploy on | Reason: in the long December compressor runs 45 % of the slots were unknown and the held reading ran 5 K above the AEMET station at night (the archived forecast within 0.4 K), so the scored prediction was driven by an outdoor temperature that was not measured. The model, prior, criteria and the gate's rules are unchanged; scores before the deploy keep the held series and are not recomputed. Section B is not affected |
| 2026-12-14 (entry 7) | A refit the held-out check of entry 5 accepts ships the parameters the check scored (the fit without the held-out days) instead of the full-window fit; the joint `ua`/`q0` fit ships only when it beats, on the same days, a fit with `ua` held at the parameters in force by 10 %, otherwise that fit ships if it passes the check; no accepted refit is more than 400 % from the prior `2311c010392f` (`climate_shadow.refit_guard.{ship_tested, hold_ua_check, joint_margin, max_override_deviation}`, [ADR-0010 amendment](../adr/0010-vacation-mode.md#amendment-2026-12-14-held-out-check-ships-what-it-tested)) | Reason: the 12-10 override shipped `ua` 0.194, `q0` 1.59 while the check had scored 0.145, 1.10; on 12-11 to 12-13 the tested fit predicted 0.40 K RMSE, the shipped one 0.59 K. The model, prior, criteria and scoring are unchanged: only which re-estimated parameters a rejected-then-accepted weekly refit puts in force. The parameters in force from 12-10 stay until the next weekly refit |
| 2026-12-15 (entry 8) | The plan's electricity reads a COP lift table refitted weekly on the live window (the same 28 days as the `ua`/`q0` refit, vacation days out, at least 100 hours in 3 bins, COP non-increasing in the lift) instead of the prior's S3 table (`climate_shadow.cop_refit`, [cop-model](../components/cop-model.md#live-refit-of-the-lift-table-2026-12-15)) | Reason: on the live regime the prior's table predicted the plan's electricity 5.7 % high and with twice the measured slope in the lift (5.7 against 4.8 at 14 K, 3.6 against 4.1 at 24 K). Section A: the model under test (prior, weekly `ua`/`q0` refit, observer), the prediction basis, the criteria and the scoring do not read the COP and are unchanged; the MPC config and the lineage do not change. The plan's heating changes (cheaper high-water slots, so warm-ups may be placed differently), as any change to the plan's cost does. Section B: the comfort controller compared is the controller as it runs, so the change is part of the new regime; its date is listed in the section B report beside the other changes of the window |
| 2026-12-15 (entry 9) | Section B is computed by `battery-optimizer climate-regime-report` (see "Where section B is computed"). The DHW criterion "share of DHW heat-pump energy in the scheduled window, at least 80%" is reported **NOT_EVALUABLE** and left out of the verdict; the other criteria are computed as written | Hot water stays with AppDaemon `dhw_control` (ADR-0009, owner decision 2026-11-18), so the comfort controller schedules no hot-water window and the criterion has nothing to measure. The tank criterion (never above 50 degC) is the tank sensor's largest sample. Criteria, thresholds and windows are unchanged; the owner confirms the DHW reading at the season review |
| 2026-12-17 (entry 10) | Outside an active vacation the live plan adds the sensor's 7-day median offset to the forecast outdoor temperature of its horizon (`climate_shadow.outdoor_fill.horizon_offset`, [outdoor-temperature](../components/outdoor-temperature.md#plan-forecast-on-the-sensor-basis-2026-12-17)) | Reason: the forecast ran 3.4 K below the sensor's series the model is fitted on, so the plan's 24 h air prediction was 0.8 K cold and it overheated. Section A: the model under test and its prediction basis (measured outdoor) do not read the plan's forecast and are unchanged, as are the criteria, the MPC config and the lineage. Section B: the controller under test plans less heating from the deploy on; days before and after both count |
| 2026-12-17 (entry 11) | A fit of the held-out check that is nearer the prior `2311c010392f` than the parameters in force (no re-estimated parameter further from it, at least one nearer) is accepted with a 5 % gain in place of entry 5's 20 % and entry 7's 10 % (`climate_shadow.refit_guard.return_gain`, [ADR-0010 amendment](../adr/0010-vacation-mode.md#amendment-2026-12-17-a-way-back-toward-the-prior)) | Reason: the symmetric bounds kept the 12-10 parameters (`q0` +403 % from the prior, past entry 7's cap) against a fit that predicted the unseen days 15.8 % better and lies closer to the prior. The model, prior, criteria and scoring are unchanged: only which re-estimated parameters a rejected refit may ship. Section B is not affected |
| 2026-12-17 (entry 12) | The live plan leaves out a water level whose heat is below the compressor's minimum output (`machine.min_output_kw: 2.5` in `config/climate-mpc.yaml`), and the actuator never lowers the water target while the compressor runs (`climate_actuation.hold_water_while_running`, [heat-pump-controller](../components/heat-pump-controller.md#compressor-cycling-2026-12-17)) | Reason: 21.1 compressor starts a day on 3 to 16 December, 27 % of the runs ended by a lower target and most of the rest by the unit's own thermostat at targets the floor cannot absorb at the minimum output. Section A: the model under test (prior `2311c010392f`, weekly refit, observer), the prediction basis and the criteria are unchanged; the MPC config hash changes, so the lineage restarts on the deploy day and the records before and after are reported apart, never pooled, as for the 2026-12-03 entry. Section B: the controller under test changes (fewer, warmer heating blocks); the regime is the same, so its comfort, electricity and compressor-start criteria read these days like any other day of the new regime |

### Where section B is computed (2026-12-03)

No repository code scores section B yet: `battery-optimizer` has no job, CLI command or report for the comfort
shares or the heat-pump electricity per degree-day of the new regime (checked 2026-12-03: `src/`, `hack/`, the
service jobs and the homelab deployment). What exists is the series and the pieces:

- the live panels of `Climate: heat-pump controller` (homelab `apps/battery-optimizer/dashboards`, queries listed in
  [heat-pump-controller](../components/heat-pump-controller.md)): per-day PromQL for the room shares, the compressor
  starts and kWh per degree-day. They know nothing of vacations and are monitoring, not the verdict;
- the offline S3 side: `hack/comfort_history.py` (room shares per winter), `hack/climate_audit.py` (realised
  comfort, kWh per degree-day) and `hack/system_sim.py` (the replay's `HDD_BASE_C`, the band-free kWh-per-HDD
  line).

The band-matched comparison of section 3 is therefore computed **at the end of the evaluation, offline, by a
script that does not exist yet**. When it is written it takes the new-regime days from the daily records of the
climate shadow (`climate_days`) and must drop every day in `shadow_gates.vacation_days(...)` of the recorded
`climate_vacations` windows (the Leave day to the Return day inclusive, declared deviation 2) before banding, from
both the numerators and the day counts of every share, of the electricity per degree-day and of the 4-week
requirement; the day after the Return is **not** dropped there (that margin is the refit's, declared deviation 3).
The dropped days are listed in its result, as the gate's report lists them. Until it exists no section B verdict
is possible; the dashboard series over a vacation must be read with the window in mind.

*Added 2026-12-15:* the script is `battery-optimizer climate-regime-report` (`climate/regime_gate.py`,
[CLI](../cli.md#climate-regime-report)). It reads the new regime's days from Prometheus (the `climate_days`
records hold only the validity) and applies the same validity definition (`shadow.day_record`) to both regimes.
The electricity is HeishaMon's heat-mode power integrated per slot on both sides; the daily mean outdoor
temperature is the model's series, with S3's compressor-run gaps filled from the reference station and the new
regime's from the archived forecasts, as the shadow fills them. It drops the vacation days as required above.
