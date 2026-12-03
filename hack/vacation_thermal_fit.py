#!/usr/bin/env python3
"""Fit and sanity-check the three-node vacation thermal model (ADR-0011). Read-only.

Joint fit of :mod:`battery_optimizer.climate.walls` (air, slab, walls; measured internal
electricity; the datasheet heat cap) on

* the **coasting windows** of the past whole-house absences (Leave to the first heating slot,
  open loop from the observer's state at Leave, heating off, nobody home);
* the two **warm-ups** of the first vacation (``--warmups``, UTC starts: the safe-state warm-up of
  2026-12-01 and the planned one of 2026-12-02), driven by the measured heat;
* the **live days** (``--live-window``, outside the vacation): 12 h predictions every 3 h from the
  observer, driven by the measured heat.

Each group's residuals are weighted to the same total, so no group dominates.  The heat law is
then fitted on the observer's slab states of the live heating slots: ``h_e`` and the scale of the
datasheet cap by least squares, the scale then lowered to a low quantile of the slots where the cap
binds (under-estimating the capacity only starts a warm-up early).

Sanity checks, the current model (the live prior with the decisions' re-estimated ``ua``/``q0``)
side by side: coasting leave-one-absence-out RMSE up to 120 h, the warm-up replays at 12 and 24 h,
predicted over measured heat where water minus slab exceeds 10 K, and the live 12 h RMSE.

Data: the raw caches of ``hack/absence_analysis.py`` (``absence-analysis/raw``) and of
``hack/climate_vacation_followup.py`` (``climate-vacation-followup/raw``), the decision records
(``--records``, to bridge the telemetry gap like the follow-up does) and the internal-gain series
fetched here (cached under ``vacation-thermal-model/raw``; Prometheus read only, e.g. a
``kubectl port-forward`` of the long-term instance).  Outputs go to
``<data_dir>/analysis/v1/vacation-thermal-model/<run-id>/`` (``report.json``, ``report.md``) and
the fitted prior to ``<data_dir>/analysis/v1/climate-walls/priors/<prior id>/prior.json``: private
household data, never committed.

Usage:
    uv run python hack/vacation_thermal_fit.py --absences <file.json> --prior <prior id> \\
        --records <decision records> --vacation <leave>,<return> --gap <start>,<end> \\
        --live-window <start>,<end> --warmups <start>,<start> \\
        --prometheus-url http://localhost:19090 [--data-dir <store>] [--run-id <name>]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import numpy as np
from scipy.linalg import solve_discrete_are
from scipy.optimize import least_squares

_PROJECT = Path(__file__).resolve().parent.parent
for _p in (_PROJECT / "src", _PROJECT / "hack"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import absence_analysis as aa  # noqa: E402
import climate_vacation_followup as fu  # noqa: E402

from battery_optimizer import extract_prom  # noqa: E402
from battery_optimizer.climate import b2d, fit, shadow, thermal, vacation, walls  # noqa: E402
from battery_optimizer.climate.config import load_climate_config  # noqa: E402
from battery_optimizer.climate.data import SITE_FILE, ClimateData, load_site  # noqa: E402
from battery_optimizer.climate.mpc_config import load_mpc_config, override  # noqa: E402
from battery_optimizer.features import RawSeries  # noqa: E402
from battery_optimizer.paths import resolve_data_dir, write_part_atomic  # noqa: E402
from battery_optimizer.service.history import fetch_points  # noqa: E402

log = logging.getLogger("vacation_thermal_fit")
OUT_DIR = Path("analysis") / "v1" / "vacation-thermal-model"
PRIORS_DIR = Path("analysis") / "v1" / "climate-walls" / "priors"
STEP_US = 900 * 1_000_000
SLOTS_H = 4
#: the internal-gain series of the live model (gross load = grid - charge + discharge; the
#: heat-pump branch meter), cached under ``vacation-thermal-model/raw``
GAIN_SOURCES = walls.GAIN_SOURCES
COAST_MAX_H = 168
LIVE_STEP_H = 3
LIVE_LEAD_H = 12
WARMUP_H = 24
FILTER_DAYS = 14
#: process noise per slot (K^2): air, slab, walls (the walls are slow and smooth)
PROCESS_VAR = (2.5e-3, 1e-3, 1e-5)
MEAS_VAR = thermal.MEASUREMENT_SIGMA_K**2
CAP_QUANTILE = 0.75
RUNNING_KW = 0.5  # a heating slot whose heat is above this ran the compressor
SPREAD_K = 10.0  # the heat check's water-minus-slab threshold
#: search box of the free parameters
BOX: dict[str, tuple[float, float]] = {
    "c_a": (0.5, 20.0),
    "c_s": (0.5, 60.0),
    "c_e": (5.0, 400.0),
    "k": (0.3, 10.0),
    "k_ae": (0.05, 5.0),
    "ua_e": (0.0, 0.5),
    "ua_a": (0.0, 0.3),
    "g_el": (0.5, 1.2),
    "q_c": (0.0, 1.5),
    "q_occ": (-0.5, 1.5),
    "g_s": (0.0, 5.0),
    "h_e": (0.1, 3.0),
    "scale": (0.3, 1.5),
}
START = {
    "c_a": 2.5,
    "c_s": 12.0,
    "c_e": 60.0,
    "k": 2.0,
    "k_ae": 0.5,
    "ua_e": 0.08,
    "ua_a": 0.03,
    "g_el": 1.0,
    "q_c": 0.05,
    "q_occ": 0.1,
    "g_s": 0.3,
    "h_e": 0.5,
    "scale": 0.8,
}
#: held in the fit: every kWh of non-heat-pump electricity ends as heat indoors
FIXED = {"g_el": 1.0}
#: weight of a kW of heat-law residual against a K of temperature residual
HEAT_K_PER_KW = 0.25


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@dataclass
class Window:
    """One stretch of raw data on the 15-minute grid with every model input."""

    label: str
    d: ClimateData
    outdoor: np.ndarray
    q: np.ndarray  # measured space heat, kW (DHW slots 0, unknown NaN)
    p_el: np.ndarray  # internal electricity, kW
    occupied: np.ndarray  # 1 occupied, 0 inside an absence
    diurnal: np.ndarray  # the live prior's diurnal columns

    def slot(self, at: datetime) -> int:
        return int(np.searchsorted(self.d.starts_us, int(at.timestamp() * 1e6), side="right")) - 1


def fetch_gain(base_url: str, start: datetime, end: datetime, cache: Path) -> dict[str, Any]:
    if not cache.exists():
        arrays: dict[str, np.ndarray] = {}
        with httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0)) as client:
            for key, (entity, metric) in GAIN_SOURCES.items():
                pts = fetch_points(client, base_url, entity, metric, start, end)
                t = np.array([extract_prom.to_micros(p.ts) for p in pts], dtype=np.int64)
                v = np.array([p.value for p in pts], dtype=np.float64)
                order = np.argsort(t, kind="stable")
                t, v = t[order], v[order]
                keep = np.r_[True, np.diff(t) > 0] if t.size else np.zeros(0, bool)
                arrays[f"{key}_t"], arrays[f"{key}_v"] = t[keep], v[keep]
        cache.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(cache, **arrays)
    raw = np.load(cache)
    return {k: (raw[f"{k}_t"], raw[f"{k}_v"]) for k in GAIN_SOURCES}


def gain_raw_series(raw: Mapping[str, Any]) -> dict[str, RawSeries]:
    return {
        key: RawSeries(
            entity=GAIN_SOURCES[key][0], metric=GAIN_SOURCES[key][1], unit="", t_us=t, values=v
        )
        for key, (t, v) in raw.items()
    }


def internal_gain(raw: Mapping[str, Any], starts_us: np.ndarray) -> np.ndarray:
    """``P_el`` per slot with the live model's own rules (:func:`walls.gain_history`)."""
    return walls.gain_history(gain_raw_series(raw), np.r_[starts_us, starts_us[-1] + STEP_US])


