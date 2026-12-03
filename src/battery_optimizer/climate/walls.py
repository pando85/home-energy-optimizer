"""Three-node thermal model for vacation planning (ADR-0011): air, heated slab and slow walls.

Structure (continuous time, hours, kW and kWh/K)::

    C_a dT_a/dt = k (T_s - T_a) + k_ae (T_e - T_a) + ua_a (T_out - T_a)
                  + g_el P_el + q_c + g_s S + occ (q_occ + sum_i g_i D_i)
    C_s dT_s/dt = Q - k (T_s - T_a)
    C_e dT_e/dt = k_ae (T_a - T_e) + ua_e (T_out - T_e)

* the slab is heated by the space heat ``Q`` as in the two-state model;
* the **walls** node ``T_e`` is the slow envelope the two-state model lacks: an empty house settles
  7 to 13 K above outdoor and keeps cooling for days (ADR-0010, "Data from the first vacation");
* ``ua_a`` is the direct air-to-outdoor path (ventilation and windows);
* ``P_el`` is the **measured internal electricity** (whole-house gross load minus the heat-pump
  branch, :func:`internal_gain_kw`), ``q_c`` a fitted constant remainder (the hot-water tank's
  losses, people's base, the part of the sun a clear-sky proxy does not carry) and ``g_s`` the
  clear-sky solar proxy (no radiation series exists);
* ``occ`` is 1 while the house is occupied and 0 inside a vacation window: the occupancy constant
  ``q_occ`` and the diurnal gain ``D`` of the live prior (its fitted ``g0..`` in kW, reused as they
  are) only apply to an occupied house.

The heat law is the datasheet capacity of the unit (:data:`CAPACITY_TABLE`) times one fitted,
low-biased scale as the cap, and the slab law below it:
``Q = valve(T_air) clip(h_e (T_water - T_s), 0, scale * capacity(T_out, T_water))``.

The input vector is ``w = [Q, T_out, S, 1, P_el, occ, occ D_0 .. occ D_{m-1}]``, so the model is an
:class:`~battery_optimizer.climate.mpc_model.RcComfortModel` whose "diurnal" block is
``[P_el, occ, occ D]`` (:func:`extra_columns`): the MILP and its simulation are unchanged.

The state is observed by a Kalman filter with a covariance (:class:`WallsObserver`), persisted by
the service and propagated open loop across a gap: the walls node is not observable within hours.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from battery_optimizer.climate import plant, thermal
from battery_optimizer.climate.mpc_model import RcComfortModel
from battery_optimizer.features import (
    DEFAULT_MAX_GAP_SECONDS,
    DEFAULT_MIN_COVERAGE,
    KIND_COUNTER_DELTA,
    KIND_GAUGE,
    RawSeries,
    Signal,
    signal_columns,
)

__all__ = [
    "CAPACITY_TABLE",
    "MODEL_NAME",
    "PARAM_NAMES",
    "DatasheetHeatLaw",
    "ObserverState",
    "WallsObserver",
    "WallsComfortModel",
    "WallsPrior",
    "capacity_kw",
    "extra_columns",
    "find_walls_prior",
    "gain_forecast",
    "gain_history",
    "internal_gain_kw",
    "load_state",
    "load_walls_prior",
    "matrices",
    "occupancy",
    "save_state",
]

MODEL_NAME = "air_slab_walls"
PRIOR_VERSION = 1
PARAM_NAMES = ("c_a", "c_s", "c_e", "k", "k_ae", "ua_e", "ua_a", "g_el", "q_c", "q_occ", "g_s")

#: Heating capacity (kW) of the unit, Panasonic service manual of the outdoor unit WH-UD09JE5(-1)
#: with the indoor WH-ADC0309J3E5, "Heating Capacity Table" (order PAPAMY1912202AE p.35, identical
#: in PAPAMY1905037CE p.266): rows outdoor air degC, columns water outlet degC.  The -15 and
#: -20 degC rows are left out (the house never sees them; the -15 degC row is irregular);
#: outside the table the nearest edge holds.
CAPACITY_TABLE: dict[str, Any] = {
    "source": (
        "Panasonic service manual WH-UD09JE5-1 (PAPAMY1912202AE) section 8.2.1 Heating Capacity "
        "Table, = PAPAMY1905037CE 21.2.4 (WH-ADC0309J3E5 + WH-UD09JE5)"
    ),
    "t_out_c": [-7.0, 2.0, 7.0, 25.0],
    "water_c": [25.0, 35.0, 45.0, 55.0],
    "kw": [
        [6.39, 6.12, 5.88, 5.90],
        [6.96, 7.00, 6.85, 6.30],
        [9.44, 9.00, 9.00, 8.95],
        [8.27, 8.12, 8.71, 7.83],
    ],
}


def capacity_kw(t_out, water, table: Mapping[str, Any] = CAPACITY_TABLE) -> np.ndarray:
    """Bilinear interpolation of the capacity table, the nearest edge held outside it."""
    xs = np.asarray(table["t_out_c"], float)
    ys = np.asarray(table["water_c"], float)
    z = np.asarray(table["kw"], float)
    t = np.clip(np.asarray(t_out, float), xs[0], xs[-1])
    w = np.clip(np.asarray(water, float), ys[0], ys[-1])
    t, w = np.broadcast_arrays(t, w)
    i = np.clip(np.searchsorted(xs, t, side="right") - 1, 0, xs.size - 2)
    j = np.clip(np.searchsorted(ys, w, side="right") - 1, 0, ys.size - 2)
    fx = (t - xs[i]) / (xs[i + 1] - xs[i])
    fy = (w - ys[j]) / (ys[j + 1] - ys[j])
    return (
        z[i, j] * (1 - fx) * (1 - fy)
        + z[i + 1, j] * fx * (1 - fy)
        + z[i, j + 1] * (1 - fx) * fy
        + z[i + 1, j + 1] * fx * fy
    )


@dataclass(frozen=True)
class DatasheetHeatLaw:
    """``clip(h_e (T_water - T_slab), 0, scale * capacity(T_out, T_water))`` kW (before valves)."""

    h_e: float
    scale: float

    def power(self, t_out, water, t_slab) -> np.ndarray:
        cap = self.scale * capacity_kw(t_out, water)
        return np.clip(self.h_e * (np.asarray(water, float) - t_slab), 0.0, cap)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": "datasheet", "h_e": self.h_e, "scale": self.scale}


def matrices(params: Mapping[str, float], n_diurnal: int) -> tuple[np.ndarray, np.ndarray]:
    """Discrete ``(A, B)`` for ``w = [Q, T_out, S, 1, P_el, occ, occ D...]`` (module docstring);
    *params* holds :data:`PARAM_NAMES` and the diurnal gains ``g0..`` (kW)."""
    p = params
    ca, cs, ce = p["c_a"], p["c_s"], p["c_e"]
    k, kae, uae, uaa = p["k"], p["k_ae"], p["ua_e"], p["ua_a"]
    ac = np.array(
        [
            [-(k + kae + uaa) / ca, k / ca, kae / ca],
            [k / cs, -k / cs, 0.0],
            [kae / ce, 0.0, -(kae + uae) / ce],
        ]
    )
    bc = np.zeros((3, 6 + n_diurnal))
    bc[0, 1:6] = [uaa / ca, p["g_s"] / ca, p["q_c"] / ca, p["g_el"] / ca, p["q_occ"] / ca]
    bc[0, 6:] = np.array([p[f"g{i}"] for i in range(n_diurnal)], float) / ca
    bc[1, 0] = 1.0 / cs
    bc[2, 1] = uae / ce
    return thermal.discretize(ac, bc)


def extra_columns(p_el: np.ndarray, occupied: np.ndarray, diurnal: np.ndarray) -> np.ndarray:
    """The model's "diurnal" block ``[P_el, occ, occ D]`` (``(T, 2 + m)``)."""
    occ = np.asarray(occupied, float)
    d = np.asarray(diurnal, float).reshape(occ.size, -1)
    return np.column_stack([np.asarray(p_el, float), occ, occ[:, None] * d])


