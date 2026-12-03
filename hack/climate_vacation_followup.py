#!/usr/bin/env python3
"""First-vacation follow-up of the live climate MPC (ADR-0010): heat check and look-ahead replay.

Read-only. Two subcommands, both on the live shadow's own data path
(:func:`battery_optimizer.climate.shadow.build_live_data` on raw Prometheus samples) and on the
service's decision records copied from the pod (``climate_decisions/date=*/*.jsonl``, or flat
``*.jsonl`` files, in ``--records``):

``heat``
    From every recorded decision origin (``origin.x0``, the decision's ``model_params``), the model
    is driven open loop by the heating the unit **executed** (``sensor.aquarea_mode_code`` 4 =
    ``Heat+DHW`` outside DHW slots, the measured flow target) for 6 and 12 h, and compared with the
    measured space heat and room mean.  Variants: the valve cap on the setpoints the plan assumed
    (the recorded ``inputs.setpoints``, ``comfort.valve_setpoints: schedule``) or on the measured
    thermostat setpoints held from the decision (``measured``); the prior's heat law, or C2's
    response B refitted on the live ``Heat+DHW`` slots leaving the decision's day out.  Errors are
    prediction minus measurement; ``heat`` is predicted over measured space heat of the horizon.

``recovery``
    Every hourly decision from ``--from`` (default Leave) to ``ready_at`` with the recovery check of
    the ADR-0010 amendment 2026-12-03 (:func:`recovery_replay`): the slack and margin series, the
    decisions that extend the horizon or find the warm-up due now, the first that heats, the solve
    times.  ``--model air_slab_walls --walls-prior <id>`` plans (and checks) with the three-node
    vacation model of ADR-0011 (its gain series cached by ``hack/vacation_thermal_fit.py``);
    the default is the two-state model.

``lookahead``
    The decisions of the 48 h look-ahead that never ran live (``ready_at - 48 h`` to the first
    planned heating slot), replayed with :func:`battery_optimizer.climate.shadow.decide`, the
    vacation window of ``--vacation`` and each hour's recorded forecast, helper levels and model
    parameters.  The heat-pump telemetry gap is bridged with what is known to be true: no space
    heat (the unit stayed in ``DHW``) and the issued forecast's first hour as the outdoor
    temperature; the thermostats kept reporting, so the observer reads the measured rooms.  While
    the replayed plans keep heating off the house really coasted, so those decisions are anchored
    on real data; after the first planned heating slot the replay is a model prediction only.

Prometheus is read only (``--prometheus-url``, e.g. a ``kubectl port-forward`` of the long-term
instance); raw samples are cached under ``<data_dir>/analysis/v1/climate-vacation-followup/raw/``
and the report goes to ``<data_dir>/analysis/v1/climate-vacation-followup/<run-id>.json``: private
household data, never committed.

Usage:
    uv run python hack/climate_vacation_followup.py {heat|lookahead|recovery} --records <dir> \\
        --prior <prior id> --start <UTC> --end <UTC> --vacation <leave>,<return> \\
        --gap <telemetry gap start>,<end> [--live-from <UTC>] \\
        --prometheus-url http://localhost:19090 [--data-dir <store>] [--run-id <name>]

``--gap`` is bridged in both commands (no space heat, the issued forecast outdoor); ``heat``
groups the origins before Leave and after the gap.
"""

from __future__ import annotations

import argparse
import glob
import json
import logging
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np

_PROJECT = Path(__file__).resolve().parent.parent
if str(_PROJECT / "src") not in sys.path:
    sys.path.insert(0, str(_PROJECT / "src"))
if str(_PROJECT / "hack") not in sys.path:
    sys.path.insert(0, str(_PROJECT / "hack"))

import absence_analysis as aa  # noqa: E402