def make_window(label, d, gain_raw, absences_utc, diurnal_harmonics) -> Window:
    occ = np.ones(d.n)
    for lo, hi in absences_utc:
        a, b = (int(x.timestamp() * 1e6) for x in (lo, hi))
        occ[(d.starts_us >= a) & (d.starts_us < b)] = 0.0
    hour_frac, weekend = b2d.slot_calendar(d)
    q = np.where(d.dhw, 0.0, d.q_heat_kw)
    q = np.where(d.cooling, np.nan, q)
    return Window(
        label=label,
        d=d,
        outdoor=shadow.outdoor_series(d),
        q=q,
        p_el=internal_gain(gain_raw, d.starts_us),
        occupied=occ,
        diurnal=b2d.diurnal_matrix(hour_frac, weekend, diurnal_harmonics),
    )


# ---------------------------------------------------------------------------
# Models: the new three-node model and the current two-state model on one interface
# ---------------------------------------------------------------------------


class NewModel:
    name = walls.MODEL_NAME

    def __init__(self, params: Mapping[str, float], n_diurnal: int):
        self.params = dict(params)
        self.ad, self.bd = walls.matrices(self.params, n_diurnal)
        self.n = 3
        h = np.array([[1.0, 0.0, 0.0]])
        pv = solve_discrete_are(self.ad.T, h.T, np.diag(PROCESS_VAR), np.array([[MEAS_VAR]]))
        self.gain = (pv @ h.T / (h @ pv @ h.T + MEAS_VAR)).ravel()

    def w(self, win: Window, lo: int, hi: int, occupied=None, q=None) -> np.ndarray:
        occ = win.occupied[lo:hi] if occupied is None else occupied
        extra = walls.extra_columns(win.p_el[lo:hi], occ, win.diurnal[lo:hi])
        qq = win.q[lo:hi] if q is None else q
        return np.column_stack(
            [qq, win.outdoor[lo:hi], win.d.solar[lo:hi], np.ones(hi - lo), extra]
        )

    def init(self, y: float, t_out: float) -> np.ndarray:
        p = self.params
        te = (p["k_ae"] * y + p["ua_e"] * t_out) / (p["k_ae"] + p["ua_e"])
        return np.array([y, y, te])


class CurrentModel:
    name = "air_slab"

    def __init__(self, sp: shadow.ShadowPrior, params: Mapping[str, float]):
        self.model = sp.prior.model(dict(params))
        self.ad, self.bd = self.model.ad, self.model.bd
        self.gain = self.model.gain
        self.n = 2

    def w(self, win: Window, lo: int, hi: int, occupied=None, q=None) -> np.ndarray:
        qq = win.q[lo:hi] if q is None else q
        return np.column_stack(
            [qq, win.outdoor[lo:hi], win.d.solar[lo:hi], np.ones(hi - lo), win.diurnal[lo:hi]]
        )

    def init(self, y: float, t_out: float) -> np.ndarray:
        return np.array([y, y])


def _interp_nan(y: np.ndarray) -> np.ndarray:
    ok = np.isfinite(y)
    if ok.all() or not ok.any():
        return y
    i = np.arange(y.size)
    return np.interp(i, i[ok], y[ok])