#: The live series of the internal gain: ``source key -> (entity, Prometheus metric)``.  Gross
#: load is the grid power plus the battery's discharge minus its charge (AC counters, the
#: battery-planner's definition); the heat-pump branch meter is taken off (data-pipeline record).
GAIN_SOURCES: dict[str, tuple[str, str]] = {
    "walls_grid_w": ("sensor.shellyem_main_channel_1_power", "hass_sensor_power_w"),
    "walls_hp_branch_w": ("sensor.shellyem_main_channel_2_power", "hass_sensor_power_w"),
    "walls_charge_kwh": ("sensor.venus_total_charging_energy", "hass_sensor_energy_kwh"),
    "walls_discharge_kwh": ("sensor.venus_total_discharging_energy", "hass_sensor_energy_kwh"),
}
#: A run of unknown gain slots up to this long holds the last value (a flat base load).
GAIN_HOLD_SLOTS = 16
#: The horizon's gain forecast reads this many trailing days.
GAIN_FORECAST_DAYS = 7


def gain_history(series: Mapping[str, RawSeries], edges_us: np.ndarray) -> np.ndarray:
    """``P_el`` (kW) of every slot between *edges_us* from the raw :data:`GAIN_SOURCES` samples
    (the feature builder's sample-and-hold rules); missing battery counters count as no battery,
    a short hole holds the last value, a longer one is ``NaN``."""
    n = edges_us.size - 1

    def column(key: str, kind: str) -> np.ndarray:
        raw = series.get(key)
        if raw is None or raw.t_us.size == 0:
            return np.full(n, np.nan)
        sig = Signal(raw.entity, key, kind)
        cols = signal_columns(
            sig,
            raw.t_us,
            raw.values,
            edges_us,
            max_gap_seconds=DEFAULT_MAX_GAP_SECONDS,
            min_coverage=DEFAULT_MIN_COVERAGE,
        )
        return np.asarray(cols[sig.columns()[0]], float)

    grid = column("walls_grid_w", KIND_GAUGE) / 1000.0
    branch = column("walls_hp_branch_w", KIND_GAUGE) / 1000.0
    hours = np.diff(edges_us) / 3.6e9
    battery = []
    for key in ("walls_charge_kwh", "walls_discharge_kwh"):
        raw = series.get(key)
        if raw is None or raw.t_us.size == 0:
            kwh = np.zeros(n)
        else:  # no battery before its counters' first sample (commissioning)
            kwh = np.where(edges_us[1:] <= raw.t_us[0], 0.0, column(key, KIND_COUNTER_DELTA))
        battery.append(kwh / hours)
    p = internal_gain_kw(grid - battery[0] + battery[1], branch)
    out = p.copy()
    last, run = np.nan, 0
    for i in range(n):
        if np.isfinite(out[i]):
            last, run = out[i], 0
        elif run < GAIN_HOLD_SLOTS:
            out[i] = last
            run += 1
    return out


