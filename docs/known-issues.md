# Known issues

## HA retention: declared 10 days, effective boundary unverified

`apps/home-assistant/config/configuration.yaml` sets only `recorder.db_url` —
there is no `purge_keep_days`, no `commit_interval`, and no `exclude`/`include`
override, so Home Assistant's documented default of 10 days applies. The
*effective* coverage boundary is unverified and may be shorter; this package
does not probe retention or write synthetic rows to test availability (doing
either would change live Home Assistant configuration, which ADR-0003 forbids
in this phase).

A 2026-10-23 run with `--lookback-days 9` declared 10 chunks, wrote 9 parts
(39 rows), and observed one empty chunk (2026-10-14 → 2026-10-15). With 10-day
retention reaching back to roughly 2026-10-13, that empty chunk is **not**
explained by retention — with only two appliances producing 39 rows in nine
days, a day with no state transition is the likelier reading. An earliest
*observed row* is not a retention boundary; the entities may simply not have
changed state.

The operational conclusion stands regardless of the exact number: enum history
must be extracted recurringly well inside the declared retention because **HA
recorder history is not re-extractable**, unlike the Prometheus archive. The
recurring production schedule is **still not implemented**; today the cadence is
manual, on windows that deliberately overlap. That is only safe because
re-extraction is deduplicated at row level — see
[Overlapping re-extraction is deduplicated at row
level](#overlapping-re-extraction-is-deduplicated-at-row-level).

## Per-chunk emptiness is now captured in `quality_flags`

`extract_ha.py` materialises every declared chunk into a `ChunkOutcome`
*before* fetching, so a zero-row chunk produces flags rather than vanishing
from the manifest. A declared/written mismatch raises
`chunk_accounting_mismatch` with the empty windows named; per-chunk ledger
entries live in `params.chunk_outcomes[]` and summary counts in
`params.chunk_accounting`. Two flag prefixes distinguish the cause:
`empty_chunk:` (payload carried nothing — causes indistinguishable) and
`empty_chunk_after_window_filter:` (payload carried rows, none inside the
half-open window). `coverage_notes` spells out the disagreement in words.

The mismatch is reconciled against `parts_written + fully_suppressed_chunks`,
so a chunk that found nothing new because everything was already stored is not
counted as a gap — only a chunk that yielded no new observation at all is.

## Overlapping re-extraction is deduplicated at row level

Manual extraction on a short recurring cycle overlaps windows by design (10-day
retention leaves no room for gap-free scheduling), and ADR-0003 asserts that
overlapping pulls are "cheap and idempotent to re-pull". That claim was false
until 2026-10-23: two real runs (9 parts / 39 rows, then 3 parts / 12 rows)
stored 51 rows for 39 distinct observations — 12 duplicates, 0 genuinely new
rows — while the second manifest recorded `quality_flags: []`, so it looked like
a clean, fully productive run even though the store had grown by ~31 %.

`extract_ha.py` now compares every candidate row against what is **already
stored** before writing:

- **Identity** is `(entity, last_changed, last_updated, state, attributes_json)`
  — the five `RAW_ENUM_STATE` columns that describe what Home Assistant recorded.
  `extraction_id`, `source_window_start` and `carry_in` are excluded: they describe
  the pull, not the observation. `extraction_id` is a fresh UUID per run, which is
  precisely why the content-addressed no-clobber store could never recognise two
  overlapping parts as duplicates — some of those part files were byte-identical
  except for that one column. Timestamps are compared as whole microseconds since
  the epoch, so a one-microsecond difference is never collapsed.
- **Prior coverage comes from the part files on disk**, not from manifests and not
  from window arithmetic: a row physically present is a row that must not be
  written twice, and a run that died after writing some parts left those parts
  behind. Manifests are scanned only to report provenance — which parts a successful
  run claimed, which are orphans.
- **The requested window is never narrowed.** Chunk boundaries stay a deterministic
  function of `[start, end)` so carry-in anchoring, part naming and part content all
  remain reproducible; dedup happens per row on top of that.
- **Nothing already stored is touched.** Dedup means not writing a duplicate —
  never rewriting, appending to, or deleting an existing part.

Accounting is recorded per chunk in `params.chunk_outcomes[]` and in totals in
`params.row_accounting`: `raw_rows` (what the response carried), `rows_seen`
(candidates surviving carry-in detection, the half-open filter and intra-chunk
dedup), `duplicate_rows_suppressed` (already present, not re-written), and
`new_rows` / `rows_written` (identical, because a new row is always written — a
failing write aborts the run before any manifest exists). `params.prior_coverage`
records what was scanned: parts, rows, distinct keys, pre-existing duplicates,
orphan parts and unreadable parts. `params.row_identity` records the key itself.

When any row is suppressed the manifest raises
`duplicate_rows_suppressed:<window>: seen=… already_present=… new=… rows_written=…`
for that chunk plus a `duplicate_rows_suppressed:total:` entry. **This is an
accounting disclosure, not an alarm:** on an intentional overlap suppression is the
expected outcome, each observation stays stored exactly once, and nothing is lost.
It is deliberately distinct in prefix and wording from the genuine-problem flags
(`empty_chunk:`, `empty_chunk_after_window_filter:`, `chunk_accounting_mismatch`,
`no_rows_for_entity:`, `no_rows_extracted:all`). A chunk whose rows were all already
present is marked `fully_suppressed`: no part file, but not a coverage gap, so it
does not raise `chunk_accounting_mismatch` either — and `no_rows_extracted:all` is
keyed on rows *seen*, so a productive overlap never claims that coverage is missing.

Three further disclosures describe real problems rather than intent:

- `carry_in_classification_disagreement:<window>` — a suppressed duplicate would be
  classified as carry-in differently from the copy already stored, which means the
  two runs' chunk boundaries did not line up. The stored row is kept as-is; check
  the chunk width and window start.
- `duplicate_rows_already_stored:<n>` — the prior parts themselves hold a logical key
  more than once, the residue of pre-dedup overlaps. This run reports the count and
  repairs nothing.
- `prior_part_unreadable:<part name>: <error type>` — a damaged part contributed no
  keys, so rows it holds may be written again. Duplication is the acceptable failure
  mode; losing not-re-extractable history is not. Only the part *name* is recorded,
  never its path.

**Idempotence holds:** a re-run of a window that is already fully stored writes zero
new parts and zero rows, discloses the suppression counts, and raises neither
`no_rows_extracted:all` nor `chunk_accounting_mismatch`. Covered by
`tests/test_extract_ha.py::TestCrossRunDedup`, including the mis-aligned-chunk case
where the tail chunk's window differs from the run that stored its rows and still
duplicates nothing. Idempotence is exact when the chunk width stays the same across
runs: carry-in rows are anchored to the chunk start (unchanged, deliberate behaviour),
so a run with a different `chunk_seconds` also synthesises carry-in rows at new anchors
— genuinely different rows, which are written, not deduplicated. Keep the chunk width
constant and overlapping pulls cost nothing.

**The 12 rows already duplicated in the private data dir** (manifest `1ec3085f…`,
overlapping `750bce0e…`) were not — and will not be — removed by this package. They
were inert because `build.py` has no HA reader at all, and they stay inert for a
consumer that does exist: the read-side `ha-states` reader (see
[§`ha-states`](cli.md#ha-states)) **collapses them at read time** on exactly the identity
described here, rather than rewriting immutable history. Two things follow. First,
the read-side rule was mandatory for any HA reader regardless of when the store
is cleaned, and it is now implemented: dedup on the same row identity, exactly as the Prometheus path collapses
`(series_key, ts, value)`. Second, if a physically clean store is ever wanted, either
revert the whole contributing run (its manifest together with the parts that *only*
that manifest claims, after verifying every one of their keys also exists in another
part, and after a snapshot) or rebuild into a fresh data directory. Never rewrite a
part in place, and never delete a part while its manifest still claims it — `validate`
checks manifest part hashes against the files on disk, so a half-revert breaks
validation instead of fixing it.

## `source_window_start` / `carry_in` flags

Both fields are preserved in the raw Parquet for every HA row. `carry_in=True`
marks rows whose `last_updated` was at or before the chunk start (not a real
transition). Consumers must filter on `carry_in=False` before treating
`last_changed` as a real event time.

Both are provenance about the *query*, not about the observation, which is why
neither is part of the dedup identity above: `source_window_start` is anchored to
the chunk start, and `carry_in` is derived from it. That anchoring is what makes
carry-in rows collapse correctly on re-extraction — the same chunk start produces
the same synthetic row, so an overlapping re-pull suppresses it like any other
duplicate rather than inventing an appliance event per run.

## Battery: findings of the commissioning test (2026-11-03)

A supervised test of the Marstek Venus E V3 behind Omnibattery v1.5.0 on the commissioning evening (backup
switchover, an 800 W charge, a discharge, HA restart and kill) left the issues below. The measured facts that
are now configuration (AC power sign, AC-side counters, commissioning instant) are in `config/service.yaml`
and the [regime log](components/regime-log.md); the live-control consequences are in
[ADR-0007](adr/0007-live-battery-control.md#commissioning-findings-2026-11-03).

### The PD target is bounded by the system caps while the power limits are on

With `switch.omnibattery_system_power_limits` on, Omnibattery bounds `number.omnibattery_pd_target_grid_power`
to `[-system max discharge, +system max charge]` (-800..+1000 W with the caps 800/1000 W on the test socket),
not to the batteries' ±2500 W. The actuator reads the entity's live `min`/`max` attributes and never turns the
power limits off; the discharge mapping turns them on. So every charge after the first discharge (and today,
with the owner's caps left on) gets `min(house load + P, import_cap_w, system max charge)`: the charge is at
most `system max charge - house load` (also capped at the system max charge itself), and **zero** once the
house load reaches the system max charge, since the discharge switch is off. Nothing fails: the target is in
range, the readback confirms it, the guard passes and the heartbeat runs; only `clamped: true` in the
`actuation/` record and the gap between desired and observed battery power show it.

This is the **pre-go-live state** (battery on the temporary test socket, caps 1000 W charge / 800 W
discharge). The **go-live configuration** (owner decision) sets both system caps to the battery's rating:
`number.omnibattery_system_max_charge_power` = `number.omnibattery_system_max_discharge_power` = **2500 W**,
so the PD target is bounded to ±2500 W, as ADR-0007 decision 4 assumes, and the charge is at most
2500 W − house load. Discharge above 800 W also needs **Premium mode** in the Marstek app (the firmware limits
discharge to 800 W without it). The planner (`config/tariff.yaml` `battery.power_kw: 2.5`) and the actuator
(`actuation.max_discharge_cap_w: 2500`) already assume 2500 W both ways, so the owner must enable Premium at
go-live; without it a discharge intent above 800 W is under-delivered by the firmware, which the actuator
cannot see (the cap it writes is in range). No code change is planned for this. Turning the power limits
off in charge mode or writing the system max charge from the service stays an owner decision (it removes the
owner's own cap and needs an ADR-0007 amendment). The cut is visible in `dry_run` and `live` as `battery_optimizer_actuator_clamped_watts`: the
planned battery power the last tick could not request (0 when nothing was cut; see
[service metrics](service.md#metrics) for the alert).

### Planning from the SOC entity checks availability and liveness, not age

Omnibattery reports the SOC only on change and HA does not refresh `last_reported` for an unchanged value
(verified 2026-11-03, ADR-0007 decision 6), so with the old 900 s age test an idle battery's SOC looked stale
after 15 minutes and the planner refused to plan (`soc_stale`); in `live` that would also have blocked the
first charge out of idle. When Modbus fails Omnibattery keeps the last SOC instead, so the age test protected
nothing. Resolved: `freshness_s.battery_soc` is `null` by default (availability only: present, not
`unavailable`/`unknown`, numeric, within 0..100 %), as the actuator's `actuation.freshness_s.battery_soc`, and
the planner also requires `actuation.entities.battery_liveness`
(`sensor.omnibattery_non_responsive_batteries`) to read exactly `None`, the actuator's
`battery_unresponsive` check; any other state refuses to plan with `soc_stale`. With
`planning.soc_source: entity` that sensor is tracked in every mode. A number in `freshness_s.battery_soc`
restores the age test. The committed config now uses `soc_source: entity`.

### Idle battery counters voided a live slot's gross load

With the battery mapped, a slot record's gross load needs both AC energy counters at both slot edges. The
observer took an edge value only if it was no older than `observation.counter_max_age_s` (300 s), but
Omnibattery reports the counters on change only (like the SOC; seen at go-live, 2026-11-03: an idle
battery's counters keep an old `last_reported`), so the idle direction's counter was always older than
that, and one unknown counter voids both: from go-live every battery-mapped slot had
`battery_charge_kwh`, `battery_discharge_kwh`, `gross_load_kwh` and the counterfactual cost `null` (not
wrong), also while discharging. The grid import counter had the same flaw whenever the battery held the
import at zero. The same behaviour made the counters look stale in `/status` and
`battery_optimizer_input_stale` under the 900 s they inherited from `freshness_s.grid_energy`.

Resolved in two steps. `freshness_s.battery_charge_energy` / `battery_discharge_energy` are `null`
(availability only) by default, as `battery_soc`, and a number restores the age test. At a slot edge the
value is the last reading at or before the edge, used when the entity is available and the HA session was
in sync at the edge (from the applied `get_states` to the disconnect, backed off by the heartbeat interval
plus timeout); an edge before the first sync after a start or inside a disconnection stays unknown. The
battery counters and the SOC add their `freshness_s` age test at the edge only when it is a number; the
grid counter has none. So the slot that contains a restart has no start SOC or counters.
`observation.counter_max_age_s` is gone (ignored if still present). Slot records written before the edge
fix was deployed keep the `null`s; the Prometheus history was never affected (it samples on every scrape),
and slots that end before `battery.commissioned_at` use the grid counter alone.

### The PD loop oscillates; the discharge margin was too small

Omnibattery's PD loop swings by about ±150 to 200 W on a ~2 s period. With the original 50 W
`discharge_margin_w` the grid went to -10..-94 W during the discharge test (Shelly `total_returned` stayed
0.0 Wh). The config then used 200 W; the code default stays 50 W.

**Deployed value 100 W from 2026-11-05, 50 W since 2026-11-12 (owner decision).** 2-second HA grid samples over about 17 h of live discharge on 2026-11-04/05 at the 200 W target had a median of 192 to 195 W, a 1st percentile of 131 to 151 W and were below 0 W in 0 to 0.04% of samples; replaying 100 W on the same data gives about 0.2% of time below zero and about 1 Wh/day of export. Export is alerted from the
Shelly's device-integrated returned-energy counter (homelab alerts `BatteryGridExport` and
`BatteryGridExportSustained`), not from the 2 s samples. A smoother Omnibattery PD tuning profile (owner
setting) would allow a smaller margin still.

**Analysis 2026-11-06: no PD defect.** 66 h of 2-second data at the baseline settings showed a steady discharge
error std of about 24 W and no limit cycle. Export comes almost only from load-down steps while the battery is
pinned at its per-slot cap, because of 1 to 4 s of dead time (the grid meter's update lag, the wait for the next
cycle, Modbus and inverter); gains cannot remove it. On 2026-11-06 09:30 UTC the owner changed
`pd_min_cycle_interval` 1.0 -> 0.5 s and kp 0.35 -> 0.40 ([regime log](components/regime-log.md)). The full
settings log and the evaluation criteria are in the homelab deployment doc, section "Omnibattery PD controller
settings log".

**Correction 2026-11-07.** The first analysis blamed the feedforward's 2-sample confirm for the load-down dead time. A
load-down is corrected by Omnibattery's `_apply_discharge_ceiling` guard (`control/residual_load.py`, Omnibattery
1.5.1b1), not by the feedforward: after the rate limiter it caps the discharge at grid + battery AC power - target, and
removes a step in one cycle (three events matched its prediction within 1 to 2 W). kp, kd and `max_power_change` do not
decide load-downs. A cycle runs on every Shelly update plus a 2 s timer; because the timer resets the throttle clock, an
update dropped inside `pd_min_cycle_interval` waits up to about 2 s (about 50% of updates at 1.0 s, about 25% at 0.5 s).
Without the guard, cutting 1.4 kW takes 5 to 6 cycles, about 10 to 12 s.

**Interim verdict on the owner's change, 2026-11-07: keep, no revert criterion hit.** Oscillation 0 s after the change
(6 episodes before, longest 120 s); 4 export episodes, longest 2.0 s, largest 0.20 Wh; `non_responsive_batteries`
`None` throughout; maximum import while charging 4563 W against the 4700 W limit, but only about 0.9 h of charging, so
weak evidence; steady 60 s std median/p90/p99 of 10/16/30 W after against 12/29/54 W before. The 7-day review is due
around 2026-11-13. Meter timing (the Shelly's mean update interval 1.69 s, dropouts of 12 to 35 s about 20 times
between 2026-11-03 and 11-05 and none since the Home Assistant restart on 11-05 17:18 UTC, during which Omnibattery
holds its last command) is in the homelab doc.

**Export expected with load-following (0.15.0).** With the cap raised, a load-down step leaves a peak export of about
the step minus 100 W, 1.3 to 1.8 kW for about 2 s: 1 to 2 Wh per event, 2 to 10 Wh per evening, a negligible cost. A
load drop during a Shelly dropout is the rare worst case, about 15 Wh. This exceeds the 0.5 Wh per-episode revert
criterion and may trip `BatteryGridExport` (5 Wh/24 h); the owner chose to keep that alert at 5 Wh. An optional owner
lever is `pd_min_cycle_interval` 0, which cuts about 15 to 20% of the export at the cost of more Modbus traffic.
**Open:** whether the grid registration is "self-consumption without surplus" (zero export required; RD 244/2019,
UNE 217001-IN). Check with the installer, as part of
[TODO-0.6](planning/home-battery-optimizer-implementation.md).

**Measured 2026-11-12 to 11-17 (margin 50 W from 2026-11-12, value-based load-following live).** Daily export from the
Shelly's returned-energy counter was 5.6, 5.3, 0.4, 8.5, 16.9 and 65 Wh, 98% of it while load-following was engaged.
The 65 Wh day (2026-11-17) was mostly one 30-minute discharge slot in which an appliance on circuit 1 cycled about
2.3 kW on and off every minute: about 45 Wh in that slot, 22 Wh in its worst 15-minute window, which fired the critical
`BatteryGridExportSustained` alert. The export costs about EUR 0.01 a day against about EUR 0.04 a day of
load-following value. **Owner decision 2026-11-18: accepted**; the homelab alerts are raised to `BatteryGridExport`
30 Wh/24 h (from 5) and `BatteryGridExportSustained` 40 Wh/15 min (from 10) ([regime log](components/regime-log.md)).
The installer check of the grid registration (TODO-0.6) **stays open**. Consequence: `BatteryMarginCanBeLowered`
(export at most 7 Wh/week) cannot fire while load-following exports at this level, so the margin step-down of the
[tuning plan](planning/discharge-margin-tuning.md) is parked at the owner's 50 W.

### The battery holds its last command when Home Assistant is down

On a clean HA restart (40 s down) and a forced pod kill (23 s down) while discharging, the battery kept
discharging at about 700 W and the grid stayed steady: it does **not** go to standby, and Omnibattery does not
set it to standby on shutdown. On start Omnibattery re-took control with the switches persisted (a brief dip
to about 190 W). A longer outage (about 10.5 minutes, HA stopped while discharging) gave the same result: the
battery held about 620 W of discharge for the whole outage (read directly over Modbus, a probe that only works while Omnibattery is the battery's single Modbus TCP client: the
battery accepts one client and refuses others, so such a read competes with Omnibattery), with no firmware
timeout and no standby; Omnibattery resumed control at once when HA came back. So there is **no device
timeout of at least 10 minutes**, and the HA watchdog and the service's safe idle cannot stop the battery while
HA is down: during an outage it neither follows the house load (a discharge can export when the load drops)
nor backs off a charge on a load step (the import cap is not regulated). Live mode needs a failsafe that does
not depend on HA. See ADR-0007.

### Periodic full charge: what the installation does not expose or has not shown yet

[Plan](planning/periodic-full-charge.md), [scheduler](service.md#periodic-full-charge-the-scheduler). Off by default.

- **No weekly-status entity.** `sensor.omnibattery_weekly_full_charge_status` (idle, disabled, charging, complete,
  with a completion reason) exists only when the weekly feature is enabled while the integration loads, and
  toggling the switch does not reload it, so it is not in this installation's registry. The scheduler does not
  depend on it: a run is acknowledged by `integration_status == weekly_full_charge`, completed when that status
  leaves (or SOC 100, or `top_hold_timeout_min`), and counted only by a new `last_balance_read`.
- **Guard conflict, solved with a condition.** During a weekly run `integration_status` is `weekly_full_charge`,
  which the unmodified guard holds as `integration_unhealthy` safe idle for the whole run (the battery would never
  charge). The guard accepts it only while the service's directive is armed for today. The flip side: if the
  weekly switch is on and the day matches while the service has no armed directive (the owner flipped it by hand, or
  the service restarted and has not stepped yet), the battery holds safe idle until the service drives the switch off.
  The runtime passes no directive until its first step after a Home Assistant sync, so a restart does not disarm a
  running run, but it also does not take part until it has stepped.
- **Not measured yet.** The order of Omnibattery's balance reading and the weekly switch going off (the settle hold
  keeps the switch on until the reading arrives or 300 s; the amendment asks to verify this on the supervised run),
  the time from completion to the reading, and the taper timeline. The `delta_trend` vocabulary is taken from
  Omnibattery's documentation (`rising`, `stable`, `falling`); any other text (or an unavailable sensor) never selects
  the long green cadence.
- **Feature `shadow` beside live control.** `full_charge.mode: shadow` (default) simulates the feature without
  touching the real control path (no target plan, no directive, entities refused by the guard). A simulated run
  therefore never exercises the arming writes, the guard's `weekly_full_charge` acceptance or the settle hold; only
  the supervised live run does.
- **Dwell on the day.** The high-SOC dwell cost (`planning.high_soc_cost_eur_per_kwh_h`, amendment A5) applies to
  the committed target plan too, so the checkpoint moves towards the expected discharge; with it at 0 (the shape
  of the plan before that change) the checkpoint sits at the end of the cheapest block. The config refuses a
  `shortfall_penalty_eur_per_kwh` that the dwell cost over the longest horizon could outweigh.

### Omnibattery upgrades: what to check

Learned from the 2.0.1 upgrade (2026-12-22):

- **HACS only replaces the files; the old version runs until Home Assistant restarts.** The `version` in `manifest.json`
  is the installed one, not the running one. The config entry version in `.storage/core.config_entries` shows whether a
  migration ran (16 before, 22 after).
- **Read the source diff before the restart**, not only the breaking-changes list: the 3-day skip below was further down
  the release notes. A migrated config entry cannot go back without a snapshot from before the restart.
- **After the restart wait for the sensors.** The numbers and switches came back about 10 s before
  `integration_status` and `non_responsive_batteries`; until then the actuator reports `safe_idle_failed` and readback
  timeouts, which clear by themselves.
- **`integration_status` can be wrong for some minutes after a restart.** It read `charging` for about 4 minutes while the
  battery discharged 1012 W with `allow_charge` off: Omnibattery starts its PD state from the grid error, not from the
  battery's power, and corrects it when the load leaves the deadband (1.6 has the same code). `sensor.venus_ac_power` is
  the truth.

### Omnibattery 2.x may skip a full-charge retry

Status: **possible, not observed; no code change (2026-12-22).** Found by reading the v2.0.1 source.

Omnibattery 2.x skips the weekly run of a battery that read SOC 100 on one of the 3 days before the target day. If a
run reaches 100 but no balance reading arrives within `settle_timeout_s` (300 s), the scheduler records
`failed_reached_unmeasured` and may retry the next day. Omnibattery would skip that retry: `integration_status` never
becomes `weekly_full_charge` and the run ends `failed_unacknowledged`. Three failures in a row pause the rule for
`failure_pause_days` (5). The effect is false alerts and a delayed full charge, no harm to the battery.

Up to 2026-12-22 no run had failed: the only completed live run (2026-12-05, on 1.6) got its reading about 10 s before
it was recorded `done`.

- **How to recognise it:** in `service/v1/full_charge/`, an outcome `failed_reached_unmeasured` followed within 3 days by
  `failed_unacknowledged`.
- **Fix if it happens:** in `service/full_charge.py` `_may_try`, wait 3 more days after a failed run whose
  `soc_peak_pct` is 100.

### Omnibattery `backup_mode` and the backup off-grid threshold

Status: **closed 2026-11-12, not a bug: configuration. `number.venus_backup_offgrid_threshold` stays at 500 W
(intended permanent setting). The supervised grid-loss test is open, reframed to verify outage behaviour with
500 W.**

**Omnibattery 2.0 removes the threshold (contract read from the v2.0.1 source, 2026-12-22).** The upgrade deletes
`number.venus_backup_offgrid_threshold`: a load on the backup port no longer takes a battery out of automatic
control, and only a Huawei inverter can still report `backup_mode`. The incident below cannot recur there and there
is nothing to configure. As with 500 W, an outage does not show in `integration_status`, so the grid-loss test stays
open. The rest of this section applies to 1.6 and earlier.

**Upstream clarification (2026-11-12, maintainer ffunes on ffunes/Omnibattery#660).** The threshold is a
configuration knob, not a workaround. Omnibattery's `backup_mode` exclusion is designed for whole-house backup,
where all of the battery's output goes through the uncontrollable backup (off-grid) port and Omnibattery must not
try to control it through PD. For a permanent small load on the backup port (a server, a fridge) the threshold is
meant to be set above that load; even the maximum (2500 W) is fine and only means the battery is never excluded.
This is by design and brand-specific fixes are not wanted: our upstream PR ffunes/Omnibattery#861 (exempt inverter
states Charge 2 and Discharge 3 like Bypass 6) was closed after that explanation. Omnibattery v1.6.0 (installed
2026-11-10) also contains #723, the race fix for the latch after a grid return.

**Incident 2026-11-11/12 (the threshold set back to 50 W).** Times UTC.

- 22:17: threshold 500 -> 50 W; a 20-minute passive check in idle Bypass passed.
- 22:45:00: the optimizer started a planned grid charge (allow_charge on, PD target 2120 W). The inverter left
  Bypass and the servers' 220 to 280 W on the backup port exceeded 50 W, so Omnibattery entered `backup_mode`
  (about 22:45:30) and kept refreshing its 5-minute cooldown. The guard (`integration_unhealthy`) held safe idle
  and turned allow_charge off at 22:45:30, but **Omnibattery skips all power writes while a battery is excluded,
  so the last command kept running**: a fixed 533 W charge for about 8 h with allow_charge off (SOC 20% to 100%,
  stopped by itself at full, about 06:44).
- 06:50:00: the status had returned to `balanced`, the guard passed for one tick and the optimizer started a
  discharge (PD 100 W); `backup_mode` again at 06:50:30 and a fixed discharge of about 110 W with allow_discharge
  off (SOC 100% to 85%) until the owner set the threshold to 500 W at 12:04:44. The latch cleared between 12:10:07
  and 12:10:27 (remaining cooldown) and the actuator resumed (write at 12:10:18).
- `BatteryOptimizerActuatorSafeIdle` fired. The optimizer behaved as designed (the guard refused the plan); it
  cannot stop the battery while Omnibattery ignores writes.

**Decision.** 500 W is the intended permanent setting (servers about 220 to 280 W on the backup port, margin for
growth). Do not set it back to 50 W. If the permanent backup-port load grows, the threshold must stay above it with
margin (maximum 2500 W).

**Consequences.**

- With the threshold above the backup load, a grid outage with only the servers on the backup port does not change
  `integration_status` to `backup_mode`, so the guard's `integration_unhealthy` check does not see the outage
  through that signal. How the optimizer behaves during a grid outage with this setting is **not verified**.
- **Open (owner's choice of date):** a short supervised grid-loss test that verifies the outage behaviour with
  500 W (what the status, the guard and the battery do on loss and after the return). It no longer validates 50 W.
- Operational note: `integration_status` at `backup_mode` with the grid present means the backup-port load
  (`sensor.venus_ac_offgrid_power`) exceeds the threshold while the inverter is out of Bypass; while a battery is
  excluded Omnibattery leaves the last power command running even with the allow switches off.

The changes and their times are in the [regime log](components/regime-log.md).

## Planned discharge is not delivered (planner bound enabled since 0.14.0, monitoring)

Status: **fix implemented 2026-11-05; code default off, enabled in the deployed config since 0.14.0 on 2026-11-05
(margin 100 W). Open, monitoring**: the issue stays open until the evening-discharge data confirm the shortfall
is gone.

**Symptom.** The "Final plan energy not delivered" panel of the `battery-model-actuation` dashboard showed a
large discharge shortfall over the first 24 hours of live control.

**Diagnosis.**

- Most of the first reading is an artefact. The planner's shadow counters ran before live control started
  (2026-11-03 22:45 UTC) with the battery not under control, so they count planned discharge nothing delivered.
  It leaves the 24 h window after the first live day.
- The real live shortfall (the morning discharge window) has two causes, both by design or forecast:
  - **No export.** Discharge is at most the house load, and the house used less than the plan assumed. The load
    forecast ran high, visible as bias on the `battery-load-forecast` dashboard.
  - **Import margin.** `actuation.discharge_margin_w` (200 W at the time; 100 W from 2026-11-05, 50 W since 2026-11-12, owner decision) keeps that much
    grid import while discharging, so
    at a house load of a few hundred watts only the load minus the margin can be discharged.
- Not involved: the per-slot discharge cap (`number.omnibattery_system_max_discharge_power`) was above the
  house load and not binding, and the device limits (2500 W) were never reached.

**Fix (implemented 2026-11-05, code default off, enabled since 0.14.0).** `planning.discharge_margin_bound: true` bounds each slot's
planned discharge in the solver at `max(0, forecast house load - actuation.discharge_margin_w)`: the no-export
row of the LP becomes `discharge[t] - charge[t] <= max(0, load[t] - margin * h)` (`oracle.solve_oracle(...,
discharge_margin_kw=...)`), so the plan stops promising energy the actuator cannot deliver. One knob: the margin
is `actuation.discharge_margin_w` (100 W from 2026-11-05, 50 W since 2026-11-12, owner decision), read by the planner when the switch is on, and the day-ahead
and final plan share it (the same solve). Off, the model, the plans, `inputs_hash` and `config_hash` are
byte-identical to before; on, the value joins both hashes. Enabled in the homelab `service.yaml` since 0.14.0 on
2026-11-05 ([regime log](components/regime-log.md)); compare the "Final plan energy not delivered" panel and the
share below before and after. It does not touch the load-forecast bias: if the bias persists,
recalibrate the load forecast ([battery-load-forecast](components/battery-load-forecast.md)) as well.

**Evening finding (2026-11-04 to 11-07) and second fix (code default off).** The evening peaks reach 1.5 to 1.9 kW,
mostly a 30-minute heat-pump hot-water cycle of about 1.4 kW that the forecast places an hour off since the end of
summer time (a clock-change artefact that corrects itself around 2026-11-22, see
[battery-load-forecast](components/battery-load-forecast.md#live-review-2026-11-07)), while the discharge cap is the plan's power (about 1 kW): only 64% of the planned evening discharge was delivered (84% was deliverable at the measured load; of the gap, about 60% came from the cap and 40% from the margin and control tracking); the battery ended
every evening at 40 to 49% SOC. `actuation.load_following` raises the cap to 2500 W in discharge slots while the
measured SOC is at or above the plan's end-of-slot SOC ([service](service.md#load-following-discharge)); off in the
code default, enabled in the deployed config with release 0.15.0 on 2026-11-07 (owner decision, regime log).

**Third fix (2026-11-11, code default off): value-based floor.** The plan-SOC floor of the rule above still limits
each slot to the energy the plan budgeted from the load forecast (frozen at local midnight and wrong by slot, too low
at 18:00 local and too high at 19:00), so energy was held back when the house needed it at peak prices and used
later at lower prices. `actuation.load_following.floor: storage_value` raises the cap while the slot's price less
the wear cost is at least the plan's marginal value of stored energy plus a margin
([service](service.md#storage-value-floor), [ADR-0007 amendment](adr/0007-live-battery-control.md#amendment-2026-11-11-value-based-load-following));
in a one-week replay it closed most of the gap to a perfect load forecast. The owner runs it live directly to measure
the real value: `increase(actuator_load_following_extra_value_eur_total)` and the extra kWh counter give it, and the
review of the criteria below reads it next to the plan-SOC rule's period. It does not touch the load-forecast bias.

**Decision criteria, after about 7 days of live data** (live days only, excluding the pre-live artefact):

- daily planned against actual discharge;
- load-forecast bias per slot in the discharge hours;
- the share of the shortfall that falls in slots where the planned discharge exceeded
  `forecast house load - discharge_margin_w`.

If the shortfall remains after the bound, the bias dominates: recalibrate the forecast.

**Finding 2026-11-05 evening (margin 100 W, bound on).** Grid below 0 W for 8 s and about 0.3 Wh exported;
2.45 of 3.28 kWh of planned discharge delivered. 30 s samples show `number.venus_set_discharge_power` equal to the
per-slot cap whenever the load allowed, with no temperature or actuator derating. The gap is load below forecast:
the evening peak was forecast about 1 h late and overestimated. Lesson: 15-minute means mix load-limited and
cap-limited minutes, so do not infer an actuator shortfall from them. Next review about 2026-11-11 (7 live days).

**Weekly performance reviews (2026-11-11 and 2026-11-18, read only).** Method: the realised saving is the sum over
1-minute samples of the pre-tax PVPC price times (house load minus grid import), with no export credit. The bound is the
repository's `oracle.solve_oracle` with perfect foresight on the 15-minute actual load and price, the `tariff.yaml`
battery spec, a throughput cost of 0.01 EUR/kWh and the terminal SOC fixed to the start SOC. The "deployed-model" bound
adds the margin (50 W), the high-SOC cost (0.90, 0.01) and the soft cap (1.5 kW, 0.005).

| Week | Realised | Bound (deployed-model) | Capture (deployed-model) |
|---|---|---|---|
| 2026-11-04 to 11-10 | EUR 2.75 | EUR 3.79 (3.60) | 72% (76%) |
| 2026-11-11 to 11-17 | EUR 4.02 | EUR 5.00 (4.92) | 80% (82%) |

- **2026-11-04 to 11-10.** The battery ended the week 20 SOC points lower than it started; with a fair terminal (end at
  20%) the bound is 3.99 (3.80) and the capture 69% (72%). The same-week estimate of 2026-11-11 was EUR 2.90 realised
  against about 4.06, about 71%. **Caveat:** per the homelab git history the deployed config had no discharge margin bound,
  no load-following, no dwell cost and no soft cap from 2026-11-08 15:01 to 2026-11-11 16:36 (+01:00), so this week mixes
  two regimes ([regime log](components/regime-log.md)); the pod rollout times were not read.
- **2026-11-11 to 11-17** (value-based load-following live, margin 50 W from 11-12). Start and end SOC were about equal.
  Load-following added 4.2 kWh worth EUR 0.12 in the week. The remaining gap is dispatch timing: too little discharge at
  the 17 to 19 h peak and energy carried into the late evening and overnight (11-14, 11-15), consistent with the known
  late-evening load-forecast artefact that should correct itself around 2026-11-22
  ([battery-load-forecast](components/battery-load-forecast.md#live-review-2026-11-07)). On 2026-11-12 the battery charged
  4.9 kWh overnight at 0.16 to 0.23 EUR/kWh to 99% instead of in the midday trough at about 0.04 EUR/kWh; the cause is
  **not yet established** and it cost about EUR 0.42 that day.
- **Reserve-floor flapping (0.18.2) confirmed fixed:** allow_charge writes were 6 to 28 per day since the fix, against
  117 in 24 h before.

## Battery losses and idle drain are not in the model

**Correction 2026-11-11 (recorded 2026-11-18): the idle drain below is not supported.** The energy counters give an
all-in AC-to-AC efficiency of about 0.81 between top-of-charge anchors, so an idle drain is at most about 5 W and the
planner's 0.80 round trip is right on aggregate. The 26 to 34 W estimates (2026-11-07 and 11-08) are not supported and
their cause is not established; branch `feature/idle-drain-model` is **not to be merged** with 26 W. The per-leg
efficiencies and their power dependence are not affected. The text below is kept as written at the time.

Status: **open, proposed for the 7-day review (around 2026-11-11 to 11-14).** Live data 2026-11-03 22:45 to 2026-11-07
07:30 UTC (about 80 h) disagree with the model's scalar 0.80 round trip and zero idle draw
([battery-model](components/battery-model.md#calibrated-on)).

- Measured per-leg efficiency about 0.92 charging and 0.90 discharging, about 0.835 round trip. The discharge loss is
  roughly constant at 36 to 47 W (efficiency about 0.86 at 250 W, 0.95 at about 1 kW) and the charge loss is about 25 W
  plus 6.7%, so efficiency depends on power.
- An idle drain: the idle DC power reads about -30 W and seven idle runs of 3 to 6 h show the SOC falling at about
  34 W. The cause is unknown, possibly standby of the backup port. At this duty cycle the all-in round trip is about 0.75.
- **Observed again 2026-11-08 (read only): about 26 W.** The SOC fell from 18% to 15% between 03:30 and 09:45 UTC in
  slots the actuator mapped to idle (mode power 0, no charge or discharge energy) — 3 points over 6 h at 5.12 kWh
  nameplate. The backup port's about 240 to 245 W is AC *output*, which passes through from the grid while idle or
  charging, so it is not evidence of a 245 W DC draw; the source of the drain stays unproven and is not modelled.
- The apparent "missing" energy is these losses, not the servers (flat, about 240 W on the backup port, already in
  the gross load the forecaster learns).
- Proposal: a fixed overhead plus a proportional efficiency, and the drain in the SOC dynamics (battery block of
  `config/tariff.yaml`, `battery.py`, `oracle.py`). Not applied: it re-mints every `dataset_id`.
- **Implementation work (2026-11-08, not merged):** branch `feature/idle-drain-model` adds the 26 W idle drain to the
  battery physics model with maintenance charging at the floor and floor violation detection. All tests pass (4231),
  but advisory review identified edge cases requiring further design: fallback SOC clamping can mask real energy
  deficits, clipping may remove valid ceiling maintenance charge, floor violation handling needs careful specification.
  Not merged; the immediate problem (battery draining below 20%) is solved by the reserve protection deployed in v0.16.0.
  Branch preserved for future reference.
- Control side (code only, **not deployed**): while the measured SOC sits at or below the tariff's floor the actuator
  asks for a bounded recovery charge instead of the planned idle or discharge, because idling does not oppose the
  drain ([ADR-0007 amendment](adr/0007-live-battery-control.md#amendment-2026-11-08-reserve-protection)). It reduces
  the symptom near the floor; it neither models the drain nor replaces the fix above.

## No outage reserve for the servers on the backup port

Status: **open, owner decision pending.** The servers (flat, about 240 W) sit on the battery's backup (EPS) port, but
the planner keeps no state-of-charge reserve for an outage. The 20% SOC floor covers about 3.5 h of them. Adding a
reserve is a planner and cost trade-off that the owner has not decided ([battery-model](components/battery-model.md)).

The reserve protection of [ADR-0007](adr/0007-live-battery-control.md#amendment-2026-11-08-reserve-protection) does
not settle this: it holds the floor the owner already set (the tariff's `battery.soc_window_min`), it does not raise
it and it keeps no extra energy for an outage. Raising the floor, or planning an explicit reserve, remains open; the
protection only changes what a floor that has been reached means (a bounded recovery charge, not an idle that keeps
draining).

## Charge pauses: allow_charge off 25 to 30 s while charging

Status: **open, to investigate.**

**Symptom.** While charging, `switch.venus_battery_allow_charge` went off for about 25 to 30 s several times, with
grid import dropping by 1.4 to 2 kW: 2026-11-04 13:25, 2026-11-05 13:20 and 14:15 UTC.

**Diagnosis.** Not yet explained. Candidates: the import guard or a slot transition.