def filter_to(model, win: Window, t0: int, days: int = FILTER_DAYS) -> np.ndarray | None:
    """Steady-state Kalman filter over *days* before slot *t0*: the state at its start.

    Holes are bridged for the fit (air interpolated, unknown heat 0, outdoor held); the live
    observer (:class:`walls.WallsObserver`) handles them slot by slot."""
    lo = max(1, t0 - days * 96)
    y = _interp_nan(win.d.t_air[lo - 1 : t0])
    if not np.isfinite(y).all():
        return None
    w = model.w(win, lo, t0)
    w[:, 0] = np.nan_to_num(w[:, 0])
    w = np.nan_to_num(w)
    h = np.zeros(model.n)
    h[0] = 1.0
    ikh = np.eye(model.n) - np.outer(model.gain, h)
    a_f = ikh @ model.ad
    drive = (w @ model.bd.T) @ ikh.T + np.outer(y[1:], model.gain)
    x0 = model.init(float(y[0]), float(win.outdoor[lo]))
    xs = thermal.simulate(a_f, drive, x0)
    return xs[-1]


def open_loop(model, win: Window, x0, t0: int, n: int, occupied=None, q=None) -> np.ndarray:
    """Air temperature at the end of slots ``t0..t0+n-1``."""
    w = model.w(win, t0, t0 + n, occupied, q)
    w = np.nan_to_num(w)
    return thermal.simulate(model.ad, w @ model.bd.T, x0)[1:, 0]


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------


@dataclass
class Coast:
    win: Window
    t0: int
    n: int


@dataclass
class Origin:
    win: Window
    t0: int
    n: int
    group: str


def coast_cases(absences: Sequence[aa.Absence], wins: Mapping[str, Window]) -> list[Coast]:
    out = []
    for a in absences:
        if a.t_coast_end - a.t_leave < aa.MIN_COAST_H * SLOTS_H:
            continue
        out.append(Coast(wins[a.label], a.t_leave, min(a.t_coast_end - a.t_leave, COAST_MAX_H * 4)))
    return out


def live_origins(win: Window, spans: Sequence[tuple[datetime, datetime]]) -> list[Origin]:
    out = []
    n = LIVE_LEAD_H * SLOTS_H
    for lo_at, hi_at in spans:
        t = win.slot(lo_at) + FILTER_DAYS * 0  # the window starts early enough
        t = max(t, 96 * 3)
        end = win.slot(hi_at)
        while t + n <= end:
            y = win.d.t_air[t : t + n]
            if np.isfinite(win.q[t : t + n]).all() and np.isfinite(y).mean() > 0.9:
                out.append(Origin(win, t, n, "live"))
            t += LIVE_STEP_H * SLOTS_H
    return out


def warmup_origins(win: Window, starts: Sequence[datetime]) -> list[Origin]:
    return [Origin(win, win.slot(at), WARMUP_H * SLOTS_H, "warmup") for at in starts]


# ---------------------------------------------------------------------------
# Fit
# ---------------------------------------------------------------------------


@dataclass
class HeatData:
    """The live heating slots of the heat law: indices into the window and their inputs."""

    win: Window
    lo: int
    idx: np.ndarray
    q: np.ndarray
    cap: np.ndarray
    t_out: np.ndarray
    water: np.ndarray
    t_air: np.ndarray

    def slab(self, model) -> np.ndarray:
        st = slab_states(model, self.win, self.lo, int(self.idx.max()) + 1)
        return st[self.idx - self.lo, 1]


class Objective:
    def __init__(self, coasts, origins, n_diurnal, fixed, heat: HeatData | None, free):
        self.coasts, self.origins = coasts, origins
        self.n_diurnal, self.fixed = n_diurnal, dict(fixed)
        self.heat = heat
        self.free = [n for n in free if n not in self.fixed]
        self.groups = {
            "coast": len(coasts),
            **{g: sum(o.group == g for o in origins) for g in ("live", "warmup")},
            "heat": 0 if heat is None else int(heat.idx.size),
        }

    def params(self, th) -> dict[str, float]:
        return {**self.fixed, **dict(zip(self.free, th, strict=True))}

    def residuals(self, th, *, detail: bool = False):
        p = self.params(th)
        m = NewModel(p, self.n_diurnal)
        parts: dict[str, list[np.ndarray]] = {"coast": [], "live": [], "warmup": [], "heat": []}
        if self.heat is not None and "h_e" in p:
            h = self.heat
            law = walls.DatasheetHeatLaw(p["h_e"], p["scale"])
            pred = h.cap * law.power(h.t_out, h.water, h.slab(m))
            parts["heat"].append(HEAT_K_PER_KW * np.nan_to_num(pred - h.q))
        for c in self.coasts:
            x0 = filter_to(m, c.win, c.t0)
            pred = open_loop(m, c.win, x0, c.t0, c.n)
            r = (pred - c.win.d.t_air[c.t0 : c.t0 + c.n])[3::4]
            parts["coast"].append(np.nan_to_num(r))
        for o in self.origins:
            x0 = filter_to(m, o.win, o.t0)
            pred = open_loop(m, o.win, x0, o.t0, o.n)
            r = (pred - o.win.d.t_air[o.t0 : o.t0 + o.n])[3::4]
            parts[o.group].append(np.nan_to_num(r))
        if detail:
            return parts
        out = []
        for g, rs in parts.items():
            if not rs:
                continue
            r = np.concatenate(rs)
            out.append(r / np.sqrt(r.size))
        return np.concatenate(out)


def fit_params(obj: Objective, start: Mapping[str, float]) -> tuple[dict[str, float], Any]:
    lo = np.array([BOX[n][0] for n in obj.free])
    hi = np.array([BOX[n][1] for n in obj.free])
    x0 = np.clip([start[n] for n in obj.free], lo + 1e-6 * (hi - lo), hi - 1e-6 * (hi - lo))
    r = least_squares(obj.residuals, x0, bounds=(lo, hi), x_scale="jac", max_nfev=200)
    return obj.params(r.x), r


# ---------------------------------------------------------------------------
# Heat law
# ---------------------------------------------------------------------------