def occupancy(starts_us: np.ndarray, windows: Sequence[tuple[int, int]]) -> np.ndarray:
    """1.0 for an occupied slot, 0.0 for a slot starting inside a vacation ``[start, end)``
    (UTC microseconds)."""
    t = np.asarray(starts_us, np.int64)
    occ = np.ones(t.size)
    for lo, hi in windows:
        occ[(t >= lo) & (t < hi)] = 0.0
    return occ


def gain_forecast(
    p_hist: np.ndarray,
    occ_hist: np.ndarray,
    hour_hist: np.ndarray,
    occ_horizon: np.ndarray,
    hour_horizon: np.ndarray,
    empty_default_kw: float,
) -> np.ndarray:
    """``P_el`` over the horizon: the median by local hour of the trailing
    :data:`GAIN_FORECAST_DAYS` days with the same occupancy; an empty slot without a day of empty
    history takes *empty_default_kw* (the fit's empty-house median), an occupied one without
    occupied history the median of every known slot."""
    k = min(p_hist.size, GAIN_FORECAST_DAYS * 96)
    p, occ, hour = p_hist[-k:], occ_hist[-k:], np.asarray(hour_hist[-k:], np.int64)
    known = np.isfinite(p)
    out = np.empty(np.asarray(occ_horizon).size)
    overall = float(np.median(p[known])) if known.any() else float(empty_default_kw)
    for i, (o, h) in enumerate(zip(occ_horizon, np.asarray(hour_horizon, np.int64), strict=True)):
        same = known & (occ == o)
        if same.sum() < 96:
            out[i] = empty_default_kw if o < 0.5 else overall
            continue
        at = same & (hour == h)
        out[i] = float(np.median(p[at])) if at.sum() >= 2 else float(np.median(p[same]))
    return out


