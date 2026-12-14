# Component calibration records

Every model, forecast, parameter set and benchmark in this repository holds only for the data and the
plant regime it was calibrated on. These pages record, per component, **what it was calibrated on, what
it assumes and what invalidates it**, so that a change in the house or in a control rule leads to a
concrete recalibration instead of a silent drift. They are the *calibration record*; the forward-looking
roadmaps stay in [`planning/components/`](../planning/components/) and the architecture in
[architecture](../architecture.md#planning-components).

The reason in one sentence: the battery optimizer was validated on load that contains the legacy
cheapest-hours heat-pump behaviour, so once the heat pump runs a comfort schedule (see [ADR-0006](../adr/0006-decouple-heat-pump-comfort-from-battery-price-optimisation.md)) every result that depends on that load is stale until it is recalibrated.

## How to use these pages

When anything changes (a setting in the house, an AppDaemon rule, a sensor, a tariff term, a battery
parameter, the code of a component):

1. **Update the [regime log](regime-log.md)** with the date and the exact change (mark an unverified date
   as such). Planned changes live there too, as `planned`.
2. **Follow the dependency map** below from the changed component to every consumer, and read each
   consumer's *Invalidated when* section.
3. **Recalibrate or mark stale.** Either run the page's *Recalibrate by* command and meet its acceptance
   check, or set the status to `stale` in the table below and on the page, with the date and the reason.
   Never leave a calibrated claim standing on a regime it was not calibrated on.
4. Evaluation windows after a regime change exclude a settling period (28 days for the 28-day load
   forecast) and any alternating-arm field-trial weeks; say so in the result.

A pull request that changes a component or reflects a plant or control change does 1 to 3 in the same
change (rule in [AGENTS.md](../../AGENTS.md)).

## Page template

Every component page has the same sections, in this order, and stays at 30 to 60 lines:

| Section | Content |
|---|---|
| Purpose and owner | What it does; which repository owns it |
| Interfaces | Inputs, outputs, consumers |
| Calibrated on | Data window, plant regime, run id, dataset id, feature-set id, commit |
| Assumptions | Each with an evidence link |
| Invalidated when | Concrete triggers, not general worries |
| Recalibrate by | The exact command or analysis, and the acceptance check |
| KPIs | Per KPI, what it measures and where: the live PromQL or the offline command that exists today, and a "Not yet measured" line for the rest |
| Status | One of the values below, with date |

Statuses: **valid** (calibrated on the current regime), **provisional** (calibrated, but an acceptance
criterion fails or an input is an unconfirmed assumption), **stale** (the regime it was calibrated on is
gone or going), **parked** (deliberately not used), **planned** (not built).

Privacy: relative figures, unit parameters and content hashes only. No costs, savings, absolute household
energy totals, URLs, hostnames, coordinates or station ids.

## Dependency map

```mermaid
flowchart LR
  DATA[data-pipeline] --> OUT[outdoor-temperature]
  DATA --> COP[cop-model]
  DATA --> THERM[thermal-model]
  DATA --> LOAD[battery-load-forecast]
  DATA --> BENCH[system-replay-benchmark]
  OUT --> COP
  OUT --> THERM
  HPC[heat-pump-controller] -->|changes the load| LOAD
  HPC --> COP
  HPC --> THERM
  HPC --> HPF[hp-consumption-forecast]
  COP --> THERM
  COP --> BENCH
  HPF -.optional.-> LOAD
  LOAD --> OPT[battery-optimizer]
  TARIFF[tariff-prices] --> OPT
  BATT[battery-model] --> OPT
  THERMB[battery-thermal] -.planned.-> OPT
  THERMB -.planned.-> BENCH
  BATT --> THERMB
  OPT --> BENCH
  DATA --> MPC[climate-mpc]
  OUT --> MPC
  COP --> MPC
  THERM --> MPC
  HPC -.calibrated on legacy.-> MPC
  BOOST[boost-mode] --> HPC
  BOOST --> LOAD
  BATT --> BOOST
```

| Component | Consumers (stale-propagation targets) |
|---|---|
| [data-pipeline](data-pipeline.md) | every offline result; the shadow service history |
| [outdoor-temperature](outdoor-temperature.md) | cop-model, thermal-model |
| [heat-pump-controller](heat-pump-controller.md) | battery-load-forecast, cop-model, thermal-model, hp-consumption-forecast, system-replay-benchmark, climate-mpc |
| [cop-model](cop-model.md) | thermal-model replay, system-replay-benchmark (only through the legacy replay), climate-mpc |
| [thermal-model](thermal-model.md) | climate-mpc (offline replay and the read-only B2 shadow) |
| [hp-consumption-forecast](hp-consumption-forecast.md) | battery-load-forecast (optional) |
| [battery-load-forecast](battery-load-forecast.md) | battery-optimizer |
| [battery-model](battery-model.md) | battery-optimizer, boost-mode, system-replay-benchmark |
| [battery-optimizer](battery-optimizer.md) | system-replay-benchmark, the future battery actuator |
| [battery-thermal](battery-thermal.md) | battery-optimizer (derate-aware planning, planned), system-replay-benchmark (thermal plant, planned); the service shadow records its predictions |
| [tariff-prices](tariff-prices.md) | battery-optimizer, boost-mode, every `dataset_id` |
| [boost-mode](boost-mode.md) | heat-pump-controller, battery-load-forecast |
| [system-replay-benchmark](system-replay-benchmark.md) | the decisions in the ADRs |
| [climate-mpc](climate-mpc.md) | the B2 shadow records, the B3 comparison after winter and, since 2026-11-18, the optimizer's climate actuator that writes the heat pump |

## Status (2026-11-18)

| Component | Status | Since | One-line reason |
|---|---|---|---|
| [data-pipeline](data-pipeline.md) | stale | 2026-11-03 | Battery commissioned; counters and `battery.commissioned_at` set, the reconstruction's acceptance check needs a week of data (live since 2026-11-03 23:45; the discharge counter includes the backup-port supply, measured); servers moved to the battery backup port (`servers` feature source switched); washer plug reflashed (`washer_plug` ended) |
| [outdoor-temperature](outdoor-temperature.md) | valid | 2026-10-30 | Debiased house sensor, fused series only fills long gaps |
| [heat-pump-controller](heat-pump-controller.md) | stale | 2026-11-18 | Space heating run by the optimizer's climate actuator since about 14:28 local ([ADR-0009](../adr/0009-live-climate-control.md)), legacy cheapest-hours rule retired; DHW stays with `dhw_control`; 28-day settling until 2026-12-16; 2026-12-05: bridge firmware v2 write-path outage 2026-12-04 18:45 to 2026-12-05 07:53 restored, exclude that window ([regime log](regime-log.md)) |
| [cop-model](cop-model.md) | provisional; stale for the new regime | 2026-11-18 | Daily error passes, season error fails; trained on 26 to 28 degC water only, the optimizer now writes 20 to 35 degC |
| [thermal-model](thermal-model.md) | parked; stale for any future fit | 2026-11-18 | C2 UNDETERMINED, no model accepted; the optimizer now writes the water target and heat mode |
| [hp-consumption-forecast](hp-consumption-forecast.md) | provisional (LF-1 stale) | 2026-12-10 | Interface built in process (`planning.heat_pump_plan`, on by default): climate plan's heating electricity plus residual LF-0, offline check only; 2026-12-14: the plan's electricity calibrated online against the measured counter (`calibrate`, on by default); LF-1 replays the legacy rule, retired 2026-11-18 |
| [battery-load-forecast](battery-load-forecast.md) | stale | 2026-11-03 | Learns from reconstructed gross load since commissioning, with real charge and discharge since go-live (2026-11-03 23:45); recheck after the data-pipeline acceptance; 2026-11-18: the optimizer took over space heating, the 28-day window mixes both regimes until 2026-12-16; 2026-11-07: the evening peak about 1 h late is a clock-change artefact (hot-water cycle fixed in UTC), recheck G2 after 2026-11-22; the servers are already in the gross load |
| [battery-model](battery-model.md) | stale | 2026-11-03 | Live since 2026-11-03 23:45 with system caps 2500/2500 W and Premium mode (limits changed again); RTE, SOC window, idle draw still assumptions, now measurable; 2026-11-04: the owner enabled Omnibattery's Temperature Charge Limit (14:10:56 UTC), so charge power above 40 degC is derated and the 2.5 kW power assumption no longer holds in a hot battery ([regime log](regime-log.md), [battery-thermal](battery-thermal.md)); 2026-11-07: RTE and idle draw measured (about 0.835 round trip, about 0.75 all-in with an idle drain of about 34 W), not adopted, proposed for the 7-day review; 2026-11-11 correction: the counters give about 0.81 all-in between top-of-charge anchors, so the drain is at most about 5 W and 0.80 is right on aggregate ([regime log](regime-log.md)); 2026-11-18: periodic full charge live, taper parameters measured on the first supervised run |
| [battery-optimizer](battery-optimizer.md) | stale | 2026-11-03 | 2026-11-18: the load regime changed (optimizer-run space heating, 28-day settling until 2026-12-16); live since 2026-11-03 23:45 (go-live trigger: measured SOC, import-cap adapter, the battery now moves); objective unchanged; recalibrate on measured load after settling; 2026-11-04: plans are derate-blind while the owner's Temperature Charge Limit is on (realised charge can be below the plan above 40 degC; the replan corrects each slot); derate-aware planning is [designed](../planning/thermal-derate-aware-planning.md), not built; 2026-11-07: realised savings 74 to 81% of perfect foresight (58 to 63% with measured efficiencies), no outage reserve for the servers (owner decision open); 2026-11-18: periodic full charge live (`full_charge.mode: live`), first supervised run pending |
| [battery-thermal](battery-thermal.md) | provisional | 2026-11-04 | Fitted on one day (two charges above 1 kW): `tau` 44 min and `T_amb` usable, `k_c` above 1.9 kW and `k_d` not accepted; PR 2 corrected the gain labels (charge 11.0, discharge 6.9 degC/kW); derate curve confirmed only at 48.3 to 50.2 degC; runs in shadow in the service (`planning.thermal`, off by default), not used by the planner; 2026-11-07: shadow `degraded`, cooling (fans) analysis open for the 7-day review; 2026-11-18: the first week of load-following discharges exists, the `k_d` re-read is due, `k_d` stays a prior |
| [tariff-prices](tariff-prices.md) | provisional | 2026-10-30 | Taxes unconfirmed, holidays missing |
| [boost-mode](boost-mode.md) | planned | 2026-10-30 | Rule, thresholds and interlock not built; phase 2 after the comfort controller works |
| [system-replay-benchmark](system-replay-benchmark.md) | valid as recorded (legacy and transferred regimes); stale for the house | 2026-11-18 | Replay B load shape was never the real comfort schedule; the optimizer's plan is now live, neither A nor B |
| [climate-mpc](climate-mpc.md) | stale (offline replay; B2 shadow since 2026-10-31, plan executed since 2026-11-18) | 2026-11-18 | Exploratory model (no thermal model accepted); planned figures are predictions, not outcomes; the live actuator runs on a legacy-calibrated model, 28-day settling until 2026-12-16; 2026-12-03: the plan's valve cap reads the measured thermostat setpoints (heat about 0.59 of measured before, 1.00 after; heat law and prior unchanged, new MPC config lineage) |