def slab_states(model, win: Window, lo: int, hi: int) -> np.ndarray:
    """Filtered states at every slot start of ``[lo, hi)`` (steady-state filter from ``lo``)."""
    y = _interp_nan(win.d.t_air[lo - 1 : hi])
    w = np.nan_to_num(model.w(win, lo, hi))
    h = np.zeros(model.n)
    h[0] = 1.0
    ikh = np.eye(model.n) - np.outer(model.gain, h)
    drive = (w @ model.bd.T) @ ikh.T + np.outer(y[1:], model.gain)
    xs = thermal.simulate(ikh @ model.ad, drive, model.init(float(y[0]), float(win.outdoor[lo])))
    return xs[:-1]


def heat_slots(win: Window, heat_dhw: np.ndarray, states: np.ndarray, lo: int, cap_meas):
    tft = win.d.columns["flow_target_temp_mean_c"]
    sel = (
        (heat_dhw == 1.0)
        & ~win.d.dhw
        & ~win.d.cooling
        & np.isfinite(win.d.q_heat_kw)
        & np.isfinite(tft)
        & np.isfinite(cap_meas)
    )
    sel[:lo] = False
    sel[lo + states.shape[0] :] = False
    idx = np.flatnonzero(sel)
    return idx, tft


def low_bias_law(h_e, s_fit, hd: HeatData, slab):
    """The jointly fitted law with its cap scale lowered to what the unit delivered regularly when
    pushed: the :data:`CAP_QUANTILE` quantile of ``q / (valve cap * table)`` over the running
    slots with water more than :data:`SPREAD_K` above the room air (warm-up slots), and never
    above the fitted scale.  Under-estimating the capacity only starts a warm-up early;
    over-estimating it risks a cold return."""
    q, cap, t_out, water = hd.q, hd.cap, hd.t_out, hd.water
    table = walls.capacity_kw(t_out, water)
    ratio = q / np.maximum(cap * table, 1e-6)
    running = q > RUNNING_KW
    pushed = running & (water - hd.t_air > SPREAD_K)
    binding = h_e * (water - slab) > s_fit * table
    base = ratio[pushed] if pushed.sum() >= 10 else ratio[running]
    s_low = float(min(s_fit, np.quantile(base, CAP_QUANTILE)))
    qs = (0.5, 0.75, 0.9, 1.0)
    return walls.DatasheetHeatLaw(float(h_e), s_low), {
        "slots": int(q.size),
        "running_slots": int(running.sum()),
        "pushed_slots": int(pushed.sum()),
        "h_e": float(h_e),
        "scale_ls": float(s_fit),
        "scale_low": s_low,
        "binding_slots_ls": int((binding & running).sum()),
        "ratio_running_q50_q75_q90_max": [_r(np.quantile(ratio[running], x)) for x in qs],
        "ratio_pushed_q50_q75_q90_max": [_r(np.quantile(ratio[pushed], x)) for x in qs]
        if pushed.any()
        else None,
        "pushed_heat_kw_q50_q90_max": [_r(np.quantile(q[pushed], x), 2) for x in (0.5, 0.9, 1.0)]
        if pushed.any()
        else None,
    }


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def _r(v, nd: int = 3):
    try:
        f = float(v)
    except TypeError, ValueError:
        return None
    return round(f, nd) if np.isfinite(f) else None


def coast_errors(model, c: Coast, occupied_override: bool) -> dict[str, Any]:
    x0 = filter_to(model, c.win, c.t0)
    occ = np.zeros(c.n) if occupied_override else None
    pred = open_loop(model, c.win, x0, c.t0, c.n, occupied=occ)
    obs = c.win.d.t_air[c.t0 : c.t0 + c.n]
    out = {}
    for lead in (24, 48, 72, 120):
        k = lead * SLOTS_H
        if k > c.n:
            continue
        e = pred[:k] - obs[:k]
        e = e[np.isfinite(e)]
        out[f"{lead}h"] = {
            "rmse_k": _r(np.sqrt(np.mean(e**2))),
            "bias_k": _r(e.mean()),
            "error_at_lead_k": _r(pred[k - 1] - obs[k - 1]),
        }
    return out