from battery_optimizer import extract_prom  # noqa: E402
from battery_optimizer.climate import b2d, fit, plant, shadow, vacation, walls  # noqa: E402
from battery_optimizer.climate.config import load_climate_config  # noqa: E402
from battery_optimizer.climate.data import SITE_FILE, ClimateData, load_site  # noqa: E402
from battery_optimizer.climate.mpc_config import load_mpc_config, override  # noqa: E402
from battery_optimizer.climate.mpc_model import Exogenous, HeatLaw  # noqa: E402
from battery_optimizer.paths import resolve_data_dir  # noqa: E402

log = logging.getLogger("climate_vacation_followup")
OUT_DIR = Path("analysis") / "v1" / "climate-vacation-followup"
STEP_US = 900 * 1_000_000
MODE_HEAT_DHW = 4.0  # sensor.aquarea_mode_code of Heat+DHW (3 is DHW)


def _utc(text: str) -> datetime:
    at = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def read_decisions(records: Path) -> dict[str, dict[str, Any]]:
    """Decision records by ``t0`` (first decision of a boundary; re-decisions skipped)."""
    out: dict[str, dict[str, Any]] = {}
    files = sorted(glob.glob(str(records / "**" / "*.jsonl"), recursive=True))
    for f in files:
        for line in Path(f).read_text().splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("kind") == "climate_decision" and not r.get("redecision"):
                out.setdefault(r["t0"], r)
    return dict(sorted(out.items()))


