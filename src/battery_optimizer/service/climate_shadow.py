"""The climate shadow job (track B2): B0's thermal model and the comfort MPC on live data.

Read-only, like the rest of the service.  Every ``replan_every_minutes`` of
``config/climate-mpc.yaml`` (hourly), ``offset_minutes`` after the boundary, it:

1. refreshes an in-memory cache of raw Prometheus samples (incremental after the first fetch;
   the trailing ``model.reestimate.window_days + 2`` days) and builds the climate signals cut at
   the decision ``t0`` (:func:`battery_optimizer.climate.shadow.build_live_data`); the decision's
   copy has the heat-pump signals unknown where the unit's telemetry was stale
   (:mod:`battery_optimizer.climate.hp_telemetry`);
2. re-estimates ``ua``/``q0`` when the weekly refit is due (``climate_models``);
3. decides at ``t0``: observer state, horizon inputs and the MPC plan (``climate_decisions``);
4. scores every queued origin whose horizon lies in a completed local day (``climate_scores``)
   and records each completed day's validity (``climate_days``);
5. re-evaluates the preregistered gates for ``/metrics`` and ``/status``.

Home Assistant is read through the service's entity store only (the comfort-control helper, the
DHW plan helper, each absent-tolerant), and the weather forecast is the
newest record of the service's own passive archive.  Nothing here sends anything to Home
Assistant; records land under ``<data_dir>/service/v1/climate_*`` (append-only).

The latest plan is also what the climate actuator acts on (ADR-0009, :mod:`.climate_actuator`),
but only a plan **solved by this process** (:attr:`ClimateShadowJob.plan_own`: not one rebuilt from
the store at load).  With ``redecide_foreign`` (set when an actuator exists) the first run after a
restart decides its boundary again even if the previous process already did, so the actuator has
an own plan at once; that second record of the same ``t0`` is flagged ``redecision`` and is never
queued for scoring twice.

A failure is counted, logged and recorded; it never touches the battery planner's readiness.
"""

from __future__ import annotations

import contextlib
import logging
import math
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import numpy as np

from battery_optimizer import extract_prom
from battery_optimizer.climate import (
    b2d,
    hp_telemetry,
    plan_export,
    refit_guard,
    room_guard,
    shadow,
    shadow_gates,
    vacation,
    walls,
)
from battery_optimizer.climate.config import ClimateConfig, load_climate_config
from battery_optimizer.climate.cop import CopError, CopModel
from battery_optimizer.climate.data import SITE_FILE, Site, load_site
from battery_optimizer.climate.mpc import PlanSettings
from battery_optimizer.climate.mpc_config import MpcConfig, load_mpc_config
from battery_optimizer.climate.mpc_replay import check_configs
from battery_optimizer.features import RawSeries, merge_samples, slot_edges_us

from .config import ClimateShadowSettings, ServiceConfig
from .history import fetch_points
from .sink import ShadowSink, iter_records
from .timegrid import floor_slot, local_date

__all__ = [
    "ClimateShadowJob",
    "PrometheusClimateSamples",
    "SampleSource",
    "build_job",
    "config_paths",
    "latest_forecast",
    "next_run_time",
    "read_records",
]

log = logging.getLogger(__name__)

SampleSource = Callable[[datetime], Mapping[str, RawSeries]]

#: How far back the job and the report read their small records (scores, days, models).
RECORDS_SINCE = date(2026, 10, 1)
#: The three-node observer's persisted state (ADR-0011), overwritten every decision.
WALLS_STATE_FILE = Path("service") / "v1" / "climate_walls_observer.json"


class PrometheusClimateSamples:
    """Rolling cache of raw samples, refreshed incrementally (synchronous: run it off the loop).

    The first call fetches the whole *window*; later calls fetch from one hour before the last
    fetch's end, replace that overlap and drop what fell out of the window."""

    def __init__(
        self,
        *,
        base_url: str,
        timeout_s: float,
        sources: Mapping[str, tuple[str, str]],
        window: timedelta,
        client_factory: Callable[[], httpx.Client] | None = None,
    ) -> None:
        self._base_url = extract_prom.resolve_base_url(base_url)
        self._sources = dict(sources)
        self._window = window
        self._client_factory = client_factory or (
            lambda: httpx.Client(timeout=httpx.Timeout(timeout_s, connect=10.0))
        )
        self._cache: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self._until: datetime | None = None

    def __call__(self, now: datetime) -> dict[str, RawSeries]:
        start = now - self._window
        since = (
            start
            if self._until is None or self._until < start
            else self._until - timedelta(hours=1)
        )
        since_us, start_us = extract_prom.to_micros(since), extract_prom.to_micros(start)
        with self._client_factory() as client:
            for key, (entity, metric) in self._sources.items():
                points = fetch_points(client, self._base_url, entity, metric, since, now)
                t = np.array([extract_prom.to_micros(p.ts) for p in points], dtype=np.int64)
                v = np.array([p.value for p in points], dtype=np.float64)
                old_t, old_v = self._cache.get(key, (np.zeros(0, np.int64), np.zeros(0)))
                keep = old_t < since_us
                t, v, _dup, _conflict = merge_samples(
                    np.concatenate([old_t[keep], t]), np.concatenate([old_v[keep], v])
                )
                inside = t >= start_us
                self._cache[key] = (t[inside], v[inside])
        self._until = now
        return {
            key: RawSeries(entity=e, metric=m, unit="", t_us=t, values=v)
            for key, (e, m) in self._sources.items()
            for t, v in [self._cache[key]]
        }


def next_run_time(after: datetime, interval: timedelta, offset_minutes: int) -> datetime:
    """First run instant strictly after *after*: a decision boundary plus the offset."""
    offset = timedelta(minutes=offset_minutes)
    return floor_slot(after - offset, int(interval.total_seconds())) + interval + offset


def latest_forecast(
    data_dir: Path, entity_id: str, at: datetime, max_age: timedelta
) -> dict[str, Any] | None:
    """The newest archived ``weather.get_forecasts`` record of *entity_id* requested in
    ``[at - max_age, at]``; the caller passes the decision ``t0``, so no forecast issued after it
    is read (the service's own passive archive; nothing is fetched here)."""
    best = None
    for rec in iter_records(data_dir, "weather_forecasts", at - max_age, at + timedelta(minutes=1)):
        if rec.get("entity_id") != entity_id:
            continue
        try:
            issued = datetime.fromisoformat(rec["requested_at"])
        except KeyError, TypeError, ValueError:
            continue
        if at - max_age <= issued <= at and (best is None or issued > best[0]):
            best = (issued, rec)
    return best[1] if best else None