def pooled(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out = {}
    for lead in ("24h", "48h", "72h", "120h"):
        es = [r[lead] for r in rows if lead in r]
        if es:
            out[lead] = {
                "cases": len(es),
                "rmse_k": _r(np.sqrt(np.mean([e["rmse_k"] ** 2 for e in es]))),
                "bias_k": _r(np.mean([e["bias_k"] for e in es])),
                "error_at_lead_k": _r(
                    np.mean([e["error_at_lead_k"] for e in es if e["error_at_lead_k"] is not None])
                ),
            }
    return out


def origin_errors(model, origins: Sequence[Origin], leads=(6, 12, 24)) -> dict[str, Any]:
    errs: dict[int, list[float]] = {h: [] for h in leads}
    for o in origins:
        x0 = filter_to(model, o.win, o.t0)
        pred = open_loop(model, o.win, x0, o.t0, o.n)
        for h in leads:
            j = h * SLOTS_H - 1
            if j < o.n:
                e = pred[j] - o.win.d.t_air[o.t0 + j]
                if np.isfinite(e):
                    errs[h].append(float(e))
    return {
        f"{h}h": {
            "n": len(v),
            "rmse_k": _r(np.sqrt(np.mean(np.square(v)))),
            "bias_k": _r(np.mean(v)),
        }
        for h, v in errs.items()
        if v
    }


def warmup_errors(model, o: Origin) -> dict[str, Any]:
    x0 = filter_to(model, o.win, o.t0)
    pred = open_loop(model, o.win, x0, o.t0, o.n)
    y = o.win.d.t_air[o.t0 : o.t0 + o.n]
    out = {"x0": [_r(v, 2) for v in x0], "t_air_start_c": _r(o.win.d.t_air[o.t0 - 1], 2)}
    for h in (6, 12, 24):
        j = h * SLOTS_H - 1
        out[f"{h}h"] = {
            "pred_c": _r(pred[j], 2),
            "meas_c": _r(y[j], 2),
            "error_k": _r(pred[j] - y[j]),
        }
    hit_m = np.flatnonzero(y >= 21.0)
    hit_p = np.flatnonzero(pred >= 21.0)
    out["hours_to_21_meas"] = _r(hit_m[0] / SLOTS_H, 2) if hit_m.size else None
    out["hours_to_21_pred"] = _r(hit_p[0] / SLOTS_H, 2) if hit_p.size else None
    out["heat_kwh"] = _r(np.nansum(o.win.q[o.t0 : o.t0 + o.n]) / SLOTS_H, 1)
    return out


def heat_check(q, pred, spread) -> dict[str, Any]:
    out = {}
    for name, sel in (
        ("all", np.ones(q.size, bool)),
        (f"spread_gt_{SPREAD_K:g}k", spread > SPREAD_K),
    ):
        if sel.sum() == 0:
            out[name] = {"slots": 0}
            continue
        out[name] = {
            "slots": int(sel.sum()),
            "pred_over_meas": _r(pred[sel].sum() / q[sel].sum()),
            "mdape": _r(np.median(np.abs(pred[sel] / np.maximum(q[sel], 0.1) - 1.0))),
            "meas_mean_kw": _r(q[sel].mean(), 2),
        }
    return out


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _utc(text: str) -> datetime:
    at = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _pair(text: str) -> tuple[datetime, datetime]:
    a, b = text.split(",")
    return _utc(a), _utc(b)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--absences", required=True, help="private JSON: [[label, leave, return], ...]")
    ap.add_argument("--prior", required=True, help="the live climate shadow prior id")
    ap.add_argument("--records", required=True, type=Path, help="copied climate_decisions")
    ap.add_argument("--vacation", required=True, help="Leave,Return of the first vacation (UTC)")
    ap.add_argument("--gap", required=True, help="heat-pump telemetry gap start,end (UTC)")
    ap.add_argument("--live-window", required=True, help="raw live window start,end (UTC)")
    ap.add_argument("--warmups", required=True, help="warm-up starts, comma separated (UTC)")
    ap.add_argument("--prometheus-url", default=None)
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--run-id", default=datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"))
    ap.add_argument("--fix", action="append", default=[], help="name=value, held in the fit")
    ap.add_argument("--box", action="append", default=[], help="name=lo,hi: the search box")
    ap.add_argument(
        "--prior-diurnal", action="store_true", help="hold the live prior's diurnal gains"
    )
    ap.add_argument("--lookahead", action="store_true", help="replay the 48 h look-ahead only")
    ap.add_argument("--walls-prior", default=None, help="the walls prior id (--lookahead)")
    ap.add_argument("--skip-loo", action="store_true", help="skip the leave-one-out refits")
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
    nd = sp.prior.n_diurnal
    dg = {f"g{i}": float(sp.prior.params[f"g{i}"]) for i in range(nd)}
    base_url = extract_prom.resolve_base_url(args.prometheus_url)
    tz = ZoneInfo(cfg.timezone)
    leave, ret = _pair(args.vacation)
    gap = _pair(args.gap)
    live_lo, live_hi = _pair(args.live_window)
    warm_starts = [_utc(x) for x in args.warmups.split(",")]
    decisions = fu.read_decisions(args.records)
    last = next(reversed(decisions.values()))
    current_params = dict(last["model_params"])

    spec = json.loads(Path(args.absences).read_text())
    absences_utc = [
        tuple(datetime.fromisoformat(x).replace(tzinfo=tz).astimezone(UTC) for x in (lv, rt))
        for _l, lv, rt in spec
    ]
    raw_dir = root / OUT_DIR / "raw"
    absences: list[aa.Absence] = []
    wins: dict[str, Window] = {}
    for label, lv, rt in spec:
        a = aa.load_absence(label, lv, rt, tz, base_url, root, ccfg, site)
        if a.d.starts_us[-1] > int(gap[0].timestamp() * 1e6):
            a.d = fu.bridge_gap(a.d, decisions, gap)
            a.outdoor = shadow.outdoor_series(a.d)
        a.w = aa.observer_inputs(a, cfg.model.diurnal_harmonics)
        a.t_leave, a.t_return = aa.slot_of(a.d, a.leave), aa.slot_of(a.d, a.ret)
        on = np.flatnonzero(a.d.q_heat_kw[a.t_leave + aa.GRACE_SLOTS : a.t_return] > aa.HEAT_ON_KW)
        a.t_coast_end = a.t_leave + aa.GRACE_SLOTS + int(on[0]) if on.size else a.t_return
        start = datetime.fromtimestamp(a.d.starts_us[0] / 1e6, UTC)
        end = datetime.fromtimestamp(a.d.starts_us[-1] / 1e6 + 900, UTC)
        g = fetch_gain(
            base_url, start, end, raw_dir / f"gain-{label}-{start:%Y%m%d}-{end:%Y%m%d}.npz"
        )
        wins[label] = make_window(label, a.d, g, absences_utc, cfg.model.diurnal_harmonics)
        absences.append(a)
    # the live window (raw cache of the follow-up), the telemetry gap bridged
    series = aa.fetch(
        base_url,
        live_lo,
        live_hi,
        root / fu.OUT_DIR / "raw" / f"live-{live_lo:%Y%m%dT%H}-{live_hi:%Y%m%dT%H}.npz",
    )
    d_live = shadow.build_live_data(series, start=live_lo, end=live_hi, config=ccfg, site=site)
    d_live = fu.bridge_gap(d_live, decisions, gap)
    g = fetch_gain(
        base_url,
        live_lo,
        live_hi,
        raw_dir / f"gain-live-{live_lo:%Y%m%dT%H}-{live_hi:%Y%m%dT%H}.npz",
    )
    live = make_window("live", d_live, g, absences_utc, cfg.model.diurnal_harmonics)
    share = fu.mode_share(
        base_url,
        d_live,
        root / fu.OUT_DIR / "raw" / f"mode-{live_lo:%Y%m%dT%H}-{live_hi:%Y%m%dT%H}.npy",
    )

    if args.lookahead:
        if not args.walls_prior:
            ap.error("--lookahead needs --walls-prior")
        prior = walls.find_walls_prior(root, args.walls_prior)
        gain_series = gain_raw_series(g)
        report = lookahead_report(
            d_live, sp, cfg, decisions, (leave, ret), gap, prior, gain_series, live
        )
        out = root / OUT_DIR / args.run_id
        out.mkdir(parents=True, exist_ok=True)
        (out / "lookahead.json").write_text(json.dumps(report, indent=1, default=str))
        print(json.dumps(report["summary"], indent=1))
        print(out)
        return 0

    coasts = coast_cases(absences, wins)
    spans = [(live_lo + timedelta(days=FILTER_DAYS), leave), (ret, live_hi)]
    lives = live_origins(live, spans)
    warms = warmup_origins(live, warm_starts)
    log.info("coasts %d, live origins %d, warm-ups %d", len(coasts), len(lives), len(warms))

    # gains seen: empty against occupied
    gain_stats = {}
    for label, w in [*wins.items(), ("live", live)]:
        occ = w.occupied > 0.5
        gain_stats[label] = {
            "occupied_mean_kw": _r(np.nanmean(w.p_el[occ]), 3) if occ.any() else None,
            "empty_mean_kw": _r(np.nanmean(w.p_el[~occ]), 3) if (~occ).any() else None,
            "known_share": _r(np.isfinite(w.p_el).mean(), 3),
        }

    log.info("gains %s", json.dumps(gain_stats))
    # the heat law's live heating slots (the vacation's gap left out; its warm-ups kept)
    lo = 96 * 3
    cap_meas = sp.prior.cap.measured(
        fit.comfort_matrix(d_live, d_live.room_temp),
        fit.comfort_matrix(d_live, d_live.room_setpoint),
    )
    idx, tft = heat_slots(live, share, np.zeros((live.d.n - lo, 1)), lo, cap_meas)
    idx = idx[(live.occupied[idx] > 0.5) | (idx >= live.slot(gap[1]))]
    hd = HeatData(
        live,
        lo,
        idx,
        live.d.q_heat_kw[idx],
        cap_meas[idx],
        live.outdoor[idx],
        tft[idx],
        _interp_nan(live.d.t_air)[idx],
    )

    fixed = {**(dg if args.prior_diurnal else {}), **FIXED, **dict(_kv(x) for x in args.fix)}
    if not args.prior_diurnal:
        for name, value in dg.items():
            BOX[name] = (-1.0, 1.0)
            START[name] = value
    for spec_box in args.box:
        name, rng = spec_box.split("=")
        BOX[name.strip()] = tuple(float(v) for v in rng.split(","))  # type: ignore[assignment]
        START[name.strip()] = min(
            max(START[name.strip()], BOX[name.strip()][0]), BOX[name.strip()][1]
        )
    t_fit = time.perf_counter()
    obj = Objective(coasts, [*lives, *warms], nd, fixed, hd, tuple(BOX))
    params, res = fit_params(obj, START)
    log.info("fit %.0f s, cost %.4f, %s", time.perf_counter() - t_fit, res.cost, params)
    span = {n: BOX[n][1] - BOX[n][0] for n in obj.free}
    on_bound = [
        n for n in obj.free if min(params[n] - BOX[n][0], BOX[n][1] - params[n]) <= 1e-3 * span[n]
    ]
    new = NewModel(params, nd)
    cur = CurrentModel(sp, current_params)
    slab_new = hd.slab(new)
    slab_cur = hd.slab(cur)
    law, law_info = low_bias_law(params["h_e"], params["scale"], hd, slab_new)
    air_spread = hd.water - hd.t_air
    heat = {
        "new": heat_check(
            hd.q, hd.cap * law.power(hd.t_out, hd.water, slab_new), hd.water - slab_new
        ),
        "new_ls_scale": heat_check(
            hd.q,
            hd.cap * replace(law, scale=params["scale"]).power(hd.t_out, hd.water, slab_new),
            hd.water - slab_new,
        ),
        "current": heat_check(
            hd.q, hd.cap * sp.prior.law.power(hd.t_out, hd.water, slab_cur), hd.water - slab_cur
        ),
        # the same slots for both models: water more than 10 K above the measured room air
        "new_by_air_spread": heat_check(
            hd.q, hd.cap * law.power(hd.t_out, hd.water, slab_new), air_spread
        ),
        "new_ls_scale_by_air_spread": heat_check(
            hd.q,
            hd.cap * replace(law, scale=params["scale"]).power(hd.t_out, hd.water, slab_new),
            air_spread,
        ),
        "current_by_air_spread": heat_check(
            hd.q, hd.cap * sp.prior.law.power(hd.t_out, hd.water, slab_cur), air_spread
        ),
    }

    # sanity checks
    coast_new = {f"{c.win.label}": coast_errors(new, c, False) for c in coasts}
    coast_cur = {f"{c.win.label}": coast_errors(cur, c, False) for c in coasts}
    loo: dict[str, Any] = {}
    if not args.skip_loo:
        for c in coasts:
            others = [x for x in coasts if x is not c]
            o2 = Objective(others, [*lives, *warms], nd, fixed, hd, tuple(BOX))
            p2, _ = fit_params(o2, params)
            loo[c.win.label] = {
                "params": {k: _r(v, 4) for k, v in p2.items() if not k.startswith("g")},
                "errors": coast_errors(NewModel(p2, nd), c, False),
            }
            log.info("loo %s %s", c.win.label, loo[c.win.label]["errors"].get("120h"))
    report: dict[str, Any] = {
        "prior_id": sp.prior_id,
        "current_params": {k: _r(v, 4) for k, v in current_params.items() if not k.startswith("g")},
        "groups": obj.groups,
        "fit": {
            "params": {
                k: _r(v, 5)
                for k, v in params.items()
                if k == "g_s" or k == "g_el" or not k.startswith("g")
            },
            "on_bound": on_bound,
            "cost": _r(res.cost, 5),
            "nfev": int(res.nfev),
            "derived": derived(params),
        },
        "gain": gain_stats,
        "heat_law": {**law_info, "law": law.to_dict()},
        "heat_check": heat,
        "coast": {
            "new_in_sample": pooled(list(coast_new.values())),
            "new_loo": pooled([v["errors"] for v in loo.values()]) if loo else None,
            "current": pooled(list(coast_cur.values())),
            "per_case_new": coast_new,
            "per_case_current": coast_cur,
            "loo": loo,
        },
        "warmup": {
            o.win.label + "@" + _local(o.win.d, o.t0): {
                "new": warmup_errors(new, o),
                "current": warmup_errors(cur, o),
            }
            for o in warms
        },
        "live_12h": {"new": origin_errors(new, lives), "current": origin_errors(cur, lives)},
    }
    out = root / OUT_DIR / args.run_id
    out.mkdir(parents=True, exist_ok=True)
    prior = walls.WallsPrior(
        params=params,
        n_diurnal=nd,
        law=law,
        process_var=PROCESS_VAR,
        meas_var=MEAS_VAR,
        gain_default_kw=float(
            np.nanmedian(np.concatenate([w.p_el[w.occupied < 0.5] for w in wins.values()]))
        ),
        lineage={
            "fit_run": args.run_id,
            "shadow_prior_id": sp.prior_id,
            "diurnal_gains_from": sp.prior_id,
            "absences": [a.label for a in absences],
            "coasting_cases": [c.win.label for c in coasts],
            "live_window": [live_lo.isoformat(), live_hi.isoformat()],
            "warmups": [x.isoformat() for x in warm_starts],
            "fit_script": "hack/vacation_thermal_fit.py",
        },
    )
    path = root / PRIORS_DIR / prior.prior_id / "prior.json"
    if not path.exists():
        write_part_atomic(path, (json.dumps(prior.to_dict(), indent=1) + "\n").encode())
    report["walls_prior_id"] = prior.prior_id
    report["walls_prior_path"] = str(path)
    (out / "report.json").write_text(json.dumps(report, indent=1, default=str))
    print(json.dumps({k: report[k] for k in ("fit", "heat_law", "walls_prior_id")}, indent=1))
    print(json.dumps({k: report[k] for k in ("heat_check", "live_12h")}, indent=1))
    print(
        json.dumps(
            {k: report["coast"][k] for k in ("new_in_sample", "new_loo", "current")}, indent=1
        )
    )
    print(json.dumps(report["warmup"], indent=1))
    print(out)
    return 0