def mode_share(base_url: str, d: ClimateData, cache: Path) -> np.ndarray:
    """Share of each slot's minutes in ``Heat+DHW`` (``NaN`` without a reading)."""
    if not cache.exists():
        start, end = int(d.starts_us[0] // 1_000_000), int(d.starts_us[-1] // 1_000_000) + 900
        q = 'max(hass_sensor_state{entity="sensor.aquarea_mode_code"})'
        pts: dict[float, float] = {}
        with httpx.Client(timeout=120.0) as client:
            t = start
            while t < end:
                te = min(end, t + 5 * 86400)
                r = client.get(
                    f"{base_url}/api/v1/query_range",
                    params={"query": q, "start": t, "end": te, "step": 60},
                ).json()
                for series in r["data"]["result"]:
                    pts.update((float(a), float(b)) for a, b in series["values"])
                t = te
        cache.parent.mkdir(parents=True, exist_ok=True)
        np.save(cache, np.array(sorted(pts.items())).reshape(-1, 2))
    mc = np.load(cache)
    slot = ((mc[:, 0] * 1e6 - d.starts_us[0]) // STEP_US).astype(np.int64)
    ok = (slot >= 0) & (slot < d.n)
    num = np.bincount(slot[ok], weights=(mc[ok, 1] == MODE_HEAT_DHW), minlength=d.n)
    den = np.bincount(slot[ok], minlength=d.n).astype(float)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(den > 0, num / den, np.nan)


class Live:
    """The live grid, the observer slab and the measured valve inputs of the heat check."""

    def __init__(self, d: ClimateData, sp: shadow.ShadowPrior, cfg, heat_dhw, params):
        self.d = d
        hour_frac, weekend = b2d.slot_calendar(d)
        self.diurnal = b2d.diurnal_matrix(hour_frac, weekend, cfg.model.diurnal_harmonics)
        w = shadow.bridge_outages(shadow.observer_inputs(d, self.diurnal), d.cooling, d.n)
        self.xs, self.age = sp.prior.model(dict(params)).observe(w, d.t_air)
        self.out = shadow.outdoor_series(d)
        self.tft = d.columns["flow_target_temp_mean_c"]
        self.spm = fit.comfort_matrix(d, d.room_setpoint)
        self.capm = sp.prior.cap.measured(fit.comfort_matrix(d, d.room_temp), self.spm)
        self.on = (np.nan_to_num(heat_dhw) >= 0.5) & ~d.dhw
        self.heat_dhw = heat_dhw

    def slot(self, at: datetime) -> int:
        return int(np.searchsorted(self.d.starts_us, int(at.timestamp() * 1e6)))

    def law_slots(self, live_from: int) -> np.ndarray:
        """Whole ``Heat+DHW`` slots outside DHW and cooling with every input known."""
        d = self.d
        sel = (
            (self.heat_dhw == 1.0)
            & ~d.dhw
            & ~d.cooling
            & np.isfinite(d.q_heat_kw)
            & np.isfinite(self.tft)
            & np.isfinite(self.xs[:, 1])
            & np.isfinite(self.capm)
        )
        sel[:live_from] = False
        return sel

    def refit(self, sel: np.ndarray, t_ref: float) -> HeatLaw:
        r, _stats = plant.fit_response_b(
            self.d.q_heat_kw[sel],
            self.capm[sel],
            self.out[sel],
            self.tft[sel],
            self.xs[sel, 1],
            t_ref,
        )
        return HeatLaw.from_response(r)

    def drive(self, sp, rec: Mapping[str, Any], law: HeatLaw, valve: str, hours: int):
        """Executed heating from the decision's origin: ``(heat_pred, heat_meas, err6, errH)``."""
        d = self.d
        t0 = self.slot(datetime.fromisoformat(rec["t0"]))
        h = 4 * hours
        if t0 + h > d.n:
            return None
        if valve == "schedule":
            s = np.array(rec["inputs"]["setpoints"], float)[:, :h]
        else:
            s = np.tile(self.spm[:, t0 - 1][:, None], (1, h))
        if s.shape[1] < h or not np.isfinite(s).all():
            return None
        model = replace(sp.prior.model(dict(rec["model_params"])), law=law)
        ex = Exogenous(
            t_out=self.out[t0 : t0 + h],
            solar=d.solar[t0 : t0 + h],
            diurnal=self.diurnal[t0 : t0 + h],
            local_hour=d.local_hour[t0 : t0 + h].astype(np.int64),
            setpoints=s,
        )
        water = np.nan_to_num(self.tft[t0 : t0 + h], nan=float(np.nanmedian(self.tft)))
        xs, q = model.simulate(np.array(rec["origin"]["x0"]), self.on[t0 : t0 + h], water, ex)
        q_meas = np.where(d.dhw[t0 : t0 + h], 0.0, d.q_heat_kw[t0 : t0 + h])
        y = d.t_air[t0 : t0 + h]
        if not (np.isfinite(q_meas).all() and np.isfinite(y).all()):
            return None
        return q.sum() / 4, q_meas.sum() / 4, xs[24, 0] - y[23], xs[h, 0] - y[h - 1]


def _summary(rows: list[tuple[float, float, float, float]]) -> dict[str, Any]:
    if not rows:
        return {"n": 0}
    a = np.array(rows, float)
    heat = a[a[:, 1] > 1.0]
    out: dict[str, Any] = {
        "n": len(rows),
        "rmse6_k": round(float(np.sqrt(np.mean(a[:, 2] ** 2))), 3),
        "bias6_k": round(float(a[:, 2].mean()), 3),
        "rmse_h_k": round(float(np.sqrt(np.mean(a[:, 3] ** 2))), 3),
        "bias_h_k": round(float(a[:, 3].mean()), 3),
        "heat_n": len(heat),
    }
    if len(heat):
        out["heat_pred_over_meas"] = round(float(heat[:, 0].sum() / heat[:, 1].sum()), 3)
        out["heat_mdape"] = round(float(np.median(np.abs(heat[:, 0] / heat[:, 1] - 1.0))), 3)
    return out


def heat_check(live: Live, sp, decisions, live_from: datetime, groups) -> dict[str, Any]:
    d = live.d
    sel = live.law_slots(live.slot(live_from))
    day = d.day_of_slot
    t_ref = float(sp.prior.law.t_ref)
    full = live.refit(sel, t_ref)
    prior_pred = live.capm[sel] * sp.prior.law.power(live.out[sel], live.tft[sel], live.xs[sel, 1])
    report: dict[str, Any] = {
        "law_slots": int(sel.sum()),
        "law_days": len(set(day[sel].tolist())),
        "prior_law": sp.prior.law.to_dict(),
        "refit_law_all_days": full.to_dict(),
        "prior_law_slot_heat_ratio": round(float(prior_pred.sum() / d.q_heat_kw[sel].sum()), 3),
        "groups": {},
    }
    lodo: dict[int, HeatLaw] = {}
    origins = [r for r in decisions.values() if r.get("origin") and r.get("inputs")]
    for label, keep in groups:
        rows: dict[str, dict[str, list]] = {}
        for rec in (r for r in origins if keep(r["t0"])):
            j = int(day[live.slot(datetime.fromisoformat(rec["t0"]))])
            if j not in lodo:
                lodo[j] = live.refit(sel & (day != j), t_ref)
            for hours in (6, 12):
                for name, law, valve in (
                    ("prior_law_schedule_valves", sp.prior.law, "schedule"),
                    ("prior_law_measured_valves", sp.prior.law, "measured"),
                    ("refit_law_lodo_measured_valves", lodo[j], "measured"),
                ):
                    r = live.drive(sp, rec, law, valve, hours)
                    if r is not None:
                        rows.setdefault(f"{hours}h", {}).setdefault(name, []).append(r)
        report["groups"][label] = {
            hz: {k: _summary(v) for k, v in by.items()} for hz, by in sorted(rows.items())
        }
    return report


# ---------------------------------------------------------------------------
# Look-ahead replay
# ---------------------------------------------------------------------------


def bridge_gap(d: ClimateData, decisions, gap: tuple[datetime, datetime]) -> ClimateData:
    """The telemetry gap with no space heat, no DHW and each hour's issued forecast outdoor."""
    us = d.starts_us
    i0, i1 = (int(np.searchsorted(us, int(a.timestamp() * 1e6))) for a in gap)
    t_out = np.array(d.t_out_debiased, float)
    for t in range(i0, i1):
        at = datetime.fromtimestamp(us[t] / 1e6, UTC)
        hour = at.replace(minute=0)
        rec = decisions.get(hour.isoformat())
        vals = ((rec or {}).get("inputs") or {}).get("t_out")
        if vals:
            t_out[t] = vals[(at.minute // 15)]
    q = np.array(d.q_heat_kwh, float)
    q[i0:i1] = 0.0
    dhw = np.array(d.dhw)
    dhw[i0:i1] = False
    return replace(d, t_out_debiased=t_out, t_out_filled=None, q_heat_kwh=q, dhw=dhw)


def _forecast(rec: Mapping[str, Any], at: datetime) -> dict[str, Any]:
    base = int(at.timestamp() * 1e6) + STEP_US // 2
    return {
        "forecast": [
            {
                "datetime": datetime.fromtimestamp((base + i * STEP_US) / 1e6, UTC).isoformat(),
                "temperature": v,
            }
            for i, v in enumerate(rec["inputs"]["t_out"])
        ]
    }


def _comfort(rec: Mapping[str, Any]) -> dict[str, dict[str, float]]:
    c = rec["inputs"]["comfort"]
    helpers = c.get("from_helpers") or {}
    rooms = c["rooms"]
    return {
        "floor": {r: c["floor_c"][i] for i, r in enumerate(rooms) if r in helpers.get("floor", [])},
        "day_min": {
            r: c["day_min_c"][i] for i, r in enumerate(rooms) if r in helpers.get("day_min", [])
        },
        "window": {k: c["window_h"][k] for k in helpers.get("window", [])},
    }


def _plan_view(rec: Mapping[str, Any], at: datetime, ready_at: datetime) -> dict[str, Any]:
    p = rec.get("plan") or {}
    if "plan_on" not in p:
        return {"status": rec.get("status")}
    on = np.array(p["plan_on"])
    ready = int((ready_at - at).total_seconds() // 900)  # slots before ready_at
    first = np.flatnonzero(on)
    temps = np.array(p["plan_temps"], float)
    return {
        "status": rec["status"],
        "horizon_hours": rec.get("horizon_hours"),
        "first_heat": None
        if not first.size
        else (at + timedelta(minutes=15 * int(first[0]))).isoformat(),
        "heat_slots_to_ready": int(on[:ready].sum()),
        "kwh_el_to_ready": round(float(np.sum(p["plan_elec_slot"][:ready])), 2),
        "kwh_th_horizon": round(float(p["plan_q_kwh"]), 1),
        "kwh_el_horizon": round(float(p["plan_kwh"]), 2),
        "temps_at_ready_c": None
        if ready > on.size  # the horizon ends before ready_at
        else dict(
            zip(
                rec["inputs"]["comfort"]["rooms"],
                (round(float(v), 2) for v in temps[:, ready - 1]),
                strict=True,
            )
        ),
        "water_c": sorted({int(w) for w, o in zip(p["plan_water_c"], on, strict=True) if o and w}),
        "x0": rec.get("origin", {}).get("x0"),
        "valve_setpoints": rec["inputs"].get("valve_setpoints"),
    }


def lookahead(
    d, sp, cfg, decisions, window: vacation.VacationWindow, vs, anchored_until: datetime
) -> dict[str, Any]:
    """Hourly replans from ``ready_at - lookahead_hours``; ``anchored``: the house really coasted
    with no space heat until *anchored_until* (the end of the telemetry gap), so a decision before
    it starts from a measured state the replayed plans agree with."""
    out: dict[str, Any] = {}
    read = vacation.VacationRead(window)
    first_at = window.ready_at - timedelta(hours=vs.lookahead_hours)
    for name, c in (
        ("measured", override(cfg, ("comfort", "valve_setpoints"), "measured")),
        ("schedule", override(cfg, ("comfort", "valve_setpoints"), "schedule")),
    ):
        rows = []
        at = first_at
        while at < window.ready_at:
            rec = decisions.get(at.isoformat())
            if rec is None or not rec.get("inputs", {}).get("t_out"):
                at += timedelta(hours=1)
                continue
            inputs = shadow.LiveInputs(regime="comfort", forecast=_forecast(rec, at), vacation=read)
            model_rec = {"params": rec["model_params"], "model_hash": rec.get("model_hash")}
            dec = shadow.decide(
                sp, model_rec, d, c, at, inputs, comfort=_comfort(rec), vacation_settings=vs
            )
            view = _plan_view(dec, at, window.ready_at)
            rows.append({"t0": at.isoformat(), "anchored": at < anchored_until, **view})
            log.info("%s %s %s", name, at.isoformat(), view.get("first_heat"))
            first = view.get("first_heat")
            if first is not None and datetime.fromisoformat(first) < at + timedelta(hours=1):
                break  # this decision heats now: later decisions would not be anchored on data
            at += timedelta(hours=1)
        out[name] = rows
    return out


def recovery_replay(
    d,
    sp,
    cfg,
    decisions,
    window: vacation.VacationWindow,
    vs,
    first_at: datetime,
    vacation_model_at: Callable[[datetime], shadow.VacationModel] | None = None,
) -> dict[str, Any]:
    """Hourly decisions from *first_at* to ``ready_at`` with the recovery check (ADR-0010
    amendment 2026-12-03): each decision starts from the observer on the measured house (what the
    live check would have seen on the house's real trajectory, the telemetry gap bridged), with the
    recorded forecast (its last value held beyond it), helper levels and model parameters, the
    live observer age (``live_min_observer_slots`` 8) and the measured valve setpoints.
    *vacation_model_at* gives the three-node model's inputs at a decision (``--model
    air_slab_walls``): the plan and the check then simulate it."""
    c = override(cfg, ("comfort", "valve_setpoints"), "measured")
    read = vacation.VacationRead(window)
    rows: list[dict[str, Any]] = []
    at = first_at
    while at < window.ready_at:
        rec = decisions.get(at.isoformat())
        if rec is None or not rec.get("inputs", {}).get("t_out"):
            rows.append({"t0": at.isoformat(), "status": "no_record"})
            at += timedelta(hours=1)
            continue
        inputs = shadow.LiveInputs(regime="comfort", forecast=_forecast(rec, at), vacation=read)
        model_rec = {"params": rec["model_params"], "model_hash": rec.get("model_hash")}
        started = time.perf_counter()
        try:
            dec = shadow.decide(
                sp,
                model_rec,
                d,
                c,
                at,
                inputs,
                comfort=_comfort(rec),
                vacation_settings=vs,
                min_observer_slots=8,
                vacation_model=vacation_model_at(at) if vacation_model_at else None,
            )
        except ValueError as exc:  # the raw window ends before the horizon does
            rows.append({"t0": at.isoformat(), "status": "error", "error": str(exc)})
            at += timedelta(hours=1)
            continue
        elapsed = time.perf_counter() - started
        v = dec["inputs"]["vacation"]
        solves = (dec.get("plan") or {}).get("solves") or []
        rows.append(
            {
                "t0": at.isoformat(),
                "elapsed_s": round(elapsed, 2),
                "solve_s_max": round(max((s["solve_s"] for s in solves), default=0.0), 2),
                "solve_statuses": sorted({s["status"] for s in solves}),
                "planning_model": dec["planning_model"]["name"],
                "planning_reason": dec["planning_model"]["reason"],
                "recovery_check": v.get("recovery_check"),
                "recovery_start": v.get("recovery_start"),
                "return_minimum_c": v.get("return_minimum_c"),
                **_plan_view(dec, at, window.ready_at),
            }
        )
        log.info("%s %s %s", at.isoformat(), v.get("recovery_check"), rows[-1].get("first_heat"))
        at += timedelta(hours=1)
    checks = [r for r in rows if r.get("recovery_check")]
    extended = [r["t0"] for r in checks if r["recovery_check"]["horizon_extended"]]
    due = [r["t0"] for r in checks if r["recovery_check"]["warmup_due_now"]]
    heat_now = [
        r["t0"]
        for r in rows
        if r.get("first_heat")
        and datetime.fromisoformat(r["first_heat"])
        < datetime.fromisoformat(r["t0"]) + timedelta(hours=1)
    ]
    slack = [r["recovery_check"]["slack_hours"] for r in checks]
    margin = [(r["t0"], r["recovery_check"].get("margin_hours")) for r in checks]
    late = [t for t, m in margin if m is not None and m < 0]
    return {
        "rows": rows,
        "summary": {
            "decisions": len(rows),
            "checked": len(checks),
            "first_extended": extended[0] if extended else None,
            "extended_count": len(extended),
            "first_due_now": due[0] if due else None,
            "first_heating_now": heat_now[0] if heat_now else None,
            "min_slack_hours": min((x for x in slack if x is not None), default=None),
            "min_margin_hours": min((m for _t, m in margin if m is not None), default=None),
            "first_margin_negative": late[0] if late else None,
            "unreachable": sum(1 for r in checks if r["recovery_check"]["reachable"] is False),
            "planning_models": sorted({str(r.get("planning_model")) for r in checks}),
            "max_solve_s": max((r.get("solve_s_max", 0.0) for r in rows), default=None),
            "max_elapsed_s": max((r.get("elapsed_s", 0.0) for r in rows), default=None),
        },
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("command", choices=("heat", "lookahead", "recovery"))
    ap.add_argument("--from", dest="first", default=None, help="recovery: first decision (UTC)")
    ap.add_argument("--recovery-factor", type=float, default=None, help="recovery: the factor")
    ap.add_argument(
        "--model",
        choices=("air_slab", "air_slab_walls"),
        default="air_slab",
        help="recovery: the planning model (air_slab_walls needs --walls-prior)",
    )
    ap.add_argument("--walls-prior", default=None, help="recovery: the three-node prior id")
    ap.add_argument("--records", required=True, type=Path, help="copied climate_decisions")
    ap.add_argument("--prior", required=True)
    ap.add_argument("--start", required=True, help="first instant of the raw window (UTC)")
    ap.add_argument("--end", required=True, help="end of the raw window (UTC)")
    ap.add_argument("--live-from", default="2026-11-18T13:30Z", help="heat check: live control")
    ap.add_argument("--vacation", default=None, help="Leave,Return (UTC)")
    ap.add_argument("--gap", default=None, help="heat-pump telemetry gap start,end (UTC)")
    ap.add_argument("--prometheus-url", default=None)
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--config", default=str(_PROJECT / "config" / "climate.yaml"))
    ap.add_argument("--mpc-config", default=str(_PROJECT / "config" / "climate-mpc.yaml"))
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    root = resolve_data_dir(args.data_dir)
    ccfg = load_climate_config(args.config)
    cfg = load_mpc_config(args.mpc_config)
    site = load_site(root / SITE_FILE)
    sp = shadow.load_prior(root, args.prior)
    base_url = extract_prom.resolve_base_url(args.prometheus_url)
    start, end = _utc(args.start), _utc(args.end)
    raw_dir = root / OUT_DIR / "raw"
    series = aa.fetch(base_url, start, end, raw_dir / f"live-{start:%Y%m%dT%H}-{end:%Y%m%dT%H}.npz")
    d = shadow.build_live_data(series, start=start, end=end, config=ccfg, site=site)
    decisions = read_decisions(args.records)
    report: dict[str, Any] = {
        "command": args.command,
        "prior_id": sp.prior_id,
        "mpc_config_sha256": cfg.sha256,
    }
    if not (args.vacation and args.gap):
        ap.error("--vacation and --gap are required")
    leave, ret = (_utc(x) for x in args.vacation.split(","))
    gap = (_utc(args.gap.split(",")[0]), _utc(args.gap.split(",")[1]))
    d = bridge_gap(d, decisions, gap)
    if args.command == "heat":
        share = mode_share(base_url, d, raw_dir / f"mode-{start:%Y%m%dT%H}-{end:%Y%m%dT%H}.npy")
        params = next(reversed(decisions.values()))["model_params"]
        live = Live(d, sp, cfg, share, params)
        groups: list[tuple[str, Callable[[str], bool]]] = [
            ("live_before_the_vacation", lambda t0: datetime.fromisoformat(t0) < leave),
            ("after_the_telemetry_gap", lambda t0: datetime.fromisoformat(t0) >= gap[1]),
        ]
        report.update(heat_check(live, sp, decisions, _utc(args.live_from), groups))
    else:
        vs = vacation.VacationSettings()
        window = vacation.VacationWindow(
            leave, ret, ret - timedelta(minutes=vs.ready_margin_minutes)
        )
        if args.command == "lookahead":
            report["lookahead"] = lookahead(d, sp, cfg, decisions, window, vs, gap[1])
        else:
            first = _utc(args.first) if args.first else leave
            if args.recovery_factor is not None:
                vs = replace(vs, recovery_factor=args.recovery_factor)
            vm_at = None
            if args.model == "air_slab_walls":
                if not args.walls_prior:
                    ap.error("--model air_slab_walls needs --walls-prior")
                import vacation_thermal_fit as vtf  # lazy: it imports this module

                gain = vtf.fetch_gain(
                    base_url,
                    start,
                    end,
                    root / vtf.OUT_DIR / "raw" / f"gain-live-{start:%Y%m%dT%H}-{end:%Y%m%dT%H}.npz",
                )
                gain_series = vtf.gain_raw_series(gain)
                prior = walls.find_walls_prior(root, args.walls_prior)
                vs = replace(vs, walls_prior=prior.prior_id)
                spans = [(int(leave.timestamp() * 1e6), int(ret.timestamp() * 1e6))]

                def vm_at(at: datetime) -> shadow.VacationModel:
                    return vtf.vacation_model_at(d, prior, gain_series, spans, at, cfg)
            else:
                vs = replace(vs, model="air_slab")
            report["model"] = args.model
            report["recovery"] = recovery_replay(
                d, sp, cfg, decisions, window, vs, first, vacation_model_at=vm_at
            )
    run_id = args.run_id or f"{args.command}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    path = root / OUT_DIR / f"{run_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=1, default=str))
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