def internal_gain_kw(
    gross_kw: np.ndarray, heat_pump_branch_kw: np.ndarray, floor_kw: float = 0.0
) -> np.ndarray:
    """Internal electricity per slot: whole-house gross load minus the heat-pump branch meter
    (the outdoor unit's electricity is not an internal gain), floored at *floor_kw*."""
    g = np.asarray(gross_kw, float) - np.asarray(heat_pump_branch_kw, float)
    return np.maximum(g, floor_kw)


# ---------------------------------------------------------------------------
# Prior
# ---------------------------------------------------------------------------


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


@dataclass(frozen=True)
class WallsPrior:
    """The fitted three-node model (``hack/vacation_thermal_fit.py``), a versioned file."""

    params: dict[str, float]
    n_diurnal: int
    law: DatasheetHeatLaw
    #: process noise per state (K^2 per slot) and the air measurement variance (K^2)
    process_var: tuple[float, float, float]
    meas_var: float
    #: the internal-gain forecast: median by local hour of the trailing days (kW)
    gain_default_kw: float
    lineage: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": PRIOR_VERSION,
            "model": MODEL_NAME,
            "params": {k: float(v) for k, v in sorted(self.params.items())},
            "n_diurnal": int(self.n_diurnal),
            "heat_law": self.law.to_dict(),
            "capacity_table": CAPACITY_TABLE,
            "process_var_k2": [float(v) for v in self.process_var],
            "meas_var_k2": float(self.meas_var),
            "gain_default_kw": float(self.gain_default_kw),
            "lineage": self.lineage,
        }

    @property
    def prior_id(self) -> str:
        return hashlib.sha256(_canonical(self.to_dict())).hexdigest()[:12]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> WallsPrior:
        if raw.get("version") != PRIOR_VERSION or raw.get("model") != MODEL_NAME:
            raise ValueError(f"unsupported walls prior {raw.get('model')!r} v{raw.get('version')}")
        law = raw["heat_law"]
        pv = tuple(float(v) for v in raw["process_var_k2"])
        if len(pv) != 3:
            raise ValueError("process_var_k2 must have three entries")
        return cls(
            params={k: float(v) for k, v in raw["params"].items()},
            n_diurnal=int(raw["n_diurnal"]),
            law=DatasheetHeatLaw(float(law["h_e"]), float(law["scale"])),
            process_var=(pv[0], pv[1], pv[2]),
            meas_var=float(raw["meas_var_k2"]),
            gain_default_kw=float(raw["gain_default_kw"]),
            lineage=dict(raw.get("lineage") or {}),
        )

    def matrices(self) -> tuple[np.ndarray, np.ndarray]:
        return matrices(self.params, self.n_diurnal)

    def model(self, cap: plant.ValveCap, rooms: Sequence[str]) -> WallsComfortModel:
        """The MPC model (valve cap and rooms of the live prior; the observer is separate)."""
        ad, bd = self.matrices()
        p = self.params
        return WallsComfortModel(
            name=MODEL_NAME,
            ad=ad,
            bd=bd,
            heat_capacities=np.array([p["c_a"], p["c_s"], p["c_e"]], float),
            law=self.law,  # type: ignore[arg-type]  # duck-typed heat law
            cap=cap,
            rooms=tuple(rooms),
            gain=np.zeros(3),
            params=tuple(sorted((k, float(v)) for k, v in p.items())),
        )

    def observer(self) -> WallsObserver:
        ad, bd = self.matrices()
        return WallsObserver(ad, bd, np.diag(self.process_var), self.meas_var, self.params)


PRIORS_DIR = Path("analysis") / "v1" / "climate-walls" / "priors"
PRIOR_FILE = "prior.json"


def find_walls_prior(root: Path, prior_id: str) -> WallsPrior:
    """The prior under ``<root>/analysis/v1/climate-walls/priors/`` whose id starts with
    *prior_id* (exactly one); its content must hash to its directory name."""
    base = Path(root) / PRIORS_DIR
    matches = sorted(p for p in base.glob(f"{prior_id}*") if (p / PRIOR_FILE).is_file())
    if len(matches) != 1:
        raise ValueError(f"walls prior {prior_id!r} matches {len(matches)} under {base}")
    prior = load_walls_prior(matches[0] / PRIOR_FILE)
    if prior.prior_id != matches[0].name:
        raise ValueError(f"{matches[0]}: the content hashes to {prior.prior_id}, not its name")
    return prior