# ---------------------------------------------------------------------------
# Look-ahead replay of the first vacation, both models
# ---------------------------------------------------------------------------


def vacation_model_at(
    d: ClimateData, prior: walls.WallsPrior, gain_series, windows_us, t0: datetime, cfg
) -> shadow.VacationModel:
    """The service's :meth:`ClimateShadowJob._walls` at *t0*, the observer started afresh on the
    history of *d* (weeks before *t0*)."""
    i0 = int(np.searchsorted(d.starts_us, int(t0.timestamp() * 1e6)))
    p_el = walls.gain_history(gain_series, np.r_[d.starts_us, d.starts_us[-1] + STEP_US])
    occ = walls.occupancy(d.starts_us, windows_us)
    hours = d.local_hour.astype(np.int64)
    p_el[i0:] = walls.gain_forecast(
        p_el[:i0], occ[:i0], hours[:i0], occ[i0:], hours[i0:], prior.gain_default_kw
    )
    p_el = np.where(np.isfinite(p_el), p_el, prior.gain_default_kw)
    hour_frac, weekend = b2d.slot_calendar(d)
    diurnal = b2d.diurnal_matrix(hour_frac, weekend, cfg.model.diurnal_harmonics)
    w_in = shadow.bridge_outages(shadow.walls_observer_inputs(d, diurnal, p_el, occ), d.cooling, i0)
    _xs, _age, state = prior.observer().run(None, d.starts_us[:i0], w_in[:i0], d.t_air[:i0])
    return shadow.VacationModel(prior, state, p_el, occ)


