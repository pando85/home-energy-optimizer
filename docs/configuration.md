# Configuration

Environment variables, data directory, Home Assistant authentication and the secrets policy. The per-command
flags are in the [CLI reference](cli.md); the service-specific settings (`config/service.yaml`) are in the
[shadow service](service.md#configuration) page.

## Environment variables

| Variable | Purpose | Default |
|----------|---------|---------|
| `BATTERY_OPTIMIZER_DATA_DIR` | Private dataset store; must be **outside** any git worktree | `~/data/energy-baseline` |
| `BATTERY_OPTIMIZER_CONFIG` | Tariff configuration file | `config/tariff.yaml` relative to the working directory |
| `BATTERY_OPTIMIZER_HA_URL` | Home Assistant base URL | built-in default |
| `BATTERY_OPTIMIZER_HA_TOKEN` | Home Assistant bearer token of a non-admin user; required for HA extraction, `ha-states` and `serve`. Only `serve` in `mode: live` ever writes, and only the allowlisted Omnibattery entities ([ADR-0007](adr/0007-live-battery-control.md)) | unset |
| `BATTERY_OPTIMIZER_HA_TOKEN_FILE` | File holding the token (e.g. a mounted secret); used by `serve` when the variable above is unset | unset |
| `BATTERY_OPTIMIZER_SERVICE_CONFIG` | Shadow service configuration (`serve`, `shadow-report`); `build`, `extract` and the `serve` load history also read its battery counters and `battery.commissioned_at` (a missing file named here is an error) | `config/service.yaml` relative to the working directory |
| `BATTERY_OPTIMIZER_SERVICE_CONFIG_OVERRIDES` | Sparse site overrides layered over the service config (see [Service config overrides](#service-config-overrides)); read by `serve`, `shadow-report`, `climate-shadow-report`, `service-config` and, for the battery counters and `battery.commissioned_at`, `build` and `extract` (a missing file named here is an error) | unset |
| `BATTERY_OPTIMIZER_PORT` | HTTP port of `serve` | `8080` |
| `BATTERY_OPTIMIZER_PROMETHEUS_URL` | Prometheus base URL | built-in default |
| `BATTERY_OPTIMIZER_GIT_SHA` | Build-time commit identity (40-hex, optional `-dirty`) used when git is unavailable | unset (set by the image build) |

`.envrc.example` shows a [direnv](https://direnv.net/) setup without any secret in it.

## Service config overrides

The image ships the base configuration (`config/` of the repository: `service.yaml`, `tariff.yaml`,
`climate.yaml`, `climate-mpc.yaml`) at `/app/config/`, the working directory, so the defaults need no
variable. Site-specific values go in a **sparse overrides file** named by
`BATTERY_OPTIMIZER_SERVICE_CONFIG_OVERRIDES` (or `--service-config-overrides` of `serve`, `shadow-report`,
`climate-shadow-report` and `service-config`). The base is resolved as before (`--service-config` >
`BATTERY_OPTIMIZER_SERVICE_CONFIG` > `config/service.yaml`), then the overrides are deep-merged over it:

- Mappings merge recursively; every other value (scalars, lists, `null`, and `false`, `0`, `""`)
  **replaces** the base value. A list is replaced as a whole, never merged.
- **Every key path must exist in the base file**, otherwise loading fails naming the path (a typo, or a key
  that a new version renamed or removed, must not silently drop a production value). A mapping can only be
  overridden key by key: a mapping against a non-mapping value (or the reverse, for example `null` over a
  mapping) is an error, as is an overrides file that is not a mapping or is empty.
- The merge happens before parsing, so validation applies to the effective values, and `config_hash` and the
  plan `inputs_hash` are computed from them: the same effective config hashes identically whether a value came
  from the base or the overrides. Without an overrides file nothing changes.
- Relative `climate_shadow.climate_config` / `mpc_config` stay relative to the directory of the **base** file.
- `serve` logs one INFO line per override (`config override <path>: <base> -> <value>`), `/status` carries
  `config_overrides: {path: value}` and the metric `battery_optimizer_config_override_info{path}` is 1 for each
  (paths containing `token`, `secret`, `password` or `key` show `<redacted>`). `build` and `extract` read the
  same overrides for `battery.commissioned_at` and the battery counters.
- `battery-optimizer service-config [--service-config PATH] --overrides PATH` loads and validates both,
  prints the applied overrides and the effective `config_hash`, and exits 1 on any error. Run it with the new
  image before a rollout:
  `docker run --rm -v ./overrides.yaml:/o.yaml:ro ghcr.io/pando85/battery-optimizer:<tag> service-config --overrides /o.yaml`.

### Deploying a new version

The homelab keeps **only** a sparse overrides file with the site-specific values (`mode`, `climate_shadow.*`,
`planning.discharge_margin_bound`, `actuation.load_following`, `planning.thermal.mode`, `full_charge.enabled`,
the dwell and soft-cap costs, ...) and mounts it with `BATTERY_OPTIMIZER_SERVICE_CONFIG_OVERRIDES`. A version
bump changes **only the image tag**; never vendor a copy of `service.yaml`. Check the overrides against the new
image with `service-config` first: it fails on a key the new version removed or renamed.

## Development and production locations

### Data directory

All output goes to a private data directory **outside the git worktree**.
Default: `~/data/energy-baseline`. Override with `--data-dir` or `BATTERY_OPTIMIZER_DATA_DIR`. For new work set it to the pulled copy of the deployed store (see below).

The default directory keeps its pre-rename `energy-baseline` name on purpose (it is an existing
immutable store and stored benchmark JSONs embed its path). The legacy `ENERGY_BASELINE_*`
environment variables are still honoured as a deprecated fallback (`DeprecationWarning`); the
`BATTERY_OPTIMIZER_*` name wins when both are set.

### Local copy of the deployed store

Since 2026-10-25 the store of record is the homelab PVC (CronJob extraction plus the shadow service).
`~/data/energy-baseline` is **frozen**: it is the store behind the P0–P4 and PO-A/PO-C evaluation
runs, and adding manifests to it would change its dataset ids. For new offline analysis pull the
deployed store into a separate directory:

```bash
KUBE_CONTEXT=<context> just pull-store            # into ~/data/battery-optimizer-cluster
export BATTERY_OPTIMIZER_DATA_DIR=~/data/battery-optimizer-cluster
```

With [direnv](https://direnv.net/), copy `.envrc.example` to `.envrc`: it already points
`BATTERY_OPTIMIZER_DATA_DIR` at the pulled copy and has a `KUBE_CONTEXT` line to fill in, so
`just pull-store` and every CLI command use the same directory. Switch to the commented
`~/data/energy-baseline` line only to reproduce a recorded evaluation run.

The recipe streams `raw/`, `manifests/`, `analysis/` and `service/` out of the service pod with `tar`
(read-only on the cluster), runs `validate` on the copy and only then syncs it into the target with
mode 0700. Re-pulling is safe: parts and manifests are immutable, the service's append-only logs are
refreshed, and files that exist only locally (your own analysis runs) are kept. The cluster store has
no OMIE prices; run `extract --source omie` against the copy before anything that needs them.

**Climate site file.** The climate loader reads the site coordinates from
`<data dir>/climate/site.yaml` (`latitude`, `longitude`, optional `phi`, the always-open valve share).
It is private, stays in the data dir and is never committed; `pull-store` does not touch it.

The file may also hold `reference_station`, the quoted 5-digit WMO id of the AEMET station used as the
independent outdoor-temperature reference (`reference_station: "<5-digit WMO id>"`). The choice
reveals the site's area, so it lives only in this private file, never in the repository. The station's
hourly SYNOP reports are fetched with `hack/climate_station.py fetch` into
`<data dir>/climate/station/<WMO>/raw/` (one immutable file and manifest per month). Without the key
the climate loader behaves as before and `signals.t_out_source: fused` is refused. See
[Fused outdoor temperature](architecture.md#fused-outdoor-temperature-stationpy-toutpy).

*Attribution:* the station data is "Fuente: AEMET (via Ogimet)": AEMET's synoptic observations,
served by Ogimet (<https://www.ogimet.com/cgi-bin/getsynop>). Ogimet's terms are not known, so fetches
are monthly, at least 5 s apart and never repeated for a stored month.

**Code identity without git (container images).** Lineage records the commit via
`git rev-parse HEAD`. Where git is unavailable, set `BATTERY_OPTIMIZER_GIT_SHA` at build time to a
40-character lowercase commit SHA (optionally suffixed `-dirty`); it is used only when git cannot
answer, a malformed value raises `ValueError`, and with neither the identity is the
`nogit@battery-optimizer==<version>` sentinel.

**Development (this repo, local runs):** data lives under `/tmp/opencode/energy-baseline`
(chmod 0700, ephemeral, wiped on reboot). Used for first-extraction milestones and
offline tests. All files written with mode 0600, dirs with 0700.

**Production (planned):** data moves to a cluster PVC (e.g. `openebs-zfspv` on prusik)
with the same directory layout and permission model. Migration is a `rsync` + a
`--data-dir` flag flip; the package code is location-agnostic.

### Passive archives of the resident service

With the `archive:` section of `config/service.yaml` enabled, `serve` appends two private, append-only
archives under `<data dir>/service/v1/`: `pvpc_snapshots/date=YYYY-MM-DD/pvpc_snapshots.jsonl` (every
state change of the PVPC price sensor, raw attributes included) and
`weather_forecasts/date=YYYY-MM-DD/weather_forecasts.jsonl` (the hourly Home Assistant weather forecast,
fetched with `weather.get_forecasts`). Files are `0600`, directories `0700`, partitioned by UTC day.
There is **no retention yet**: nothing prunes them. Keys, record schemas, metrics and failure behaviour:
[shadow service](service.md#passive-archives). The weather fetch is the only Home Assistant service call the
service can make; the token otherwise stays read-only.

### Climate shadow of the resident service

With `climate_shadow.enabled` in `config/service.yaml`, `serve` runs the track-B2 climate shadow hourly and
appends its records under `<data dir>/service/v1/climate_{decisions,scores,days,models}/`. It needs, in the
data directory, the prior written by `hack/climate_shadow_prior.py`
(`analysis/v1/climate-shadow/priors/<id>/prior.json`, named by `climate_shadow.prior`) and the private
`climate/site.yaml`, and, next to the service config, `climate.yaml` and `climate-mpc.yaml` (paths relative to
the service config's directory). No new variable or credential: it uses `BATTERY_OPTIMIZER_PROMETHEUS_URL`
and the read-only token, and reads three optional HA helpers of the homelab comfort controller. Set
`climate_shadow.go_live` on its go-live day (production: `"2026-11-18"`, the optimizer's switch to live).
`climate_shadow.room_spike_guard` (on by default: `max_rise_k`, `window_minutes`, `release_k`,
`max_hold_minutes`, `memory_minutes`) filters cooking spikes out of the decision's room temperatures. Keys and
ops: [shadow service](service.md#climate-shadow-track-b2).

`climate_shadow.vacation` ([ADR-0010](adr/0010-vacation-mode.md), on by default) reads the owner's two
`input_datetime` helpers, read only:

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | `false`: the helpers are not read, no vacation ever applies |
| `start_entity`, `end_entity` | `input_datetime.climate_vacation_start`, `input_datetime.climate_vacation_end` | Leave and Return, date and time in the service's local time zone |
| `guard_c` | `12.0` (5 to 18) | The only comfort minimum while the house is empty, also the actuator's floor then: building protection, not comfort |
| `ready_margin_minutes` | `120` (0 to 720) | The return comfort applies from `end` minus this (`ready_at`) |
| `lookahead_hours` | `48` (24 to 66) | A decision plans to `end + 6 h` (at most 72 h) once `ready_at` is this close; before it, no usable plan or no heat-pump telemetry (mode sensor unavailable, telemetry stale) is a vacation hold (heating off), not the safe state |
| `hold_at_shutdown` | `true` | A stop of the service (a deploy) before `ready_at - lookahead_hours` leaves the heat pump as it is instead of writing the safe heating state; a room below `guard_c`, or no readable room, still gets the safe state ([ADR-0010 amendment 2027-01-02](adr/0010-vacation-mode.md#amendment-2027-01-02-a-stop-while-away)). `false`: always the safe state |
| `max_days` | `60` (at most 366) | A longer window is rejected (`too_long`) |
| `return_penalty_factor` | `10` (1 to 1000) | The comfort penalty of the slots from `ready_at` to Return (the return comfort) is this many times the normal one. Soft, so never infeasible; 1 is the plain penalty ([ADR-0010 amendment 2026-12-03](adr/0010-vacation-mode.md#amendment-2026-12-03-return-target)) |
| `model` | `air_slab_walls` (or `air_slab`) | The model that plans while a vacation is active, `[Leave, Return)` ([ADR-0011](adr/0011-three-node-thermal-model-for-vacation-planning.md)): the three-node model (air, slab, slow walls; measured internal gains; the datasheet heat cap) or the current two-state model. Normal days and the gate always use the current model. Rollback: `air_slab` |
| `walls_prior` | `null` | Id of the three-node model's prior (`<data_dir>/analysis/v1/climate-walls/priors/<id>/prior.json`, private and content-addressed, fitted by `hack/vacation_thermal_fit.py`); site specific, set in the deployment's override. `null`, or a prior that cannot be loaded (logged): the current model plans and the record says `no_walls_prior`. With a prior the job also reads the four internal-gain series (`sensor.shellyem_main_channel_1_power`, `_channel_2_power`, `sensor.venus_total_charging_energy`, `_discharging_energy`) and runs the three-node observer at every decision |
| `recovery_factor` | `1.5` (1 to 5) | Recovery check: the warm-up must start by `ready_at` minus this times the fastest modelled warm-up (`latest_start`); the slack is `latest_start - now` ([ADR-0010 amendment 2026-12-03](adr/0010-vacation-mode.md#amendment-2026-12-03-recovery-check)) |
| `recovery_max_horizon_hours` | `72` (24 to 72) | Recovery check: when `latest_start` falls before `ready_at - lookahead_hours`, the horizon is extended to the return, at most this long; when even that cannot cover `ready_at` and the slack is gone, the plan holds the return comfort from the decision (the warm-up is due now) |
| `refit_settle_days` | `1` (0 to 7) | The weekly `ua`/`q0` refit leaves the vacation days (Leave day to Return day inclusive) and this many local days after the Return out of its 28-day window ([ADR-0010 amendment 2026-12-03 (refit)](adr/0010-vacation-mode.md#amendment-2026-12-03-refit-leaves-the-vacation-days-out)); the gate leaves only Leave to Return out |
| `refit_min_days` | `10` (1 to 28) | The refit needs this many valid days left in its window once the vacation days are out; with fewer the last refit stays and `/status` `climate_shadow.refit_paused` says `vacation_too_few_days` |

`climate_shadow.vacation.dhw_switch` ([ADR-0010 amendment 2026-12-03 (hot-water switch)](adr/0010-vacation-mode.md#amendment-2026-12-03-hot-water-switch)):
the AppDaemon hot-water control's enable helper, switched **off at Leave and on at `ready_at`** by the climate
actuator. Off by default in code, on in the committed `config/service.yaml`; it writes only when the actuator may
write (`climate_actuation.mode: live` and the owner's select `live`; `dry_run` records the intended write only).

| Key | Default | Meaning |
|---|---|---|
| `dhw_switch.enabled` | `false` (committed file: `true`) | `false`: the helper is neither read nor written, and not in the write allowlist |
| `dhw_switch.debounce_minutes` | `30` (0 to 360) | A cancelled or rejected window (the owner editing the dates, one helper unknown) or a start moved into the future switches the helper back on only after this long; 0 is at once. `ready_at` is never debounced, and a new Return with the same Leave never switches it on early |
| `dhw_switch.entity` | `input_boolean.appdaemon_dhw_enable` | An `input_boolean`; must not be the kill switch, the legacy toggle or any other entity of `climate_actuation` / `actuation` |

Two more keys of `climate_shadow` (live decision only; [ADR-0010 amendment 2026-12-03](adr/0010-vacation-mode.md#amendment-2026-12-03-observer-fast-restart-telemetry-freshness-and-the-hold-on-telemetry-loss),
[shadow service](service.md#climate-shadow-track-b2)):

| Key | Default | Meaning |
|---|---|---|
| `live_min_observer_slots` | `8` (1 to 96) | After a data gap restarts the observer, the decision plans again once it is this many 15-minute slots old (a warm start, recorded as `origin.warm_start` and never scored); the replay, the gates and the scoring keep 96 |
| `refit_guard.enabled` | `true` | `false`: every weekly `ua`/`q0` refit is applied as fitted |
| `refit_guard.max_change` | `0.5` (above 0, at most 5) | A refit whose `ua` or `q0` is further than this fraction from the last accepted refit (the prior until there is one; the scale is at least half the prior's value) is rejected: the last parameters stay, `climate_refit_rejections` gets a record, `/status` `climate_shadow.refit_rejected` shows it and the candidate is retried once a day ([ADR-0010 amendment 2026-12-03 (refit guard)](adr/0010-vacation-mode.md#amendment-2026-12-03-refit-guard)) |
| `refit_guard.max_prior_deviation` | `1.0` (above 0, at most 10) | The same for the distance from the season prior, as a fraction of the prior's value |
| `refit_guard.holdout_days` | `7` (0 to 14) | Held-out check of a candidate the bounds reject: the last this many valid window days are refitted without, and the candidate is accepted when that fit predicts them better than the kept parameters ([ADR-0010 amendment](adr/0010-vacation-mode.md#amendment-2026-12-10-held-out-check)); `0`: the rejection stands |
| `refit_guard.min_holdout_gain` | `0.2` (above 0, below 1) | Smallest relative gain of the held-out fit's pooled 6/12/24 h open-loop air RMSE over the kept parameters' on the held-out days |
| `refit_guard.min_holdout_origins` | `48` (at least 1) | Fewest scored hourly origins on the held-out days for the check to count |
| `refit_guard.ship_tested` | `true` | A candidate the held-out check accepts ships the parameters the check scored (the fit without the held-out days); `false`: the full-window fit ([ADR-0010 amendment 2026-12-14](adr/0010-vacation-mode.md#amendment-2026-12-14-held-out-check-ships-what-it-tested)) |
| `refit_guard.hold_ua_check` | `true` | The check also scores a fit with `ua` held at the kept value; the joint `ua`/`q0` fit ships only when it beats that one by `joint_margin`, otherwise that one ships if it passes `min_holdout_gain`; `false`: the joint fit against the kept parameters alone |
| `refit_guard.joint_margin` | `0.1` (0 to below 1) | Smallest relative RMSE gain of the joint fit over the `ua`-held fit on the held-out days |
| `refit_guard.max_override_deviation` | `4.0` (0 to 20) | No override ships a parameter further than this fraction of the prior's value from the prior; `0`: no cap |
| `refit_guard.return_gain` | `0.05` (0 to below 1) | A checked fit nearer the prior than the kept parameters (none of them further from it) needs only this gain, in place of `min_holdout_gain` and `joint_margin`; `0`: no exception |
| `outdoor_fill.enabled` | `true` | Unknown outdoor slots of the live history (a compressor run longer than 6 h, the run in progress) read the archived forecast plus the sensor's offset to it instead of the last valid reading held ([outdoor-temperature](components/outdoor-temperature.md#live-forecast-fill-2026-12-10)); needs `archive.weather_forecast` |
| `outdoor_fill.offset_days` | `7` (1 to 28) | Days before the decision whose valid, not interpolated sensor slots give the median sensor-minus-forecast offset |
| `outdoor_fill.min_offset_slots` | `24` (at least 1) | Fewest such slots; with fewer nothing is filled (the last reading is held) |
| `outdoor_fill.horizon_offset` | `true` | The plan's forecast outdoor temperature reads the same offset, so it is on the sensor's basis the models are fitted on ([outdoor-temperature](components/outdoor-temperature.md#plan-forecast-on-the-sensor-basis-2026-12-17)); not while a vacation is active; `false`: the raw forecast |
| `cop_refit.enabled` | `true` | The weekly refit also refits the COP lift table on the live window and the plan prices its electricity with it ([cop-model](components/cop-model.md#live-refit-of-the-lift-table-2026-12-15)); `false` plans with the prior's table |
| `cop_refit.min_hours` | `100` (at least 1) | Fewest eligible hours in lift bins of 10 hours or more; with fewer the prior's table stays |
| `cop_refit.min_bins` | `3` (at least 2) | Fewest such bins |
| `cop_refit.monotone` | `true` | COP made non-increasing in the lift (pool adjacent violators) |
| `heat_pump_telemetry.enabled` | `true` | `false`: the heat-pump inputs are used however old they are |
| `heat_pump_telemetry.max_age_minutes` | `30` (15 to 360) | A slot whose newest `last_updated` among `entities` is older than this at its end has every heat-pump input of the decision unknown |
| `heat_pump_telemetry.entities` | the water circuit (`sensor.aquarea_outlet_temperature`, `_inlet_temperature`, `_pump_flow`, `_outside_ambient_temperature`) and the bridge's power topics (`sensor.aquarea_heat_power_consumed`, `_heat_power_produced`, `_dhw_power_consumed`) | Read from Prometheus `hass_last_updated_time_seconds`; keep sensors that are re-stamped while the bridge runs even when the unit idles (the water circuit alone goes up to 2.4 h without an update) |

### Live climate control (`climate_actuation`)

`climate_actuation:` in `config/service.yaml` is the heat pump's counterpart of `mode:` ([ADR-0009](adr/0009-live-climate-control.md)):
`shadow` (the default and the committed value) has no climate actuator and no write path; `dry_run` runs the whole
actuator and records the writes it would make under `<data dir>/service/v1/climate_actuation/`, sending nothing;
`live` sends them through the `ha_guard` allowlist (the heat-mode select with `Heat+DHW` / `DHW`, the Z1 water
target as an integer 20 to 35, the climate heartbeat), only while the owner's `input_select.climate_optimizer_mode`
reads `live` and `input_boolean.appdaemon_climate_enable` is not `on`. It is independent of the battery's `mode:`,
needs `climate_shadow.enabled` (and its prior) for `dry_run` and `live`, needs no new credential (the live user's
token the service already holds) and is excluded from the battery plan's config hash. Changing the mode is a
homelab config change of the deployed `service.yaml`, never an environment variable.

| Key | Default | Meaning |
|---|---|---|
| `mode` | `shadow` | `shadow`, `dry_run` or `live`; anything else is refused at load (a bare YAML `off` is a boolean: refused) |
| `tick_interval_s` | 60 | Tick of the actuator task, at most 120 |
| `floor_margin_c` | 0.5 | A comfort-floor override releases at floor plus this, 0 to 2 K |
| `floor_c` | 21.0 | Floor of a room without a usable `comfort_floor_<room>` helper (helper: available, 18 to 23 degC, no age test), 18 to 23 |
| `safe_water_target_c` | 26 | Water target of the safe state, an integer 20 to 35, written only in direct mode |
| `readback_timeout_s`, `max_attempts` | 30, 3 | A write stays unconfirmed this long before a retry; tries per write (at most 5), at least 10 s apart |
| `shutdown_timeout_s` | 20 | How long the safe state at SIGTERM is attempted |
| `room_max_age_s` | 21600 | Backstop: HA publishes a steady room only on change, so an available reading is usable while synced until it is this old (was 3600) |
| `ha_restart_grace_s` | 600 | After an HA resync or while `sensor.aquarea_mode` is unavailable the actuator holds (no write, heartbeat continues while synced, guard reason `restart_grace`; also for an unreadable owner select) this long before the safe state; 0 off, at most 1800 |
| `water_hysteresis_k` | 1.0 | While heating runs the water target moves only on a difference of 1 K plus this (2 K); the start of heating and the safe state write exactly; 0 off, at most 4 |
| `hold_water_while_running` | true | While the compressor runs (`entities.compressor_frequency` above 0) a plan never lowers the water target (a lower request ends the run on the unit's thermostat); raising, the start of heating and the safe state are unaffected; `false` is the rollback |
| `entities.heat_mode`, `water_target`, `heartbeat` | `input_select.heishamon_heatmode`, `input_number.heishamon_heatshift_z1`, `input_datetime.climate_optimizer_heartbeat` | **Written** (live only); domain-checked, distinct, the heartbeat must not be the battery's |
| `entities.observed_mode`, `heating_mode`, `water_request`, `legacy_enable`, `compressor_frequency` | `sensor.aquarea_mode`, `sensor.aquarea_heating_mode`, `sensor.aquarea_z1_heat_request_temperature`, `input_boolean.appdaemon_climate_enable`, `sensor.aquarea_compressor_frequency` | Only read (readback, dwell clocks, direct mode, the legacy toggle, a run in progress) |
| `entities.rooms`, `floor_helper_prefix` | `hall_kitchen`, `bedroom`, `office_t` thermostats; `input_number.comfort_floor_` | The comfort rooms (`current_temperature`) and the optional per-room floor helpers |

The heat-mode options, the water range and the machine limits (minimum on 30 min, minimum off 20 min, water only in
direct mode, steps of at least 1 K, once per 15 min, 10 s between writes to one entity) are code, not settings
(the hysteresis band above is the one setting on the step). Keys,
behaviour, metrics and the switch procedure: [service.md](service.md#live-climate-control-adr-0009).

### Vacation load profile (`planning.vacation_load`)

Inside an owner-set vacation window ([ADR-0010](adr/0010-vacation-mode.md)) the battery planner forecasts the
house load from an empty-house profile instead of the 28-day mean. Needs `climate_shadow.enabled` and its
`vacation` helpers (it reads the same window); without them nothing changes. Default on, no override needed.
Behaviour, records and numbers: [battery-load-forecast](components/battery-load-forecast.md#vacation-load-profile-2026-12-03).

| Key | Default | Meaning |
|---|---|---|
| `enabled` | true | false is the normal forecast everywhere (the plan record still says `disabled` inside a window) |
| `warmup_hours` | 36 | From `ready_at` minus this to the Return the normal forecast runs (the heat pump's warm-up); also the cut of the recorded away slots |
| `trim_start_hours` | 2 | Hours after Leave left out of the recorded profile |
| `min_days` | 2 | Whole days of recorded away slots needed for the recorded profile (else the fallback) |
| `max_age_days` | 180 | A recorded window that ended longer ago is not used |
| `fallback_quantile` | 0.10 | Fallback: this quantile by local hour of the trailing 28-day history, below 1 |
| `exclude_history` | true | The normal forecast's trailing history leaves the recorded vacation days (Leave day to Return day inclusive); they still feed the profile ([battery-load-forecast](components/battery-load-forecast.md#history-leaves-the-vacation-days-2026-12-03)) |
| `history_settle_days` | 0 (0 to 7) | Days after the Return also left out of that history; 0 measured best on three past absences |
| `history_min_days` | 14 (1 to 28) | Fewer usable days left than this after the exclusion: the unfiltered history is used and the plan record says `too_few_days` |

`hack/vacation_load_profile.py --prometheus-url <url> --window <leave> <return> [--replay]` replays a past
window read-only (forecast error before and after, and with `--replay` the day-ahead battery plan).

### Climate plan in the load forecast (`planning.heat_pump_plan`)

The live LF-0 forecast under-reads winter load by about 20 % because it learns the heat pump by lag. With this
on, every slot the climate plan covers (24 h) is forecast as LF-0 of the gross load minus the measured
space-heating electricity, plus the plan's planned heating electricity (`plan_elec_slot`). It uses the plan only
when the climate actuation is effectively `live`, the climate actuator applied the plan's slot on its last tick
(no fallback, safe state, hold or failed write: during a write-path outage like 2026-12-04 the forecast
stays LF-0) and the plan is this process's own, `planned` and unexpired;
otherwise, and past the plan's end, the forecast is plain LF-0. `forecast_meta.heat_pump_plan` records the
source, the covered slots and the fallback reason. The plan's electricity is calibrated online: scaled by the
measured / planned ratio of the slots a live plan ran in the last days (`calibration`, `applied_hp_kwh` in the
record), because the plan over-read the heat pump after a climate refit. **On by default**: it reads the plan only while the heat pump
follows it (`climate_actuation.mode: live`, a homelab override, and the owner's mode at `live`); in shadow it
stays plain LF-0 with reason `climate_not_live`. Rollback: `enabled: false`. Behaviour and numbers:
[hp-consumption-forecast](components/hp-consumption-forecast.md).

| Key | Default | Meaning |
|---|---|---|
| `enabled` | true | true reads the climate plan; false is plain LF-0, byte for byte, and the history fetch skips the counter |
| `heat_energy_entity` | `sensor.aquarea_heat_energy_consumed` | HeishaMon space-heating energy counter (kWh) subtracted from the history; the plan's electricity is on the same basis. Hot water, standby and cooling stay in the residual |
| `calibrate` | true | scales the plan's electricity by measured / planned space-heating electricity (the counter above) of the slots a live plan ran in the last `calibration_window_days` days of the history; false is the plan as planned (rollback, plan hash of before) |
| `calibration_window_days` | 3 | days of history before the cutoff the ratio reads (1 to 7) |
| `calibration_min_slots` | 96 | fewer executed slots with a known counter in the window: factor 1.0 (reason `too_few_slots`) |
| `calibration_min_factor`, `calibration_max_factor` | 0.7, 1.3 | clamp of the factor (at most 1 and at least 1) |

### No recurring scheduler yet

There is no recurring scheduler, cron job, or Kubernetes CronJob wired up for this toolkit yet.
Every command in the [CLI reference](cli.md) is run manually (or by a human-driven runbook). A scheduled pipeline
(extract → validate → build → benchmark → report) is deferred to a later phase: see
[ADR-0003](adr/0003-phase1-measurement-and-baseline.md) for the scope boundary.

### Service mode (shadow, dry_run, live)

`mode:` in `config/service.yaml` selects what `serve` may do: `shadow` (the default and the committed value)
reads only; `dry_run` also computes and records the Omnibattery writes it would make and sends nothing; `live`
sends them through the `ha_guard` allowlist, gated by the owner's kill switch. The `actuation:` section (entity
IDs, import cap, margins, command policy, freshness) is documented in
[service.md](service.md#live-control-dry_run-and-live); `dry_run` and `live` refuse to start without the
measured `actuation.battery_ac_power_sign`, and `live` also without `planning.soc_source: entity`. Changing the
mode is a homelab config change of the deployed `service.yaml`, never an environment variable.

`actuation.load_following` (`enabled`, `max_w`, `soc_hysteresis_pct`, `floor`, `storage_value_margin_eur_per_kwh`; **off by default**) lets a planned discharge
follow the real house load: in a discharge slot, while the measured SOC is at or above the plan's end-of-slot SOC,
the system discharge cap is raised from the planned power to `max_w` (null = `max_discharge_cap_w`, and never
outside `[min_discharge_cap_w, max_discharge_cap_w]`, the guard's existing bound). It adds no entity, service call or
credential and is excluded from the plan's config hash; see
[service.md](service.md#load-following-discharge). `floor` (`plan_soc`, the default and the rule above, or
`storage_value`) and `storage_value_margin_eur_per_kwh` (default **0.005**, `0` to `0.1`) choose what holds the raised
cap back: with `storage_value` the cap is raised while the slot's price less `planning.throughput_cost_eur_per_kwh` is
at least the plan's marginal value of stored energy plus the margin
([service.md](service.md#storage-value-floor), [ADR-0007 amendment 2026-11-11](adr/0007-live-battery-control.md#amendment-2026-11-11-value-based-load-following)).
Enable it with a one-key overrides entry (`enabled` and `max_w` are the existing ones):

```yaml
actuation:
  load_following:
    floor: storage_value
```

`actuation.soc_floor_recovery_w` (default **200 W**) and `actuation.soc_floor_hysteresis_pct` (default **1.0** SOC
point, `0 < value <= 10`) are the reserve protection of
[ADR-0007](adr/0007-live-battery-control.md#amendment-2026-11-08-reserve-protection): while the **measured** SOC sits
below the tariff's floor, a tick the plan maps to idle or discharge asks for that bounded recovery charge
instead, through the existing charge row (`min(import_cap_w, entity max)` ceiling) and the existing allowlist
entries. The floor itself is not configured here: it is `battery.soc_window_min` of
[`config/tariff.yaml`](../config/tariff.yaml), the value the planner clamps to, so it is never set twice.
`soc_floor_recovery_w` must not exceed `import_cap_w`. There is no enable flag: the layer is part of the actuator, so
it is inert in `shadow`, recorded and not sent in `dry_run`, and sent in `live` under the kill switch. See
[service.md](service.md#reserve-protection).

The `full_charge:` section (periodic full charge for cell balancing, **off by default**) is documented in
[service.md](service.md#periodic-full-charge-the-weekly-charge-enabler) (keys, the
[scheduler](service.md#periodic-full-charge-the-scheduler) and
[how to enable it](service.md#enabling-the-periodic-full-charge)) and
[the plan](planning/periodic-full-charge.md). Only with `full_charge.enabled: true` and `full_charge.mode: live` in a service `mode: live` does the guard
admit the weekly-full-charge switch and its day select (seven weekday values); the section is validated in every
mode and refuses a setup that would leave the feature half configured. The cadence is the `cadence` table (days
by the class of the latest balance readings; `unknown` 10/14, `green` 14/28, `yellow` 7/14, `alert` 5/7), with
`min_comparable_readings`, `alert_consecutive` and `settle_timeout_s`; the balance sensors are in
`full_charge.entities` and may repeat `battery_health.entities` (the two must agree). `full_charge.mode` is the feature's
own switch, `shadow` (default) or `live`, and `live` needs the service `mode: live`: with the service live and the
feature `shadow` the feature only simulates (decisions and a simulated state are recorded; the regular plan stays the
plan of record, the actuator gets no directive and the guard does not admit the two entities), so the installation
stays `live` for normal battery control while the decisions are studied.

The `battery_health:` section (read-only battery health telemetry: temperature exposure, charge sessions, cell
voltages, Omnibattery's balance monitor) is documented in
[service.md](service.md#battery-health-telemetry). All its entities are optional and null in code; it adds no
write path, no environment variable and no credential, and is excluded from the plan's config hash.

The `planning.thermal:` section (read-only thermal state and derate prediction, **off by default**: `mode: "off"`,
quoted) is documented in [service.md](service.md#thermal-shadow-derate-prediction). With `mode: shadow` it reads
Omnibattery's Temperature Charge Limit switch and numbers (never written, never in the `ha_guard` allowlist), the
battery temperature (shared with `battery_health.entities.temperature`, they must agree) and the AC power of
`actuation.entities.battery_ac_power` with its sign; it keeps a thermal model with a daily guarded refit under
`<data_dir>/service/v1/state/` and records a prediction beside every plan. It adds no environment variable and no
credential, changes no plan, and is excluded from the plan's config hash.

## HA authentication

HA history extraction requires a bearer token. The token is **never written to
disk** by the package — it is passed via the `BATTERY_OPTIMIZER_HA_TOKEN`
environment variable or the `token=` keyword argument to `extract_ha_history()`.
The HA base URL is also **never recorded**: the manifest keeps only
`endpoint: "home-assistant-history-api"` plus `endpoint_instance_sha256_16`,
a one-way digest that allows cross-run identity correlation (telling two
instances apart) without recording the endpoint itself.

httpx INFO-level request logging (which would leak the full URL including
entity filters) is suppressed at the start of `extract_ha_history()` via
`_suppress_httpx_info_logging()`, and `_sanitize_error()` strips the base URL
and host from transport-error text before it reaches stderr or logs.

For a first-run login flow (username + password from `pass`), see
[`docs/troubleshooting/home-assistant-api-hacs-deploy.md` in pando85/homelab](https://github.com/pando85/homelab/blob/master/docs/troubleshooting/home-assistant-api-hacs-deploy.md).
The login flow is ephemeral: the token lives in memory for the duration of the
extract call and is never persisted.

## Secrets policy

- No secrets are written to files by this package
- The HA token belongs to a non-admin user. HA cannot restrict a token to entities or services, so outside
  `mode: live` the code (`service/ha_guard.py`) is what keeps the `battery-optimizer` user's token read-only.
  `mode: live` uses a separate token of the dedicated non-admin user `battery-optimizer-live` (group
  `system-users`, local only; its own Vault KV path when deployed), and the same guard admits only the
  allowlisted Omnibattery writes and the heartbeat. No token value is ever committed
- `BATTERY_OPTIMIZER_HA_TOKEN` is read from env or passed explicitly; never logged
- HA extraction writes no endpoint identity: the manifest records
  `endpoint: "home-assistant-history-api"` plus a 16-char SHA-256 digest of the
  base URL (`endpoint_instance_sha256_16`) for cross-run correlation only.
  Prometheus extraction still records `params.base_url` (an unauthenticated
  internal archive URL) — the asymmetry is a known gap
- `_redact_error()` strips bearer tokens, credential-bearing parameters
  (`password`, `passwd`, `pwd`, `token`, `access_token`, `refresh_token`,
  `id_token`, `secret`, `api_key`, `apikey`, `authorization`, `client_secret`
  in both `key=value` and `key: value` form), and common API-key prefixes
  (`sk-`, `pat-`, `ghp_`, `gho_`, `xoxb/xoxa/xoxp/xoxr/xoxs-`) from any
  error message before it reaches stderr or logs
- HA extraction additionally applies `_sanitize_error()` to strip the base URL
  and its host from transport-error text, and suppresses httpx INFO-level
  request logging (which would otherwise leak the full URL with entity filters)
- The CLI catches `ValueError`, `RuntimeError` (and their domain subclasses:
  `BenchmarkInputError`, `ReportInputError`, `SQLInputError`, `BenchmarkError`,
  `ReportError`), `NotImplementedError` (for deferred commands like `mirror`),
  and `OSError` (including `FileExistsError` from the immutable store's
  no-clobber writes, `PermissionError`, `IsADirectoryError`, `FileNotFoundError`)
  and prints one redacted line to stderr with exit code 1; no raw tracebacks
  leak. A no-clobber refusal additionally explains that nothing was overwritten
  or deleted and what to do instead — the tool never cleans up canonical data
  on its own
- Curated `inspect-sql` queries that need a benchmark-only view are checked up
  front, so a missing `--benchmark` is reported as a usage error rather than
  surfacing a DuckDB `CatalogException`
- Unexpected exceptions (e.g. `KeyError`, `TypeError`, or any other exception
  type) are allowed to propagate so bugs are visible; there is no blanket
  `except Exception`