@dataclass(frozen=True)
class WallsComfortModel(RcComfortModel):
    """:class:`RcComfortModel` with the three-node matrices and a heat table for a fast slab.

    The fitted slab answers within about an hour (``c_s / (k + h_e)``), so along a reference
    without heat (the MILP's first) its temperature says little about the heat of a sustained run,
    and the re-linearisation needs many solves to learn it.  The table therefore takes the
    smaller of the law at the reference slab and the law at the slab's quasi-steady temperature
    while heating, ``(h_e T_water + k T_air) / (h_e + k)``: the heat a run delivers once its first
    hour is past.  It errs low (a planned run gets more heat in simulation, which is what the plan
    is scored on), never high.  :meth:`simulate` is unchanged."""

    def heat_table(self, x_ref: np.ndarray, ex, water: np.ndarray) -> np.ndarray:
        x_ref = np.asarray(x_ref, float)
        h_e, k = float(self.law.h_e), float(dict(self.params)["k"])
        slab_qs = (h_e * np.asarray(water, float) + k * x_ref[:, 0][:, None]) / (h_e + k)
        # the law falls with the slab temperature: the warmer slab gives the smaller heat
        slab = np.maximum(x_ref[:, 1][:, None], slab_qs)
        base = self.law.power(ex.t_out[:, None], water, slab)
        return base * self._valve(x_ref[:, 0], ex)[:, None]


def load_walls_prior(path: Path) -> WallsPrior:
    """The prior file; when its directory is named like a prior id, the content must hash to it."""
    prior = WallsPrior.from_dict(json.loads(Path(path).read_text()))
    name = Path(path).parent.name
    if len(name) == 12 and all(c in "0123456789abcdef" for c in name) and name != prior.prior_id:
        raise ValueError(f"{path}: the content hashes to {prior.prior_id}, not {name}")
    return prior


# ---------------------------------------------------------------------------
# Observer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ObserverState:
    """The filter's state at the **start** of the slot ``t_us`` (UTC microseconds)."""

    x: np.ndarray
    p: np.ndarray
    t_us: int
    #: slots since the filter (re)started from a measured air temperature
    age_slots: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "x": [float(v) for v in self.x],
            "p": [[float(v) for v in row] for row in self.p],
            "t_us": int(self.t_us),
            "age_slots": int(self.age_slots),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ObserverState:
        x = np.array(raw["x"], float)
        p = np.array(raw["p"], float)
        if (
            x.shape != (3,)
            or p.shape != (3, 3)
            or not (np.isfinite(x).all() and np.isfinite(p).all())
        ):
            raise ValueError("observer state must hold a finite 3-vector and 3x3 covariance")
        return cls(x, p, int(raw["t_us"]), int(raw.get("age_slots", 0)))


#: Initial standard deviation (K) of a restart from a measured air temperature: air, slab, walls.
RESTART_SIGMA_K = (0.1, 0.5, 2.0)
#: A slot without a heat reading propagates with no heat and this much more slab process noise.
UNKNOWN_HEAT_INFLATION = 25.0