def lookahead_report(d, sp, cfg, decisions, vac, gap, prior, gain_series, live: Window):
    """The 48 h look-ahead of the first vacation replayed hourly (``fu.lookahead``'s decisions)
    with the current and the three-node model side by side, the solve times, and the
    electricity the unit really used from the end of the telemetry gap to ``ready_at``."""
    vs_base = vacation.VacationSettings()
    leave, ret = vac
    window = vacation.VacationWindow(
        leave, ret, ret - timedelta(minutes=vs_base.ready_margin_minutes)
    )
    windows_us = [(int(leave.timestamp() * 1e6), int(ret.timestamp() * 1e6))]
    read = vacation.VacationRead(window)
    c = override(cfg, ("comfort", "valve_setpoints"), "measured")
    out: dict[str, Any] = {"ready_at": window.ready_at.isoformat(), "models": {}}
    for name, vs in (
        ("air_slab", replace(vs_base, model="air_slab")),
        ("air_slab_walls", replace(vs_base, walls_prior=prior.prior_id)),
    ):
        rows = []
        at = window.ready_at - timedelta(hours=vs.lookahead_hours)
        while at < window.ready_at:
            rec = decisions.get(at.isoformat())
            if rec is None or not rec.get("inputs", {}).get("t_out"):
                at += timedelta(hours=1)
                continue
            inputs = shadow.LiveInputs(
                regime="comfort", forecast=fu._forecast(rec, at), vacation=read
            )
            model_rec = {"params": rec["model_params"], "model_hash": rec.get("model_hash")}
            vm = vacation_model_at(d, prior, gain_series, windows_us, at, cfg)
            started = time.perf_counter()
            dec = shadow.decide(
                sp,
                model_rec,
                d,
                c,
                at,
                inputs,
                comfort=fu._comfort(rec),
                vacation_settings=vs,
                vacation_model=vm,
            )
            view = fu._plan_view(dec, at, window.ready_at)
            solves = (dec.get("plan") or {}).get("solves") or []
            view.update(
                planning_model=dec["planning_model"]["name"],
                planning_reason=dec["planning_model"]["reason"],
                decide_s=round(time.perf_counter() - started, 2),
                max_solve_s=round(max((x["solve_s"] for x in solves), default=0.0), 2),
                walls_x0=dec["planning_model"].get("x0"),
            )
            rows.append({"t0": at.isoformat(), "anchored": at < gap[1], **view})
            log.info(
                "%s %s %s %s", name, at.isoformat(), view.get("first_heat"), view.get("status")
            )
            first = view.get("first_heat")
            if first is not None and datetime.fromisoformat(first) < at + timedelta(hours=1):
                break
            if at >= gap[1] + timedelta(hours=2):
                break  # the house was really heated from the gap's end: no longer anchored
            at += timedelta(hours=1)
        out["models"][name] = rows
    # the 72 h horizon (lookahead 66 h) at three decision times, both models: solve time
    timing: dict[str, list[dict[str, Any]]] = {}
    for name, vs in (
        ("air_slab", replace(vs_base, model="air_slab", lookahead_hours=66)),
        ("air_slab_walls", replace(vs_base, walls_prior=prior.prior_id, lookahead_hours=66)),
    ):
        timing[name] = []
        for back in (66, 60, 54):
            at = window.ready_at - timedelta(hours=back)
            rec = decisions.get(at.isoformat())
            if rec is None:
                continue
            inputs = shadow.LiveInputs(
                regime="comfort", forecast=fu._forecast(rec, at), vacation=read
            )
            vm = vacation_model_at(d, prior, gain_series, windows_us, at, cfg)
            started = time.perf_counter()
            dec = shadow.decide(
                sp,
                {"params": rec["model_params"], "model_hash": rec.get("model_hash")},
                d,
                c,
                at,
                inputs,
                comfort=fu._comfort(rec),
                vacation_settings=vs,
                vacation_model=vm,
            )
            solves = (dec.get("plan") or {}).get("solves") or []
            timing[name].append(
                {
                    "t0": at.isoformat(),
                    "horizon_hours": dec.get("horizon_hours"),
                    "status": dec.get("status"),
                    "planning_model": dec["planning_model"]["name"],
                    "max_solve_s": round(max((x["solve_s"] for x in solves), default=0.0), 2),
                    "decide_s": round(time.perf_counter() - started, 2),
                    "solve_statuses": [x["status"] for x in solves],
                }
            )
    out["timing_72h"] = timing
    i_gap = live.slot(gap[1])
    i_ready = live.slot(window.ready_at)
    e = d.e_heat_kwh[i_gap:i_ready]
    out["measured_el_kwh_gap_end_to_ready"] = _r(np.nansum(e), 2)
    summary = {}
    for name, rows in out["models"].items():
        anchored = [r for r in rows if r["anchored"]]
        last = anchored[-1] if anchored else {}
        summary[name] = {
            "decisions": len(rows),
            "last_anchored_t0": last.get("t0"),
            "warmup_start": last.get("first_heat"),
            "temps_at_ready_c": last.get("temps_at_ready_c"),
            "kwh_el_to_ready": last.get("kwh_el_to_ready"),
            "heat_slots_to_ready": last.get("heat_slots_to_ready"),
            "max_solve_s": max((r.get("max_solve_s") or 0 for r in rows), default=None),
            "max_decide_s": max((r.get("decide_s") or 0 for r in rows), default=None),
            "statuses": sorted({r.get("status") for r in rows}),
            "planning": sorted({r.get("planning_model") for r in rows}),
        }
    summary["measured_el_kwh_gap_end_to_ready"] = out["measured_el_kwh_gap_end_to_ready"]
    summary["timing_72h"] = timing
    out["summary"] = summary
    return out


def _kv(text: str) -> tuple[str, float]:
    k, v = text.split("=")
    return k.strip(), float(v)


def derived(p: Mapping[str, float]) -> dict[str, Any]:
    """Time constants and the empty-house balance (no heat, occupancy off, P_el 0.3 kW)."""
    ua_total = p["ua_a"] + p["k_ae"] * p["ua_e"] / (p["k_ae"] + p["ua_e"])
    return {
        "ua_total_kw_per_k": _r(ua_total, 4),
        "walls_tau_h": _r(p["c_e"] / (p["k_ae"] + p["ua_e"]), 1),
        "empty_excess_k_at_0.3kw": _r((p["g_el"] * 0.3 + p["q_c"]) / ua_total, 2),
    }


def _local(d: ClimateData, t: int) -> str:
    at = datetime.fromtimestamp(int(d.starts_us[t]) / 1e6, UTC).astimezone(d.tz)
    return at.strftime("%Y-%m-%dT%H:%M")


if __name__ == "__main__":
    raise SystemExit(main())