def _cut(series: Mapping[str, RawSeries], at: datetime) -> dict[str, RawSeries]:
    """Every series up to the decision *at*: the samples before it plus the first one at or after
    it.  That sample only closes the last span before *at* (sample-and-hold: its value belongs to
    the slot from *at* on, which it alone cannot cover), so no value after *at* reaches a slot
    before it, and the last slot is not lost to the max-gap rule."""
    us = int(at.timestamp() * 1e6)
    out = {}
    for key, s in series.items():
        n = int(np.searchsorted(s.t_us, us, side="left")) + 1
        out[key] = RawSeries(s.entity, s.metric, s.unit, s.t_us[:n], s.values[:n])
    return out


def read_records(data_dir: Path, kind: str, since: datetime, until: datetime) -> list[dict]:
    return list(iter_records(data_dir, kind, since, until))


class ClimateShadowJob:
    """One instance per service; :meth:`run_once` is synchronous (the runtime runs it in a
    thread) and holds the job's whole state."""

    def __init__(
        self,
        *,
        settings: ClimateShadowSettings,
        climate_config: ClimateConfig,
        mpc_config: MpcConfig,
        prior: shadow.ShadowPrior,
        site: Site,
        sink: ShadowSink,
        data_dir: Path,
        samples: SampleSource,
        code_version: str,
        plan_settings: PlanSettings | None = None,
        metrics: Any = None,
        redecide_foreign: bool = False,
        walls_prior: walls.WallsPrior | None = None,
        dhw_control_enabled: bool = False,
        dhw_evening_window: tuple[int, int] = (18, 22),
        dhw_cop_prior: float = 2.4,
    ) -> None:
        check_configs(climate_config, mpc_config)
        if tuple(climate_config.comfort.rooms) != shadow_gates.GATE_ROOMS:
            raise ValueError(
                f"comfort.rooms {list(climate_config.comfort.rooms)} differ from the "
                f"preregistered gate rooms {list(shadow_gates.GATE_ROOMS)}"
            )
        self.settings = settings
        self.ccfg = climate_config
        self.cfg = mpc_config
        self.prior = prior
        self.site = site
        self.sink = sink
        self.data_dir = data_dir
        self.code_version = code_version
        self.metrics = metrics
        self._samples = samples
        self._plan_settings = plan_settings
        self.tz = ZoneInfo(climate_config.timezone)
        self.horizon_hours = int(mpc_config.horizon_hours)
        self.interval = timedelta(minutes=int(mpc_config.replan_every_minutes))
        self.window = timedelta(days=int(mpc_config.model.reestimate.window_days) + 2)
        self.model: dict[str, Any] | None = None
        self.queue: dict[str, dict[str, Any]] = {}  # unscored decisions with an origin, by t0
        self.decided: set[str] = set()
        self.day_regimes: dict[str, set[str]] = {}
        self.scores: list[dict[str, Any]] = []
        self.days: dict[str, dict[str, Any]] = {}
        self.report: dict[str, Any] | None = None
        self.last: dict[str, Any] = {}
        self._dhw_control_enabled = dhw_control_enabled
        self._dhw_evening_window = dhw_evening_window
        self._dhw_cop_prior = dhw_cop_prior
        #: The latest advisory ClimatePlan (contract v1), rebuilt from the newest decision record
        #: at load and replaced by every run.  Always built; whether it is served is the mode's.
        self.plan: dict[str, Any] | None = None
        #: ``(plan_id, planned space-heating kWh per plan slot)`` of :attr:`plan` (the decision's
        #: ``plan_elec_slot``, HeishaMon basis), ``None`` when the plan has none: the battery load
        #: forecast's input (``planning.heat_pump_plan``); a reader checks the ``plan_id``.
        self.plan_elec: tuple[str, tuple[Any, ...]] | None = None
        #: The plan was solved by this process (a run of :meth:`run_once`), not rebuilt at load.
        self.plan_own = False
        #: Slot start (UTC) -> the space-heating kWh the live plan that ran the slot planned for it
        #: (each decision's first hour, a later decision of the same slot wins), ``None`` where no
        #: live ``planned`` decision ran it; the last ``score_lookback_days + 2`` days, from the
        #: store at load and every decision after.  The battery load forecast calibrates the plan's
        #: electricity on it (``planning.heat_pump_plan.calibrate``).  Replaced, never mutated, so
        #: the loop reads it while a run updates it.
        self.executed_elec: dict[datetime, float | None] = {}
        #: The status of the decision record the plan was built from (``planned``, ``no_state``,
        #: ``no_inputs``, ``plan_failed``, ``error``): what the actuator's fallback reason names.
        self.plan_status: str | None = None
        self.redecide_foreign = redecide_foreign
        self.refit_at: datetime | None = None
        #: Vacation windows seen (ADR-0010), start -> effective end (UTC), from the
        #: ``climate_vacations`` records: the weekly refit leaves their days out.
        self.vacations: dict[datetime, datetime] = {}
        #: The recorded ``ready_at`` of each window in :attr:`vacations` (start -> ready_at), for
        #: the battery's empty-house load profile.
        self.vacation_ready: dict[datetime, datetime] = {}
        #: The window of the previous run, to record a cancel or a change.
        self._vacation_last: vacation.VacationWindow | None = None
        #: Why the last due refit was not run (``vacation_too_few_days``), else ``None``.
        self.refit_paused: str | None = None
        #: The last candidate the plausibility bounds rejected (day, reasons, parameters), else
        #: ``None``; the candidate is retried once per local day (the data changes daily).
        self.refit_rejected: dict[str, Any] | None = None
        #: The earliest warm-up start that has begun, per window (sticky, for the phase).
        self._recovery: dict[tuple[str, str], datetime] = {}
        #: The heat-pump telemetry at the last decision (:func:`.hp_telemetry.summary`), ``None``
        #: when the check is off or no decision has read it yet.
        self.heat_pump_telemetry: dict[str, Any] | None = None
        #: The three-node vacation model (ADR-0011): its prior, and its observer's state at the
        #: last decision (persisted in :data:`WALLS_STATE_FILE`, propagated across a gap).
        self.walls_prior = walls_prior
        self.walls_state: walls.ObserverState | None = None
        self.walls_error: str | None = None
        self._loaded = False

    # ------------------------------------------------------------------ schedule

    def next_run(self, after: datetime) -> datetime:
        return next_run_time(after, self.interval, self.settings.offset_minutes)

    def decision_time(self, now: datetime) -> datetime:
        """The decision boundary ``t0`` a run at *now* decides for."""
        return floor_slot(now, int(self.interval.total_seconds()))

    # ------------------------------------------------------------------ state

    def _write(self, kind: str, at: datetime, record: dict[str, Any]) -> None:
        self.sink.append_climate(
            kind, at, {**record, "code_version": self.code_version, "written_at": _iso(at)}
        )

    def load(self, now: datetime) -> None:
        """Resume from the store: the current model, the scoring queue and the gate records."""
        since = datetime.combine(RECORDS_SINCE, datetime.min.time(), tzinfo=UTC)
        until = now + timedelta(days=1)
        every = list(iter_records(self.data_dir, "climate_models", since, until))
        models = [m for m in every if self._own(m)]
        if not models:
            # a new MPC config (a new lineage) keeps the prior's last refit: its parameters do not
            # depend on the MPC config, and refitting at once would only repeat the weekly step
            # off its schedule (ADR-0010); the next refit follows the usual schedule
            models = [m for m in every if m.get("prior_id") == self.prior.prior_id]
        # a COP backfill re-records the model in force with the same valid_from: the newest wins
        self.model = (
            max(models, key=lambda m: (m["valid_from"], m.get("written_at") or ""))
            if models
            else None
        )
        refit_at = (self.model or {}).get("refit_written_at") or (self.model or {}).get(
            "written_at"
        )
        if refit_at:
            self.refit_at = datetime.fromisoformat(refit_at)
        self.scores = list(iter_records(self.data_dir, "climate_scores", since, until))
        scored = {s["t0"] for s in self.scores if self._own(s)}
        for rec in iter_records(self.data_dir, "climate_days", since, until):
            self.days[rec["day"]] = rec
        for rec in iter_records(self.data_dir, "climate_vacations", since, until):
            try:
                start = datetime.fromisoformat(rec["start"])
                end = datetime.fromisoformat(rec["end"])
            except KeyError, TypeError, ValueError:
                continue
            self.vacations[start] = end
            ready = rec.get("ready_at")
            if ready:
                with contextlib.suppress(TypeError, ValueError):
                    self.vacation_ready[start] = datetime.fromisoformat(ready)
            last = self._vacation_last
            if rec.get("closed"):
                if last is not None and last.start == start:
                    self._vacation_last = None
            elif end > now and ready:
                self._vacation_last = vacation.VacationWindow(
                    start, end, datetime.fromisoformat(ready)
                )
        lookback = now - timedelta(days=self.settings.score_lookback_days + 2)
        newest: dict[str, Any] | None = None
        decisions: list[Mapping[str, Any]] = []
        for rec in iter_records(self.data_dir, "climate_decisions", lookback, until):
            decisions.append(rec)
            if self._own(rec) and (newest is None or rec["t0"] > newest["t0"]):
                newest = rec
            self.decided.add(rec["t0"])
            self.day_regimes.setdefault(rec["local_day"], set()).add(rec.get("regime") or "")
            if shadow.scorable(rec) and rec["t0"] not in scored and self._own(rec):
                self.queue[rec["t0"]] = rec
        self._note_executed(decisions, now)
        if newest is not None:  # a restart inside a plan's validity keeps serving it
            self._publish(newest, own=False)
        if self.walls_prior is not None:
            self.walls_state = walls.load_state(
                self.data_dir / WALLS_STATE_FILE, self.walls_prior.prior_id
            )
        self._loaded = True

    def _publish(self, rec: Mapping[str, Any], *, own: bool) -> None:
        """Shape the decision into the advisory plan.  A failure here is reported as an ``error``
        plan and never reaches the shadow.  *own*: this process solved it (a run, not a load).

        The actuator reads these attributes from the event loop while a run publishes from the
        worker thread: the plan is assigned first and the flags that vouch for it after, so a
        reader can see a new plan with the old flags (at worst a fallback) and never an old,
        foreign plan marked as this process's."""
        machine = self.cfg.machine
        status = rec.get("status")
        try:
            plan = plan_export.build_plan(
                rec,
                code_version=self.code_version,
                ttl_minutes=self.settings.plan_ttl_minutes,
                water_range_c=(int(machine.water_min_c), int(machine.water_max_c)),
            )
        except Exception as exc:  # noqa: BLE001 - the plan is advisory, the shadow carries on
            log.exception("climate plan export of %s failed", rec.get("t0"))
            plan = plan_export.build_plan(
                {
                    "t0": rec["t0"],
                    "run_at": rec.get("run_at"),
                    "status": "error",
                    "error": f"{type(exc).__name__}: plan export",
                    "regime": rec.get("regime"),
                    "prior_id": rec.get("prior_id"),
                    "mpc_config_sha256": rec.get("mpc_config_sha256"),
                },
                code_version=self.code_version,
                ttl_minutes=self.settings.plan_ttl_minutes,
            )
            status = "error"
        elec = (rec.get("plan") or {}).get("plan_elec_slot")
        slots = plan.get("slots") or {}
        self.plan_elec = (
            (plan["plan_id"], tuple(elec))
            if plan["status"] == "planned" and isinstance(elec, list) and len(elec) == slots["n"]
            else None
        )
        self.plan = plan
        self.plan_status = status
        self.plan_own = own

    def _note_executed(self, decisions: Collection[Mapping[str, Any]], now: datetime) -> None:
        """Record the slots *decisions* ran in :attr:`executed_elec`, oldest decision first (by
        ``t0``, then ``run_at``: a redecision replaces the first), and drop the slots past the
        lookback.  A decision runs its first hour: a live (``regime_state``) ``planned`` one with
        its ``plan_elec_slot``; any other leaves those slots ``None``."""
        step = timedelta(minutes=plan_export.SLOT_MINUTES)
        per_run = max(1, self.interval // step)
        out = dict(self.executed_elec)
        for rec in sorted(decisions, key=lambda r: (str(r.get("t0")), str(r.get("run_at")))):
            try:
                t0 = datetime.fromisoformat(rec["t0"])
            except KeyError, TypeError, ValueError:
                continue
            elec = (rec.get("plan") or {}).get("plan_elec_slot")
            live = (
                rec.get("status") == "planned"
                and rec.get("regime_state") == "live"
                and isinstance(elec, list)
                and len(elec) >= per_run
            )
            for i in range(per_run):
                v = elec[i] if live else None
                ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                out[t0 + i * step] = float(v) if ok and v >= 0 else None
        horizon = now - timedelta(days=self.settings.score_lookback_days + 2)
        self.executed_elec = {s: v for s, v in out.items() if s >= horizon}

    def _own(self, rec: Mapping[str, Any]) -> bool:
        """A record of this job's lineage: its prior and its MPC config."""
        return (
            rec.get("prior_id") == self.prior.prior_id
            and rec.get("mpc_config_sha256") == self.cfg.sha256
        )

    # ------------------------------------------------------------------ run

    def run_once(
        self, now: datetime, inputs: shadow.LiveInputs, *, force: bool = False
    ) -> dict[str, Any]:
        """Decide at the last boundary, score what is due, refresh the gates.  Never raises for a
        data problem: the outcome is the returned (and recorded) status.

        *force* decides the boundary again even if it was decided (a change of the owner's
        vacation helpers, ADR-0010); the record is flagged ``redecision`` and never scored twice."""
        if not self._loaded:
            self.load(now)
        t0 = self.decision_time(now)
        key = _iso(t0)
        redecision = key in self.decided and (
            force or (self.redecide_foreign and not self.plan_own)
        )
        if key in self.decided and not redecision:
            return {"status": "skipped", "t0": key}
        if inputs.vacation is not None:  # an HA restart keeps the window it had
            inputs = replace(
                inputs, vacation=vacation.hold_last(inputs.vacation, self._vacation_last, now)
            )
        self._track_vacation(inputs.vacation, now)
        started = time.monotonic()
        summary: dict[str, Any] = {"t0": key, "run_at": _iso(now)}
        try:
            series = _cut(self._samples(now), t0)
            start = floor_slot(t0 - self.window, 3600)
            hours = shadow.data_hours(self.cfg, inputs, self.settings.vacation, t0)
            end = t0 + timedelta(hours=hours)
            d = shadow.build_live_data(
                series, start=start, end=end, config=self.ccfg, site=self.site
            )
            d, outdoor_fill = self._fill_outdoor(d, start, t0, inputs.forecast)
            if self.settings.outdoor_fill.horizon_offset and outdoor_fill is not None:
                inputs = replace(inputs, horizon_offset_k=outdoor_fill.get("offset_k"))
            today = local_date(t0, self.tz)
            self._maybe_refit(d, today, now, inputs.vacation)
            assert self.model is not None
            cop_model, cop_source = self.cop_in_force()
            d_in = d  # the decision's inputs; scoring, refit and day records read the raw ``d``
            source, stale = series, None
            rule = self.settings.room_spike_guard
            if rule.enabled:
                guarded, flags = room_guard.guard_series(series, shadow.ROOM_SOURCES, rule)
                audit = room_guard.audit(series, shadow.ROOM_SOURCES, rule, guarded, flags, t0)
                inputs = replace(inputs, room_guard=audit)
                if any(f.any() for f in flags.values()):
                    source = guarded
            tele = self.settings.heat_pump_telemetry
            if tele.enabled:
                stale, view = self._telemetry(series, start, end, t0)
                inputs = replace(inputs, heat_pump_telemetry=view)
            if source is not series or stale is not None:
                d_in = shadow.build_live_data(
                    source, start=start, end=end, config=self.ccfg, site=self.site, stale=stale
                )
                d_in, _ = self._fill_outdoor(d_in, start, t0, inputs.forecast)
            rec = shadow.decide(
                self.prior,
                self.model,
                d_in,
                self.cfg,
                t0,
                inputs,
                settings=self._plan_settings,
                comfort=shadow.comfort_helper_levels(series, t0),
                vacation_settings=self.settings.vacation,
                min_observer_slots=self.settings.live_min_observer_slots,
                vacation_model=self._walls(series, d_in, t0, inputs.vacation),
                cop_model=cop_model,
                dhw_control_enabled=self._dhw_control_enabled,
                dhw_evening_window=self._dhw_evening_window,
                dhw_cop_prior=self._dhw_cop_prior,
            )
            rec["cop_model"] = {"source": cop_source, "model_id": cop_model.model_id[:12]}
            if outdoor_fill is not None:
                rec["outdoor_fill"] = outdoor_fill
        except Exception as exc:  # noqa: BLE001 - recorded, counted, retried next hour
            log.exception("climate shadow decision at %s failed", key)
            rec = {
                "kind": "climate_decision",
                "t0": key,
                "local_day": local_date(t0, self.tz).isoformat(),
                "regime": inputs.regime,
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}"[:500],
                "prior_id": self.prior.prior_id,
                "mpc_config_sha256": self.cfg.sha256,
            }
            d = None
        rec["run_at"] = _iso(now)
        rec["elapsed_s"] = round(time.monotonic() - started, 3)
        if redecision:  # the boundary was decided before the restart: never scored twice
            rec["redecision"] = True
        self._sticky_recovery(rec, now)
        self._write("climate_decisions", t0, rec)
        self._publish(rec, own=True)
        self._note_executed([rec], now)
        self.decided.add(key)
        self.day_regimes.setdefault(rec["local_day"], set()).add(rec.get("regime") or "")
        if shadow.scorable(rec) and not redecision:  # a warm start is never scored
            self.queue[key] = rec
        self._count_decision(rec)
        summary.update(status=rec["status"], regime=rec.get("regime"))
        if d is not None:
            summary["scored"] = self._score_due(d, now)
            summary["days"] = self._record_days(d, now)
        self.report = shadow_gates.evaluate(
            self.scores,
            self.days.values(),
            go_live=self.settings.go_live,
            prior_id=self.prior.prior_id,
            mpc_config_sha256=self.cfg.sha256,
            vacation_days=shadow_gates.vacation_days(self.vacations.items(), self.tz),
        )
        self.last = {
            **summary,
            "error": rec.get("error"),
            "model_hash": (self.model or {}).get("model_hash"),
            "plan_top_offset_share": _top_share(rec),
            "at": now,
        }
        return summary

    def _fill_outdoor(
        self, d, start: datetime, t0: datetime, forecast: Mapping[str, Any] | None
    ) -> tuple[Any, dict[str, Any] | None]:
        """*d* with its unknown outdoor slots before *t0* read from the archived forecasts of the
        decision's forecast entity (``climate_shadow.outdoor_fill``, :func:`shadow.fill_outdoor`)
        and what was done; *d* and ``None`` when the fill is off or there is no forecast."""
        rule = self.settings.outdoor_fill
        if not rule.enabled or not forecast or not forecast.get("entity_id"):
            return d, None
        max_age = timedelta(minutes=self.settings.forecast_max_age_minutes)
        entity = forecast["entity_id"]
        # a record requested after a slot's start never reads it, so none after t0 reaches the
        # history before t0
        records = [
            r
            for r in iter_records(self.data_dir, "weather_forecasts", start - max_age, t0)
            if r.get("entity_id") == entity
        ]
        upto = int(np.searchsorted(d.starts_us, int(t0.timestamp() * 1e6)))
        nowcast = shadow.nowcast_outdoor(
            records, d.starts_us, max_age_hours=max_age.total_seconds() / 3600
        )
        d, info = shadow.fill_outdoor(
            d,
            nowcast,
            upto=upto,
            offset_days=rule.offset_days,
            min_offset_slots=rule.min_offset_slots,
        )
        return d, {**info, "records": len(records)}

    def _walls(
        self,
        series: Mapping[str, RawSeries],
        d,
        t0: datetime,
        read: vacation.VacationRead | None,
    ) -> shadow.VacationModel | None:
        """Advance the three-node observer to *t0* on the decision's data (every decision, so it
        is warm when a vacation starts), persist it and return the vacation model's inputs.  A
        failure is logged and recorded as the model's ``error``: the current model plans."""
        prior = self.walls_prior
        if prior is None:
            return None
        try:
            step_us = 900_000_000
            i0 = int(np.searchsorted(d.starts_us, int(t0.timestamp() * 1e6)))
            edges = np.r_[d.starts_us, d.starts_us[-1] + step_us]
            p_el = walls.gain_history(series, edges)
            p_el[i0:] = np.nan
            windows = [
                (int(a.timestamp() * 1e6), int(b.timestamp() * 1e6))
                for a, b in self.vacations.items()
            ]
            if read is not None and read.window is not None:
                w = read.window
                windows.append((int(w.start.timestamp() * 1e6), int(w.end.timestamp() * 1e6)))
            occ = walls.occupancy(d.starts_us, windows)
            hours = d.local_hour.astype(np.int64)
            p_el[i0:] = walls.gain_forecast(
                p_el[:i0], occ[:i0], hours[:i0], occ[i0:], hours[i0:], prior.gain_default_kw
            )
            p_el = np.where(np.isfinite(p_el), p_el, prior.gain_default_kw)
            hour_frac, weekend = b2d.slot_calendar(d)
            diurnal = b2d.diurnal_matrix(hour_frac, weekend, self.cfg.model.diurnal_harmonics)
            w_in = shadow.walls_observer_inputs(d, diurnal[:, : prior.n_diurnal], p_el, occ)
            w_in = shadow.bridge_outages(w_in, d.cooling, i0)
            _xs, _age, state = prior.observer().run(
                self.walls_state, d.starts_us[:i0], w_in[:i0], d.t_air[:i0]
            )
            self.walls_state = state
            self.walls_error = None
            if state is not None:
                walls.save_state(self.data_dir / WALLS_STATE_FILE, state, prior.prior_id)
            return shadow.VacationModel(prior, state, p_el, occ)
        except Exception as exc:  # noqa: BLE001 - the current model plans instead
            log.exception("climate walls observer at %s failed", _iso(t0))
            self.walls_error = f"{type(exc).__name__}: {exc}"[:200]
            return shadow.VacationModel(
                prior, None, np.zeros(d.n), np.ones(d.n), error="walls_error"
            )

    def _telemetry(
        self, series: Mapping[str, RawSeries], start: datetime, end: datetime, t0: datetime
    ) -> tuple[np.ndarray | None, dict[str, Any]]:
        """``(stale slots before t0 or None, the record's view)`` of the heat-pump telemetry; the
        view is also kept for ``/metrics`` and the actuator."""
        tele = self.settings.heat_pump_telemetry
        age = hp_telemetry.slot_age_s(series, tele, slot_edges_us(start, end))
        i0 = int((t0 - start) // timedelta(minutes=15))
        flags = hp_telemetry.stale(age, tele)
        flags[i0:] = False  # the horizon has no measurement to mask
        view = hp_telemetry.summary(age, i0, tele, 2 * shadow.WARMUP_SLOTS)
        if view["stale"] and not (self.heat_pump_telemetry or {}).get("stale"):
            log.warning(
                "climate shadow: heat-pump telemetry stale (age %s s): its inputs are unknown",
                view["age_s"],
            )
        self.heat_pump_telemetry = view
        return (flags if flags.any() else None), view

    @property
    def heat_pump_stale(self) -> bool:
        """The heat-pump telemetry was stale at the last decision (``False`` when unknown)."""
        return bool((self.heat_pump_telemetry or {}).get("stale"))

    # ------------------------------------------------------------------ vacation (ADR-0010)

    def _track_vacation(self, read: vacation.VacationRead | None, now: datetime) -> None:
        """Record every new window, and close the previous one when the owner cancels or changes
        it (its effective end is then *now*, or its start if it had not begun), so a restart
        still knows which days were a vacation."""
        window = read.window if read is not None else None
        last = self._vacation_last
        if last is not None and (window is None or window.key() != last.key()):
            end = max(last.start, min(last.end, now))
            self.vacations[last.start] = end
            self.vacation_ready[last.start] = last.ready_at
            self._write(
                "climate_vacations",
                now,
                {
                    "kind": "climate_vacation",
                    "start": _iso(last.start),
                    "end": _iso(end),
                    "ready_at": _iso(last.ready_at),
                    "closed": True,
                },
            )
        if window is not None and (last is None or window.key() != last.key()):
            self.vacations[window.start] = window.end
            self.vacation_ready[window.start] = window.ready_at
            self._write(
                "climate_vacations",
                now,
                {"kind": "climate_vacation", **window.to_dict(), "closed": False},
            )
        self._vacation_last = window

    def _sticky_recovery(self, rec: dict[str, Any], now: datetime) -> None:
        """Keep a warm-up that has begun: a later plan with a short pause at its first slot (the
        minimum off) does not flip the phase back to ``away``."""
        v = (rec.get("inputs") or {}).get("vacation")
        window = vacation.window_from_view(v)
        if window is None or not isinstance(v, dict):
            return
        key = window.key()
        planned = v.get("recovery_start")
        at = datetime.fromisoformat(planned) if planned else None
        if at is not None and at <= now and key not in self._recovery:
            self._recovery[key] = at
        begun = self._recovery.get(key)
        if begun is not None and window.absent(now):
            v["recovery_start"] = _iso(begun)
            v["phase"] = "recovery"

    def held_window(
        self, read: vacation.VacationRead, now: datetime
    ) -> vacation.VacationWindow | None:
        """The valid window of *read*, or the last one while the helpers are unavailable (what the
        decision itself holds, so the battery side follows the same window)."""
        return vacation.hold_last(read, self._vacation_last, now).window

    def recorded_windows(self) -> list[tuple[datetime, datetime, datetime | None]]:
        """``(start, end, ready_at)`` of every recorded window (``end`` is the effective one: a
        window cancelled early ends when it was cancelled).  A snapshot, safe to read from the
        loop while a run appends."""
        return [(s, e, self.vacation_ready.get(s)) for s, e in list(self.vacations.items())]

    def vacation_recovery(self, window: vacation.VacationWindow | None) -> datetime | None:
        """The warm-up start of *window*: the one that has begun, else the latest plan's."""
        if window is None:
            return None
        begun = self._recovery.get(window.key())
        if begun is not None:
            return begun
        v = ((self.plan or {}).get("inputs") or {}).get("vacation")
        if vacation.window_from_view(v) is None or not isinstance(v, Mapping):
            return None
        if (v.get("start"), v.get("end")) != window.key() or not v.get("recovery_start"):
            return None
        return datetime.fromisoformat(v["recovery_start"])

    def vacation_recovery_check(
        self, window: vacation.VacationWindow | None, now: datetime
    ) -> dict[str, Any] | None:
        """The latest plan's recovery check of *window* with its slack (``latest_start - now``)
        and margin (``ready_at - now - t_fast``) taken at *now*, else ``None`` (no check in that
        decision: never a comfortable value)."""
        if window is None:
            return None
        v = ((self.plan or {}).get("inputs") or {}).get("vacation")
        if not isinstance(v, Mapping) or (v.get("start"), v.get("end")) != window.key():
            return None
        check = v.get("recovery_check")
        if not isinstance(check, Mapping):
            return None
        out = dict(check)
        if out.get("latest_start"):
            latest = datetime.fromisoformat(out["latest_start"])
            out["slack_hours"] = round((latest - now).total_seconds() / 3600.0, 2)
        if out.get("t_fast_hours") is not None:
            left = (window.ready_at - now).total_seconds() / 3600.0
            out["margin_hours"] = round(left - float(out["t_fast_hours"]), 2)
        return out

    def vacation_return_minimum(
        self, window: vacation.VacationWindow | None
    ) -> dict[str, float] | None:
        """The per-room return comfort the latest plan of *window* holds, else ``None``."""
        if window is None:
            return None
        v = ((self.plan or {}).get("inputs") or {}).get("vacation")
        if not isinstance(v, Mapping) or (v.get("start"), v.get("end")) != window.key():
            return None
        minimum = v.get("return_minimum_c")
        if not isinstance(minimum, Mapping):
            return None
        return {str(r): float(t) for r, t in minimum.items()}

    def _maybe_refit(
        self, d, today: date, now: datetime, read: vacation.VacationRead | None = None
    ) -> None:
        every = int(self.cfg.model.reestimate.every_days)
        skip = shadow_gates.vacation_days(
            self.vacations.items(),
            self.tz,
            settle_days=self.settings.vacation.refit_settle_days,
        )
        if self.model is not None:
            due = date.fromisoformat(self.model["valid_from"]) + timedelta(days=every)
            if today < due:
                self.refit_paused = None
                self._backfill_cop(d, today, now, skip)
                return
            # an empty house has no occupancy gains: ua/q0 are refitted without the vacation days
            # (Leave day to Return day inclusive, plus the settling days after it), not paused for
            # the weeks the days stay in the trailing window (ADR-0010).  Too few days left: the
            # last parameters stay and the reason is recorded.
            window, skipped = shadow.refit_window(d, self.cfg, today, skip)
            left = int(np.count_nonzero(window))
            if skipped and left < int(self.settings.vacation.refit_min_days):
                if self.refit_paused is None:
                    log.info(
                        "climate shadow refit kept: %d valid days left after leaving %d vacation "
                        "days out (minimum %d)",
                        left,
                        len(skipped),
                        self.settings.vacation.refit_min_days,
                    )
                self.refit_paused = "vacation_too_few_days"
                return
        self.refit_paused = None
        rejected = self.refit_rejected
        if self.model is not None and rejected is not None and rejected["day"] == today.isoformat():
            return  # today's candidate was rejected; the data does not change before tomorrow
        model = shadow.refit(self.prior, d, self.cfg, today, skip_days=skip)
        if model["refitted"] and not self._plausible(model, d, today, now, skip):
            if self.model is not None:
                return
            # no model yet: the prior stands in rather than an implausible fit
            params = dict(self.prior.prior.params)
            model = {
                **model,
                "params": params,
                "refitted": False,
                "guard_rejected": self.refit_rejected["reasons"] if self.refit_rejected else [],
                "model_hash": shadow.model_hash(self.prior.prior_id, params),
            }
        else:
            self.refit_rejected = None
        model["kind"] = "climate_model"
        if self.settings.cop_refit.enabled:
            model["cop"] = self._refit_cop(d, today, skip)
        model["free_rise_k"] = shadow.free_rise_k(model["params"])
        model["mpc_config_sha256"] = self.cfg.sha256
        model["climate_config_sha256"] = self.ccfg.sha256
        self._write("climate_models", now, model)
        self.model = model
        self.refit_at = now
        if self.metrics is not None:
            self.metrics.climate_refits.labels(
                result="refitted" if model["refitted"] else "prior_kept"
            ).inc()

    def _refit_cop(self, d, today: date, skip: Collection[date]) -> dict[str, Any]:
        """The weekly live refit of the COP lift table (``cop_refit``); never raises."""
        rule = self.settings.cop_refit
        try:
            out = shadow.refit_cop(
                self.prior,
                d,
                self.ccfg,
                self.cfg,
                today,
                skip_days=skip,
                min_hours=rule.min_hours,
                min_bins=rule.min_bins,
                monotone=rule.monotone,
            )
        except Exception as exc:  # noqa: BLE001 - the prior's table stays
            log.exception("climate COP refit at %s failed", today)
            out = {"refitted": False, "reason": f"error: {type(exc).__name__}: {exc}"[:300]}
        out["fitted_on"] = today.isoformat()
        if out["refitted"]:
            log.info(
                "climate COP lift table refitted on %d hours in %d bins (prior ratio %s)",
                out.get("binned_hours"),
                out.get("bins"),
                out.get("base_ratio"),
            )
        else:
            log.info("climate COP refit kept the prior's table: %s", out.get("reason"))
        return out

    def _backfill_cop(self, d, today: date, now: datetime, skip: Collection[date]) -> None:
        """A model in force without a COP refit (written before ``cop_refit`` or while it was off)
        gets one now: the model is recorded again with it, its ``valid_from`` unchanged."""
        if self.model is None or not self.settings.cop_refit.enabled or "cop" in self.model:
            return
        model = {k: v for k, v in self.model.items() if k not in ("written_at", "code_version")}
        model["cop"] = self._refit_cop(d, today, skip)
        model["refit_written_at"] = self.model.get("refit_written_at") or self.model.get(
            "written_at"
        )
        self._write("climate_models", now, model)
        self.model = model

    def cop_in_force(self) -> tuple[CopModel, str]:
        """``(model, source)``: the live refit of the model in force (``live``) when ``cop_refit``
        is on and it refitted, else the prior's (``prior``)."""
        cop_rec = (self.model or {}).get("cop") or {}
        if self.settings.cop_refit.enabled and cop_rec.get("refitted"):
            try:
                return CopModel.from_dict(cop_rec["model"]), "live"
            except CopError, KeyError, TypeError, ValueError:
                log.exception("climate COP refit of %s unreadable", self.model.get("valid_from"))
        return self.prior.cop_model, "prior"

    def _plausible(
        self, model: dict[str, Any], d, today: date, now: datetime, skip: Collection[date]
    ) -> bool:
        """Whether the refit candidate *model* passes the plausibility bounds
        (:mod:`battery_optimizer.climate.refit_guard`), or, outside them, the held-out check on
        *d* (``guard_holdout`` in the model record); a rejection is logged once per day, counted,
        recorded in ``climate_refit_rejections`` and shown in ``/status``."""
        last = None if self.model is None else self.model.get("params")
        reasons = refit_guard.check(
            self.settings.refit_guard,
            tuple(model["reestimated"]),
            model["params"],
            last,
            self.prior.prior.params,
        )
        if not reasons:
            return True
        guard = self.settings.refit_guard
        holdout = None
        if guard.holdout_days > 0:
            holdout = shadow.holdout_check(
                self.prior,
                d,
                self.cfg,
                today,
                last if last is not None else self.prior.prior.params,
                holdout_days=guard.holdout_days,
                skip_days=skip,
                hold_ua=guard.hold_ua_check,
            )
            names = tuple(model["reestimated"])
            choice = refit_guard.holdout_choice(
                guard, holdout, names, last, self.prior.prior.params
            )
            if choice is not None:
                tested = holdout["params"] if choice == "joint" else holdout["held_ua"]["params"]
                ship_tested = guard.ship_tested or choice == "held_ua"
                shipped = {**model["params"], **tested} if ship_tested else model["params"]
                capped = refit_guard.override_check(guard, names, shipped, self.prior.prior.params)
                if not capped:
                    model["guard_holdout"] = {
                        "reasons": reasons,
                        "choice": choice,
                        "shipped": "tested" if ship_tested else "full_window",
                        "full_window_params": {n: model["params"][n] for n in names},
                        **holdout,
                    }
                    if ship_tested:
                        model["params"] = shipped
                        model["model_hash"] = shadow.model_hash(self.prior.prior_id, shipped)
                    log.info(
                        "climate shadow refit outside the bounds accepted by the held-out check "
                        "(%s to %s, %s fit shipped %s: RMSE %.3f K against %.3f K kept): %s",
                        holdout["first"],
                        holdout["last"],
                        choice,
                        model["guard_holdout"]["shipped"],
                        holdout["rmse_k"] if choice == "joint" else holdout["held_ua"]["rmse_k"],
                        holdout["kept_rmse_k"],
                        "; ".join(reasons),
                    )
                    if self.metrics is not None:
                        self.metrics.climate_refits.labels(result="holdout_accepted").inc()
                    return True
                reasons = [*reasons, *capped]
        self.refit_rejected = {
            "day": today.isoformat(),
            "reasons": reasons,
            "candidate": {n: model["params"][n] for n in model["reestimated"]},
            "window": model["window"],
            "holdout": holdout,
        }
        log.warning(
            "climate shadow refit rejected, the last parameters stay: %s", "; ".join(reasons)
        )
        self._write(
            "climate_refit_rejections",
            now,
            {
                "kind": "climate_refit_rejection",
                "day": today.isoformat(),
                "prior_id": self.prior.prior_id,
                "mpc_config_sha256": self.cfg.sha256,
                "reasons": reasons,
                "candidate": self.refit_rejected["candidate"],
                "kept_model_hash": None if self.model is None else self.model.get("model_hash"),
                "window": model["window"],
                "holdout": holdout,
            },
        )
        if self.metrics is not None:
            self.metrics.climate_refits.labels(result="rejected").inc()
        return False

    def _score_due(self, d, now: datetime) -> int:
        oldest = now - timedelta(days=self.settings.score_lookback_days)
        n = 0
        for key in sorted(self.queue):
            dec = self.queue[key]
            t0 = datetime.fromisoformat(key)
            if t0 < oldest:
                del self.queue[key]
                self._count_score("expired")
                continue
            if not shadow.scoring_due(t0, self.horizon_hours, now, self.tz):
                continue
            try:
                rec = shadow.score(self.prior, dec, d, self.cfg)
            except Exception:  # noqa: BLE001 - one bad origin must not stop the others
                log.exception("climate shadow scoring of %s failed", key)
                rec = None
            del self.queue[key]
            if rec is None:
                self._count_score("failed")
                continue
            self._write("climate_scores", now, rec)
            self.scores.append(rec)
            self._count_score("scored")
            n += 1
        return n

    def _record_days(self, d, now: datetime) -> int:
        today = local_date(now, self.tz)
        n = 0
        for j, (label, _lo, _hi) in enumerate(d.days):
            day = label.isoformat()
            if label >= today or day in self.days or day not in self.day_regimes:
                continue
            if not d.day_complete[j]:
                continue
            rec = shadow.day_record(d, j)
            rec["regimes"] = sorted(r for r in self.day_regimes[day] if r)
            self._write("climate_days", now, rec)
            self.days[day] = rec
            n += 1
        return n

    # ------------------------------------------------------------------ metrics

    def _count_decision(self, rec: Mapping[str, Any]) -> None:
        if self.metrics is None:
            return
        self.metrics.climate_runs.labels(result=rec["status"]).inc()
        for s in (rec.get("plan") or {}).get("solves") or []:
            self.metrics.climate_solves.labels(status=s.get("status") or "error").inc()
            if s.get("solve_s") is not None:
                self.metrics.climate_solve_duration.observe(float(s["solve_s"]))

    def _count_score(self, result: str) -> None:
        if self.metrics is not None:
            self.metrics.climate_scores.labels(result=result).inc()

    def _cop_status(self) -> dict[str, Any]:
        """The COP model the plan uses and the last live refit's outcome (``/status``)."""
        model, source = self.cop_in_force()
        rec = (self.model or {}).get("cop") or {}
        return {
            "source": source,
            "model_id": model.model_id[:12],
            "lift_bin_k": model.lift_bin_k,
            "lift_table": [[lo, round(c, 3), n] for lo, c, n in model.lift_table],
            "refit": {
                k: rec.get(k)
                for k in (
                    "fitted_on",
                    "refitted",
                    "reason",
                    "hours",
                    "binned_hours",
                    "bins",
                    "base_ratio",
                    "ratio",
                )
            }
            if rec
            else None,
        }

    def snapshot(self) -> dict[str, Any]:
        """What ``/metrics`` and ``/status`` show (no household figure beyond model errors)."""
        last = dict(self.last)
        at = last.pop("at", None)
        return {
            "loaded": True,
            "prior_id": self.prior.prior_id,
            "model_hash": (self.model or {}).get("model_hash"),
            "model_valid_from": (self.model or {}).get("valid_from"),
            "model_params": {
                n: float(v)
                for n, v in ((self.model or {}).get("params") or {}).items()
                if n in ("ua", "q0")
            },
            "model_free_rise_k": shadow.free_rise_k((self.model or {}).get("params") or {}),
            "last_run_at": at,
            "last_refit_at": self.refit_at,
            "refit_paused": self.refit_paused,
            "refit_window": (self.model or {}).get("window"),
            "refit_rejected": self.refit_rejected,
            "cop": self._cop_status(),
            "heat_pump_telemetry_age_s": (self.heat_pump_telemetry or {}).get("age_s"),
            "walls": None
            if self.walls_prior is None
            else {
                "prior_id": self.walls_prior.prior_id,
                "model": self.settings.vacation.model,
                "observer_at": None
                if self.walls_state is None
                else _iso(datetime.fromtimestamp(self.walls_state.t_us / 1e6, UTC)),
                "observer_age_slots": None
                if self.walls_state is None
                else self.walls_state.age_slots,
                "error": self.walls_error,
            },
            "last": last,
            "queue": len(self.queue),
            "report": self.report,
        }


def _top_share(rec: Mapping[str, Any]) -> float | None:
    plan = rec.get("plan") or {}
    heat = plan.get("plan_heat_slots")
    return plan.get("plan_top_slots", 0) / heat if heat else None


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def _resolve(path: str, base: Path) -> Path:
    p = Path(path).expanduser()
    return p if p.is_absolute() else base / p


def config_paths(config: ServiceConfig) -> tuple[Path, Path]:
    """``(climate.yaml, climate-mpc.yaml)`` of the shadow, relative to the service config."""
    s = config.climate_shadow
    base = Path(config.source_path).parent if config.source_path else Path.cwd() / "config"
    return _resolve(s.climate_config, base), _resolve(s.mpc_config, base)


def build_job(
    config: ServiceConfig,
    *,
    data_dir: Path,
    sink: ShadowSink,
    code_version: str,
    samples: SampleSource | None = None,
    metrics: Any = None,
    redecide_foreign: bool = False,
) -> ClimateShadowJob:
    """Load the configs, the prior and the site file and wire the Prometheus cache.

    Raises ``ValueError``/``OSError`` with a readable message when something is missing; the
    runtime reports it and retries."""
    s = config.climate_shadow
    dhw = config.dhw_control
    climate_path, mpc_path = config_paths(config)
    ccfg = load_climate_config(climate_path)
    cfg = load_mpc_config(mpc_path)
    if s.prior is None:
        raise ValueError("climate_shadow.prior is not set")
    prior = shadow.load_prior(data_dir, s.prior)
    site = load_site(data_dir / SITE_FILE)
    walls_prior = None
    if s.vacation.enabled and s.vacation.walls_prior:
        try:
            walls_prior = walls.find_walls_prior(data_dir, s.vacation.walls_prior)
            if walls_prior.n_diurnal != 4 * int(cfg.model.diurnal_harmonics):
                raise ValueError("its diurnal gains differ from model.diurnal_harmonics")
        except OSError, ValueError:  # vacations are planned by the current model then
            log.exception("climate walls prior %s could not be loaded", s.vacation.walls_prior)
            walls_prior = None
    if samples is None:
        if not config.prometheus.url:
            raise ValueError("the climate shadow needs BATTERY_OPTIMIZER_PROMETHEUS_URL")
        samples = PrometheusClimateSamples(
            base_url=config.prometheus.url,
            timeout_s=config.prometheus.timeout_s,
            sources=shadow.live_sources(
                config.entities.get("price"), s.heat_pump_telemetry, gain=walls_prior is not None
            ),
            window=timedelta(days=int(cfg.model.reestimate.window_days) + 2),
        )
    return ClimateShadowJob(
        settings=s,
        climate_config=ccfg,
        mpc_config=cfg,
        prior=prior,
        site=site,
        sink=sink,
        data_dir=data_dir,
        samples=samples,
        code_version=code_version,
        metrics=metrics,
        redecide_foreign=redecide_foreign,
        walls_prior=walls_prior,
        dhw_control_enabled=dhw.enabled,
        dhw_evening_window=dhw.evening_window,
        dhw_cop_prior=dhw.cop_prior,
    )