class WallsObserver:
    """Kalman filter of the three-node model on the 15-minute grid (air measured only)."""

    def __init__(
        self,
        ad: np.ndarray,
        bd: np.ndarray,
        process: np.ndarray,
        meas_var: float,
        params: Mapping[str, float],
    ):
        self.ad, self.bd = np.asarray(ad, float), np.asarray(bd, float)
        self.q = np.asarray(process, float)
        self.r = float(meas_var)
        self.params = dict(params)

    def restart(self, y: float, t_us: int, t_out: float | None = None) -> ObserverState:
        """From a measured air temperature: the slab at the air (after hours without heat it is,
        ADR-0010 amendment), the walls at the empty-house balance between air and outdoor."""
        te = y
        if t_out is not None and math.isfinite(t_out):
            p = self.params
            uae, kae = p["ua_e"], p["k_ae"]
            te = (kae * y + uae * t_out) / (kae + uae)
        x = np.array([y, y, te], float)
        return ObserverState(x, np.diag(np.square(RESTART_SIGMA_K)), int(t_us), 0)

    def run(
        self,
        state: ObserverState | None,
        starts_us: np.ndarray,
        w: np.ndarray,
        y: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray, ObserverState | None]:
        """Filter over the slots *starts_us* (``w`` ``(n, m)``, ``y`` the measured air of each slot,
        compared with the state at its end).  Returns the states at every slot start ``(n, 3)``,
        their ages and the state at the end of the last slot.

        A *state* before the first slot is propagated open loop to it with the first slot's
        inputs (heat 0); a state after it starts the filter at its slot.  Unknown heat: no heat
        and more slab noise; unknown outdoor: the last known value held; no measurement: no
        update.  Without any state the filter starts at the first measured air temperature."""
        starts_us = np.asarray(starts_us, np.int64)
        n = starts_us.size
        xs = np.full((n, 3), np.nan)
        ages = np.full(n, -1, dtype=np.int64)
        step = 900_000_000
        x = p = None
        age = 0
        first = 0
        if state is not None and n and state.t_us == int(starts_us[-1]) + step:
            return xs, ages, state  # already at the end (a re-decision of the same boundary)
        if state is not None and n and state.t_us > int(starts_us[-1]) + step:
            state = None  # a state from the future (a clock change): start again
        if state is not None:
            gap = (int(starts_us[0]) - state.t_us) // step if n else 0
            if gap >= 0:
                x, p, age = state.x.copy(), state.p.copy(), state.age_slots
                if gap > 0 and n:
                    w0 = self._fill(w[0], None)
                    w0[0] = 0.0
                    x, p = self.propagate(x, p, w0, gap)
                    age += gap
            else:
                first = int(np.searchsorted(starts_us, state.t_us))
                if first < n and int(starts_us[first]) == state.t_us:
                    x, p, age = state.x.copy(), state.p.copy(), state.age_slots
        last_w: np.ndarray | None = None
        h = np.array([1.0, 0.0, 0.0])
        for t in range(first, n):
            if x is None:
                if t > 0 and np.isfinite(y[t - 1]):
                    to = w[t, 1] if np.isfinite(w[t, 1]) else None
                    s = self.restart(float(y[t - 1]), int(starts_us[t]), to)
                    x, p, age = s.x, s.p, 0
                else:
                    continue
            xs[t], ages[t] = x, age
            wt = self._fill(w[t], last_w)
            q = self.q
            if not np.isfinite(w[t, 0]):
                wt[0] = 0.0
                q = q.copy()
                q[1, 1] *= UNKNOWN_HEAT_INFLATION
            if np.isfinite(wt).all():
                last_w = wt
                x = self.ad @ x + self.bd @ wt
                p = self.ad @ p @ self.ad.T + q
                if np.isfinite(y[t]):
                    s_ = float(h @ p @ h) + self.r
                    gain = p @ h / s_
                    x = x + gain * (float(y[t]) - x[0])
                    p = p - np.outer(gain, h @ p)
                    p = 0.5 * (p + p.T)
                age += 1
            else:  # no input to propagate with at all (before any outdoor reading)
                x = None
                continue
        end = None
        if x is not None and n:
            end = ObserverState(x, p, int(starts_us[-1]) + step, age)
        return xs, ages, end

    def propagate(self, x, p, w, slots: int):
        """Open loop for *slots* with the constant input *w*."""
        drive = self.bd @ w
        for _ in range(int(slots)):
            x = self.ad @ x + drive
            p = self.ad @ p @ self.ad.T + self.q
        return x, p

    @staticmethod
    def _fill(w: np.ndarray, last: np.ndarray | None) -> np.ndarray:
        out = np.array(w, float, copy=True)
        if last is not None:
            miss = ~np.isfinite(out)
            miss[0] = False  # heat is handled by the caller
            out[miss] = last[miss]
        return out


def save_state(path: Path, state: ObserverState, prior_id: str) -> None:
    """Overwrite the observer's state file atomically (``{"prior_id", "state"}``)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"prior_id": prior_id, "state": state.to_dict()}, sort_keys=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(payload + "\n")
    os.replace(tmp, path)


def load_state(path: Path, prior_id: str) -> ObserverState | None:
    """The persisted state of the prior *prior_id*; ``None`` when absent, of another prior or
    unreadable."""
    try:
        raw = json.loads(Path(path).read_text())
        if raw.get("prior_id") != prior_id:
            return None
        return ObserverState.from_dict(raw["state"])
    except OSError, ValueError, KeyError, TypeError:
        return None
