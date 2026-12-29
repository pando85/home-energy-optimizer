"""Live shadow of B0's thermal model and the price-blind comfort MPC (track B, step B2). Read-only.

The resident service runs this every ``replan_every_minutes`` of ``config/climate-mpc.yaml``
(hourly).  It reads, never writes: Prometheus history, a few Home Assistant states the service
already holds and the service's own weather-forecast archive.  **The MPC never acts**: every plan
is a model prediction of a plan that is not executed.

Data path (the same definitions as the B1 replay, :mod:`.mpc_replay`):

* raw Prometheus samples of :data:`LIVE_SIGNALS` go through the feature builder's own slot rules
  (:func:`battery_optimizer.features.assemble_table`) and :func:`.data.build_climate_data`, so a
  live slot is computed exactly as an offline feature-set slot: debiased outdoor sensor, DHW and
  cooling masks, the comfort-room mean ``t_air`` and the replayed legacy permission ``u`` (from the
  PVPC price history);
* the model is :class:`ShadowPrior` (B0's ``b2d`` prior fitted offline on the last complete season,
  with its heat law, valve cap, observer gain and COP model) with ``ua`` and ``q0`` re-estimated
  every ``model.reestimate.every_days`` on the trailing ``window_days`` (:func:`refit`);
* one outdoor series everywhere (:func:`outdoor_series`): B0's ``t_out_model`` (the debiased unit
  sensor), with the last valid reading held where it is unknown.  The prior fit, the weekly refit,
  the observer (two warm-up days before the decision) and the gate scoring all read it; live, the
  data end at the decision, so it is causal;
* over the horizon the outdoor temperature is the **issued forecast** of the archive (B1's
  ``perfect`` series replaced by a real forecast), else the last reading held; the DHW mask of
  today's slots is the comfort controller's plan (``input_text.comfort_dhw_plan``, see
  :func:`parse_dhw_plan`) and every other slot, or every slot without a plan for today, repeats
  yesterday's measured DHW slots; setpoints follow the design schedule with optimum start; the
  run in progress comes from the measured slots before the decision.

Scoring (:func:`score`), once the local day holding the last horizon slot is complete.  The
**gate prediction** (preregistration amendment of 2026-10-31) is the model's comfort-room mean
``t_air`` (B0's three ``comfort.rooms``, zero offset) from the persisted origin state, driven by the
**measured heat and the measured outdoor temperature**: B0's 7.3 basis and B1's ``air_q``.  It tests
the thermal model, not the operational forecast.  Diagnostics only: the same with the outdoor series
the plan used (``heat_plan_weather``), the four thermostat rooms of design section 3 with their
prior-season offsets (``design_rooms``), and B1's action-driven block (the replayed permission in
the legacy regime; the **measured space-heating run** in the comfort regime, a weaker test of the
heat law).  Midnight origins add the day's heat delivery (``day``), and every complete local day
gets its validity (:func:`day_record`).

Nothing here does I/O except :func:`load_prior` / :func:`save_prior`.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from battery_optimizer.climate import (
    b2d,
    cop,
    fit,
    hp_telemetry,
    mpc_replay,
    plant,
    recovery,
    vacation,
    walls,
)
from battery_optimizer.climate.config import ClimateConfig
from battery_optimizer.climate.cop import CopModel
from battery_optimizer.climate.data import ClimateData, Site, build_climate_data, room_offsets
from battery_optimizer.climate.dhw import plan_dhw
from battery_optimizer.climate.mpc import PlanSettings
from battery_optimizer.climate.mpc_config import MpcConfig, override
from battery_optimizer.climate.mpc_model import Exogenous, HeatLaw
from battery_optimizer.climate.shadow_gates import GATE_ROOMS
from battery_optimizer.extract_prom import CLIMATE_ROOMS, ENTITY_SPECS
from battery_optimizer.features import (
    CLIMATE_SIGNALS,
    DEFAULT_MAX_GAP_SECONDS,
    DEFAULT_MIN_COVERAGE,
    KIND_GAUGE,
    RawSeries,
    Signal,
    assemble_table,
    signal_columns,
    slot_edges_us,
)

__all__ = [
    "DESIGN_ROOMS",
    "LIVE_SIGNALS",
    "PRICE_KEY",
    "PRIORS_DIR",
    "REGIMES",
    "ROOM_SOURCES",
    "LiveInputs",
    "ShadowPrior",
    "VacationModel",
    "bridge_outages",
    "build_live_data",
    "comfort_helper_levels",
    "day_record",
    "decide",
    "decision_hours",
    "detect_optimizer_regime",
    "detect_regime",
    "fill_outdoor",
    "fit_shadow_prior",
    "forecast_series",
    "live_config",
    "live_sources",
    "load_prior",
    "model_hash",
    "nowcast_outdoor",
    "observer_inputs",
    "outdoor_series",
    "parse_dhw_plan",
    "planning_model",
    "refit",
    "refit_window",
    "save_prior",
    "scorable",
    "score",
    "scoring_due",
    "walls_observer_inputs",
]

SCHEMA_VERSION = 1
PRIOR_VERSION = 1
PRIORS_DIR = Path("analysis") / "v1" / "climate-shadow" / "priors"
PRIOR_FILE = "prior.json"
STEP_US = 900 * 1_000_000
WARMUP_SLOTS = mpc_replay.WARMUP_SLOTS
#: Longest run of slots without a heat reading (a Prometheus or Home Assistant outage) the live
#: observer bridges; a longer one restarts it, and the live decision plans again once the observer
#: is ``live_min_observer_slots`` old (a **warm start**, never scored; the replay, the gates and the
#: scoring keep ``WARMUP_SLOTS``).
MAX_BRIDGE_SLOTS = 4

#: The thermostat rooms of design section 3: the preregistered room-mean.
DESIGN_ROOMS = tuple(CLIMATE_ROOMS)

#: Regime of a record: ``legacy`` (the legacy controller writes space heating: no comfort-control
#: helper in HA, or the legacy toggle is on), ``comfort`` (the new controller is in charge: the
#: helper is on, or the optimizer's live actuator is allowed to write, see
#: :func:`detect_optimizer_regime`), ``comfort_off`` (present but off, or the owner's select is not
#: ``live``) and ``unknown`` (HA not synced or the state unavailable).
REGIMES = ("legacy", "comfort", "comfort_off", "unknown")

#: The climate signals the live job reads; the others of the climate feature set stay unknown.
_LIVE_ALIASES = frozenset(
    {
        *(f"room_{r}_{k}" for r in DESIGN_ROOMS for k in ("temp", "setpoint")),
        "outdoor_temp",
        "flow_temp",
        "flow_target_temp",
        "compressor_freq",
        "compressor_starts",
        "hp_heat",
        "hp_heat_out",
        "hp_dhw",
        "hp_dhw_out",
        "hp_cool",
        "hp_cool_out",
        "dhw_force",
        "climate_enable",
        "climate_min_hours",
    }
)
LIVE_SIGNALS: tuple[Signal, ...] = tuple(s for s in CLIMATE_SIGNALS if s.alias in _LIVE_ALIASES)
#: Thermostat room -> key of its current-temperature series in the raw samples (spike guard).
ROOM_SOURCES: dict[str, str] = {
    room: sig.source
    for room in DESIGN_ROOMS
    for sig in LIVE_SIGNALS
    if sig.alias == f"room_{room}_temp"
}
PRICE_KEY = "price"
PRICE_METRIC = "hass_sensor_unit_u0x20ac_per_kwh"

#: The comfort controller's per-room helpers (``input_number``), read from Prometheus like every
#: other input: ``floor`` is the always-minimum, ``day_min`` the minimum in the shared day window.
#: ``(helper kind, entity prefix, accepted range in degC, both ends inclusive)``; a value outside
#: its range is ignored (the controller's own ranges).
COMFORT_HELPERS = {
    "floor": ("input_number.comfort_floor_", (18.0, 23.0)),
    "day_min": ("input_number.comfort_day_minimum_", (18.0, 26.0)),
}
#: HA's exporter appends the unit to an ``input_number`` metric (``hass_input_number_state_celsius``
#: for degC, ``..._h`` for hours, bare when the helper has no unit), so the read is a name pattern.
COMFORT_METRIC = "hass_input_number_state(_[a-zA-Z0-9_]+)?"
#: The house-wide day-window helpers, ``input_number`` hours (HA's Prometheus exporter publishes no
#: state for an ``input_datetime``, only its last-update time: a time-only helper cannot be read).
#: ``field -> entity``; accepted range 0 to 24 h, rounded to the 15-minute slot and checked as a
#: window by :func:`mpc_replay.comfort_window`.
WINDOW_HELPERS = {
    "start_weekday": "input_number.comfort_day_start_weekday_hour",
    "start_weekend": "input_number.comfort_day_start_weekend_hour",
    "end": "input_number.comfort_day_end_hour",
}
WINDOW_RANGE_H = (0.0, 24.0)
#: A helper sample older than this at the decision is not trusted (the exporter emits one every
#: scrape, so an older last sample means an outage or a removed helper).
COMFORT_MAX_AGE_S = 2 * 3600


def live_sources(
    price_entity: str | None,
    telemetry: hp_telemetry.TelemetryRule | None = None,
    *,
    gain: bool = False,
) -> dict[str, tuple[str, str]]:
    """``source key -> (entity id, Prometheus metric)`` of every series the job fetches (with
    *telemetry*, the ``last_updated`` series of its entities, :mod:`.hp_telemetry`; with *gain*,
    the internal-gain series of the vacation model, :data:`.walls.GAIN_SOURCES`)."""
    out = {s.source: (s.entity, ENTITY_SPECS[s.extract_key].metric) for s in LIVE_SIGNALS}
    if price_entity:
        out[PRICE_KEY] = (price_entity, PRICE_METRIC)
    for kind, (prefix, _range) in COMFORT_HELPERS.items():
        for room in DESIGN_ROOMS:
            out[f"comfort_{kind}_{room}"] = (f"{prefix}{room}", COMFORT_METRIC)
    for field, entity in WINDOW_HELPERS.items():
        out[f"comfort_window_{field}"] = (entity, COMFORT_METRIC)
    if telemetry is not None:
        out.update(hp_telemetry.sources(telemetry))
    if gain:
        out.update(walls.GAIN_SOURCES)
    return out


def _helper_value(raw: RawSeries | None, at_us: int, lo: float, hi: float) -> float | None:
    """The sample of *raw* in effect at *at_us* when fresh, finite and within ``[lo, hi]``."""
    if raw is None or raw.t_us.size == 0:
        return None
    i = int(np.searchsorted(raw.t_us, at_us, side="right")) - 1
    if i < 0 or at_us - int(raw.t_us[i]) > COMFORT_MAX_AGE_S * 1_000_000:
        return None
    value = float(raw.values[i])
    return value if math.isfinite(value) and lo <= value <= hi else None


def comfort_helper_levels(
    series: Mapping[str, RawSeries], at: datetime
) -> dict[str, dict[str, float]]:
    """``{"floor": {room: degC}, "day_min": {room: degC}, "window": {field: hour}}`` in effect at
    *at*: the last helper sample at or before it, when it is at most :data:`COMFORT_MAX_AGE_S` old
    and inside the controller's range (``window``: the house-wide day-window hours of
    :data:`WINDOW_HELPERS`, 0 to 24 h).  A missing, stale, non-finite or out-of-range value is
    simply absent, so the config's value stands for that room and helper.  The window's cross
    checks (start before end) are :func:`mpc_replay.comfort_window`'s."""
    at_us = int(at.timestamp() * 1e6)
    out: dict[str, dict[str, float]] = {kind: {} for kind in COMFORT_HELPERS}
    for kind, (_prefix, (lo, hi)) in COMFORT_HELPERS.items():
        for room in DESIGN_ROOMS:
            value = _helper_value(series.get(f"comfort_{kind}_{room}"), at_us, lo, hi)
            if value is not None:
                out[kind][room] = value
    out["window"] = {}
    for field in WINDOW_HELPERS:
        value = _helper_value(series.get(f"comfort_window_{field}"), at_us, *WINDOW_RANGE_H)
        if value is not None:
            out["window"][field] = value
    return out


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


def build_live_data(
    series: Mapping[str, RawSeries],
    *,
    start: datetime,
    end: datetime,
    config: ClimateConfig,
    site: Site,
    stale: np.ndarray | None = None,
) -> ClimateData:
    """The climate signals on ``[start, end)`` from raw samples (slots without samples unknown).

    The price series, when present, is the slot's time-weighted mean of the PVPC sensor, which
    the legacy rule replay reads for ``u``.  *stale* (one flag per slot) makes every heat-pump
    signal unknown in the flagged slots (:func:`.hp_telemetry.mask_table`)."""
    edges = slot_edges_us(start, end)
    table = assemble_table(dict(series), edges, signals=CLIMATE_SIGNALS)
    if stale is not None:
        table = hp_telemetry.mask_table(table, stale, CLIMATE_SIGNALS)
    prices = None
    raw = series.get(PRICE_KEY)
    if raw is not None:
        sig = Signal(raw.entity, PRICE_KEY, KIND_GAUGE)
        prices = signal_columns(
            sig,
            raw.t_us,
            raw.values,
            edges,
            max_gap_seconds=DEFAULT_MAX_GAP_SECONDS,
            min_coverage=DEFAULT_MIN_COVERAGE,
        )[f"{PRICE_KEY}_mean"]
    return build_climate_data(table, config=config, site=site, prices=prices, feature_set_id="live")


def outdoor_series(d: ClimateData) -> np.ndarray:
    """B0's ``t_out_model``, with the last valid reading held where it is unknown (a compressor
    run longer than the debiasing cap, or the slots after the last valid reading)."""
    return np.where(np.isfinite(d.t_out_model), d.t_out_model, mpc_replay.causal_outdoor(d))


def nowcast_outdoor(
    records: Sequence[Mapping[str, Any]], starts_us: np.ndarray, *, max_age_hours: float
) -> np.ndarray:
    """Per slot, the outdoor temperature of the newest archived ``weather.get_forecasts`` record
    requested at or before the slot's start and at most *max_age_hours* before it
    (:func:`forecast_series` at the slot midpoint); ``NaN`` where there is none."""
    starts = np.asarray(starts_us, dtype=np.int64)
    out = np.full(starts.size, np.nan)
    issued: list[tuple[int, Mapping[str, Any]]] = []
    for rec in records:
        try:
            at = datetime.fromisoformat(str(rec["requested_at"]))
        except KeyError, TypeError, ValueError:
            continue
        if at.tzinfo is not None:
            issued.append((int(at.timestamp() * 1e6), rec))
    if not issued:
        return out
    issued.sort(key=lambda x: x[0])
    times = np.array([t for t, _ in issued], dtype=np.int64)
    k = np.searchsorted(times, starts, side="right") - 1
    fresh = (k >= 0) & (starts - times[np.maximum(k, 0)] <= int(max_age_hours * 3600e6))
    for j in np.unique(k[fresh]):
        sel = fresh & (k == j)
        out[sel] = forecast_series(issued[j][1], starts[sel])
    return out


def fill_outdoor(
    d: ClimateData,
    nowcast: np.ndarray,
    *,
    upto: int,
    offset_days: float,
    min_offset_slots: int = 24,
) -> tuple[ClimateData, dict[str, Any]]:
    """*d* with the unknown ``t_out_model`` slots before *upto* read from the archived forecast
    (*nowcast*, :func:`nowcast_outdoor`) plus the sensor's offset to it, instead of the last valid
    reading held (:func:`outdoor_series`).

    The Aquarea sensor is valid only after the compressor has been off a while, so in cold weather
    the compressor runs for hours and nearly half the slots are unknown; holding the last reading
    over a night kept the series 5 K above the AEMET station (2026-12).  The offset is the median
    of ``t_out_model - nowcast`` on the valid, not interpolated slots of the *offset_days* before
    *upto* (the series keeps the sensor's basis, which the model was fitted on); with fewer than
    *min_offset_slots* such slots nothing is filled.  The second value says what was done."""
    t_out = d.t_out_model
    nowcast = np.asarray(nowcast, dtype=float)
    before = np.arange(d.n) < upto
    lo = upto - int(offset_days * 96)
    valid = d.t_out_valid & ~d.t_out_interpolated & np.isfinite(t_out) & np.isfinite(nowcast)
    ref = valid & before & (np.arange(d.n) >= lo)
    info: dict[str, Any] = {"offset_slots": int(ref.sum()), "slots": 0}
    if info["offset_slots"] < min_offset_slots:
        return d, info
    offset = float(np.median(t_out[ref] - nowcast[ref]))
    fill = before & ~np.isfinite(t_out) & np.isfinite(nowcast)
    info |= {"offset_k": round(offset, 3), "slots": int(fill.sum())}
    if not fill.any():
        return d, info
    filled = np.where(fill, nowcast + offset, t_out)
    return replace(d, t_out_debiased=filled, t_out_filled=None, t_out_source="debiased"), info


def observer_inputs(d: ClimateData, diurnal: np.ndarray) -> np.ndarray:
    """``w`` of the history on :func:`outdoor_series` (cooling slots unknown)."""
    w = b2d.full_inputs(d, diurnal)
    w[:, 1] = np.where(d.cooling, np.nan, outdoor_series(d))
    return w


def walls_observer_inputs(
    d: ClimateData, diurnal: np.ndarray, p_el: np.ndarray, occupied: np.ndarray
) -> np.ndarray:
    """``w`` of the vacation model (:mod:`.walls`): :func:`observer_inputs`' heat, outdoor, sun
    and constant, then ``[P_el, occ, occ D]``."""
    base = observer_inputs(d, diurnal)[:, :4]
    return np.column_stack([base, walls.extra_columns(p_el, occupied, diurnal)])


def bridge_outages(
    w: np.ndarray, cooling: np.ndarray, upto: int, max_slots: int = MAX_BRIDGE_SLOTS
) -> np.ndarray:
    """*w* with the heat input ``Q`` held over the short runs of slots before *upto* that have no
    reading.

    The observer restarts on any unknown input, and a plan needs ``WARMUP_SLOTS`` of unbroken
    state, so one 8-minute scrape outage (a Home Assistant restart) would stop the shadow for a
    day.  Only a run of at most *max_slots* with a known ``Q`` before it is bridged, with that
    last ``Q`` (causal); cooling slots are unknown by design and never bridged."""
    out = w.copy()
    q = out[:, 0]
    n = min(upto, q.size)
    i = 1
    while i < n:
        if np.isfinite(q[i]) or cooling[i] or not np.isfinite(q[i - 1]):
            i += 1
            continue
        j = i
        while j < n and not np.isfinite(q[j]) and not cooling[j]:
            j += 1
        if j - i <= max_slots and np.isfinite(out[i:j, 1:]).all():
            q[i:j] = q[i - 1]
        i = j
    return out


def live_config(cfg: MpcConfig) -> MpcConfig:
    """The MPC config the live decision reads: the horizon series of the data are the declared
    inputs (forecast, planned DHW), which is what B1 calls ``perfect``."""
    return override(cfg, ("replay", "weather"), "perfect")


# ---------------------------------------------------------------------------
# Prior
# ---------------------------------------------------------------------------


def _nan_none(a: Any) -> Any:
    if isinstance(a, np.ndarray):
        a = a.tolist()
    if isinstance(a, list):
        return [_nan_none(x) for x in a]
    if isinstance(a, dict):
        return {k: _nan_none(v) for k, v in a.items()}
    if isinstance(a, float) and not math.isfinite(a):
        return None
    if isinstance(a, np.floating | np.integer):
        return _nan_none(a.item())
    return a


def _canonical(obj: Any) -> bytes:
    return json.dumps(
        _nan_none(obj), sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


@dataclass(frozen=True)
class ShadowPrior:
    """The offline part of the live model, written by ``hack/climate_shadow_prior.py``."""

    prior: mpc_replay.Prior
    cop_model: CopModel
    #: Median offset of every thermostat room from ``t_air`` by local hour (prior season).
    room_offsets: dict[str, list[float | None]]
    lineage: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        p = self.prior
        return _nan_none(
            {
                "version": PRIOR_VERSION,
                "season": p.season,
                "rooms": list(p.rooms),
                "params": p.params,
                "n_diurnal": p.n_diurnal,
                "fit_info": p.fit_info,
                "heat_law": p.law.to_dict(),
                "heat_law_fit": p.law_stats,
                "valve": {
                    "phi": p.cap.phi,
                    "margin_k": p.cap.margin_k,
                    "offsets": p.cap.offsets,
                },
                "process_var_k2": p.process_var,
                "gain": p.gain,
                "cop_model": self.cop_model.to_dict(),
                "room_offsets": self.room_offsets,
                "lineage": self.lineage,
            }
        )

    @property
    def prior_id(self) -> str:
        return hashlib.sha256(_canonical(self.to_dict())).hexdigest()[:12]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ShadowPrior:
        if raw.get("version") != PRIOR_VERSION:
            raise ValueError(f"unsupported shadow prior version {raw.get('version')!r}")
        valve = raw["valve"]
        offsets = np.array(
            [[np.nan if v is None else float(v) for v in row] for row in valve["offsets"]], float
        )
        law = raw["heat_law"]
        prior = mpc_replay.Prior(
            season=str(raw["season"]),
            rooms=tuple(raw["rooms"]),
            params={k: float(v) for k, v in raw["params"].items()},
            n_diurnal=int(raw["n_diurnal"]),
            fit_info=dict(raw.get("fit_info") or {}),
            law=HeatLaw(*(float(law[k]) for k in ("h_e", "qm0", "qm1", "t_ref"))),
            law_stats=dict(raw.get("heat_law_fit") or {}),
            cap=plant.ValveCap(float(valve["phi"]), float(valve["margin_k"]), offsets),
            process_var=float(raw["process_var_k2"]),
            gain=np.array(raw["gain"], float),
        )
        return cls(
            prior=prior,
            cop_model=CopModel.from_dict(raw["cop_model"]),
            room_offsets={k: list(v) for k, v in raw["room_offsets"].items()},
            lineage=dict(raw.get("lineage") or {}),
        )

    def room_mean_offsets(self, rooms: Sequence[str]) -> np.ndarray:
        """``(24,)`` mean over *rooms* of their offsets from ``t_air`` (unknown hours count 0);
        for the four-room diagnostic only, the gate reads ``t_air`` itself."""
        missing = [r for r in rooms if r not in self.room_offsets]
        if missing:
            raise ValueError(f"the prior has no offsets for the room(s) {missing}")
        rows = np.array(
            [[0.0 if v is None else float(v) for v in self.room_offsets[r]] for r in rooms]
        )
        return rows.mean(axis=0)


def fit_shadow_prior(
    d: ClimateData,
    ccfg: ClimateConfig,
    cfg: MpcConfig,
    season: str,
    *,
    phi: float,
    lineage: Mapping[str, Any],
) -> ShadowPrior:
    """B1's prior (:func:`.mpc_replay.fit_prior`) on :func:`outdoor_series`, its COP model and
    every thermostat room's offset, all from the training slots of *season*."""
    hour_frac, weekend = b2d.slot_calendar(d)
    diurnal = b2d.diurnal_matrix(hour_frac, weekend, cfg.model.diurnal_harmonics)
    w = observer_inputs(d, diurnal)
    prior = mpc_replay.fit_prior(d, ccfg, season, w_hist=w, n_diurnal=diurnal.shape[1], phi=phi)
    cop_model = mpc_replay.fit_cop(d, ccfg, season)
    train = fit.train_slots(d, [season]) & d.train
    offsets = room_offsets(d.room_temp, d.rooms, d.t_air, d.local_hour, train)
    return ShadowPrior(
        prior=prior,
        cop_model=cop_model,
        room_offsets={r: _nan_none(offsets[i]) for i, r in enumerate(d.rooms)},
        lineage={
            **dict(lineage),
            "history_outdoor": "t_out_model, the last valid reading held where unknown",
            "feature_set_id": d.feature_set_id,
            "climate_config_sha256": ccfg.sha256,
            "mpc_config_sha256": cfg.sha256,
            "site_sha256": d.site_sha256,
        },
    )


def save_prior(root: Path, prior: ShadowPrior) -> Path:
    """Write ``<root>/analysis/v1/climate-shadow/priors/<prior_id>/prior.json`` (write-once)."""
    from battery_optimizer.features import json_bytes
    from battery_optimizer.paths import write_part_atomic

    path = root / PRIORS_DIR / prior.prior_id / PRIOR_FILE
    if path.exists():
        return path
    write_part_atomic(path, json_bytes(prior.to_dict()))
    return path


def load_prior(root: Path, prior_id: str) -> ShadowPrior:
    """The prior whose id starts with *prior_id*; its content must hash to its directory name."""
    base = root / PRIORS_DIR
    matches = sorted(p for p in base.glob(f"{prior_id}*") if (p / PRIOR_FILE).is_file())
    if len(matches) != 1:
        raise ValueError(f"climate shadow prior {prior_id!r} matches {len(matches)} under {base}")
    prior = ShadowPrior.from_dict(json.loads((matches[0] / PRIOR_FILE).read_text()))
    if prior.prior_id != matches[0].name:
        raise ValueError(f"{matches[0]}: the content hashes to {prior.prior_id}, not its name")
    return prior


# ---------------------------------------------------------------------------
# Weekly re-estimation
# ---------------------------------------------------------------------------


def model_hash(prior_id: str, params: Mapping[str, float]) -> str:
    """Identity of the model a decision used: the prior and the (re-estimated) parameters."""
    payload = {"prior_id": prior_id, "params": {k: float(v) for k, v in params.items()}}
    return hashlib.sha256(_canonical(payload)).hexdigest()[:16]


def free_rise_k(params: Mapping[str, float]) -> float | None:
    """``q0 / ua``: how far (K) the internal gains alone hold the house above outdoor with no
    heating and no sun, the one figure of the flat ``ua``/``q0`` valley that moves when a refit
    slides along it (``None`` without both)."""
    ua, q0 = params.get("ua"), params.get("q0")
    if ua is None or q0 is None or float(ua) <= 0:
        return None
    return round(float(q0) / float(ua), 3)


def refit_window(
    d: ClimateData, cfg: MpcConfig, today: date, skip_days: Collection[date] = ()
) -> tuple[np.ndarray, list[date]]:
    """The slot-day mask of the weekly refit at *today* and the *skip_days* it dropped.

    The mask holds the ``window_days`` complete, fit-month local days before *today* that are not
    in *skip_days*; the second value lists the days of those that were valid but skipped (so the
    caller can tell a thin window from a window thinned by the skip)."""
    day_index = {label: j for j, (label, _l, _h) in enumerate(d.days)}
    window = np.zeros(len(d.days), dtype=bool)
    skipped: list[date] = []
    skip = frozenset(skip_days)
    for back in range(cfg.model.reestimate.window_days, 0, -1):
        day = today - timedelta(days=back)
        k = day_index.get(day)
        if k is None or not (d.day_complete[k] and d.day_fit_month[k]):
            continue
        if day in skip:
            skipped.append(day)
        else:
            window[k] = True
    return window, skipped


def refit(
    sp: ShadowPrior,
    d: ClimateData,
    cfg: MpcConfig,
    today: date,
    *,
    w: np.ndarray | None = None,
    skip_days: Collection[date] = (),
) -> dict[str, Any]:
    """B1's weekly step at *today*: ``model.reestimate.params`` on the ``window_days`` complete,
    fit-month local days before *today* except *skip_days* (vacation days: no occupancy gains, a
    plant regime of its own, ADR-0010), the rest at the prior (the prior when no segment)."""
    re_cfg = cfg.model.reestimate
    if w is None:
        hour_frac, weekend = b2d.slot_calendar(d)
        w = observer_inputs(d, b2d.diurnal_matrix(hour_frac, weekend, cfg.model.diurnal_harmonics))
    window, skipped = refit_window(d, cfg, today, skip_days)
    params, ok = b2d.reestimate(
        d, w, sp.prior.params, d.day_mask(window), tuple(re_cfg.params), sp.prior.n_diurnal
    )
    labels = [d.days[j][0] for j in np.flatnonzero(window)]
    return {
        "valid_from": today.isoformat(),
        "prior_id": sp.prior_id,
        "params": params,
        "reestimated": list(re_cfg.params),
        "refitted": bool(ok),
        "window": {
            "days": len(labels),
            "first": labels[0].isoformat() if labels else None,
            "last": labels[-1].isoformat() if labels else None,
            "vacation_days_excluded": len(skipped),
        },
        "model_hash": model_hash(sp.prior_id, params),
    }


def refit_cop(
    sp: ShadowPrior,
    d: ClimateData,
    ccfg: ClimateConfig,
    cfg: MpcConfig,
    today: date,
    *,
    skip_days: Collection[date] = (),
    min_hours: int,
    min_bins: int,
    monotone: bool = True,
) -> dict[str, Any]:
    """The weekly COP step at *today*: the prior's lift table refitted on the eligible hours
    (:func:`cop.hourly_rows`) of the same window as :func:`refit` (vacation days skipped), by
    :func:`cop.refit_lift_table`.  ``refitted`` false (with a ``reason``) keeps the prior's
    table; ``model`` is the refitted :class:`CopModel` as a dict."""
    window, _skipped = refit_window(d, cfg, today, skip_days)
    out: dict[str, Any] = {"refitted": False, "window_days": int(np.count_nonzero(window))}
    try:
        rows = cop.hourly_rows(d, ccfg)
    except cop.CopError as exc:
        return {**out, "reason": f"no_hours: {exc}"}
    rows = rows.select(window[rows.day])
    model, info = cop.refit_lift_table(
        sp.cop_model, rows, min_hours=min_hours, min_bins=min_bins, monotone=monotone
    )
    out.update(info)
    if model is not None:
        out.update(
            refitted=True,
            model=model.to_dict(),
            model_id=model.model_id[:12],
            lift_table=[[lo, round(c, 3), n] for lo, c, n in model.lift_table],
        )
    return out


#: Horizons (hours) of the refit guard's held-out check: the open-loop errors of all of them are
#: pooled into one RMSE.
HOLDOUT_HORIZONS_HOURS = (6, 12, 24)


def open_loop_rmse(
    sp: ShadowPrior,
    d: ClimateData,
    params: Mapping[str, float],
    slots: np.ndarray,
    *,
    w: np.ndarray,
    diurnal: np.ndarray,
    horizons: Sequence[int] = HOLDOUT_HORIZONS_HOURS,
    step: int = 4,
) -> tuple[float, int]:
    """``(rmse, origins)``: the pooled open-loop air error of *params* at *horizons* from every
    *step*-th slot of *slots* whose observer is ``WARMUP_SLOTS`` old, driven by the measured heat
    (DHW slots 0) and :func:`outdoor_series`, like the gate; ``nan`` without an origin."""
    model = sp.prior.model(dict(params))
    xs_all, ages = model.observe(w, d.t_air)
    t_out = outdoor_series(d)
    h = 4 * max(horizons)
    sq: list[float] = []
    origins = 0
    for t0 in np.flatnonzero(slots)[::step]:
        hi = min(int(t0) + h, d.n)
        if ages[t0] < WARMUP_SLOTS or not np.isfinite(xs_all[t0]).all():
            continue
        ex = Exogenous(
            t_out=t_out[t0:hi],
            solar=d.solar[t0:hi],
            diurnal=diurnal[t0:hi],
            local_hour=d.local_hour[t0:hi].astype(np.int64),
            setpoints=np.zeros((len(model.rooms), hi - t0)),
        )
        q = np.where(d.dhw[t0:hi], 0.0, d.q_heat_kw[t0:hi])
        xs, run = mpc_replay.heat_driven(model, xs_all[t0], ex, q)
        if xs is None:
            continue
        errs = [
            float(xs[4 * hh, 0] - d.t_air[t0 + 4 * hh - 1])
            for hh in horizons
            if 4 * hh - 1 < run and np.isfinite(d.t_air[t0 + 4 * hh - 1])
        ]
        if errs:
            origins += 1
            sq.extend(e * e for e in errs)
    return (math.sqrt(sum(sq) / len(sq)) if sq else math.nan), origins


def holdout_check(
    sp: ShadowPrior,
    d: ClimateData,
    cfg: MpcConfig,
    today: date,
    kept: Mapping[str, float],
    *,
    holdout_days: int,
    skip_days: Collection[date] = (),
    hold_ua: bool = False,
) -> dict[str, Any]:
    """The refit guard's held-out check (ADR-0010 amendment 2026-12-10): the last *holdout_days*
    valid days of the refit window at *today* are left out, the window's rest is refitted, and that
    fit and the *kept* parameters are scored on the held-out days (:func:`open_loop_rmse`).  A
    candidate that only moves along the flat ``ua``/``q0`` valley predicts unseen days no better
    than *kept*; one that tracks a real change does.  ``gain`` is ``1 - rmse / kept_rmse``.

    With *hold_ua* (amendment 2026-12-14) the same days also score a fit of the other re-estimated
    parameters with ``ua`` held at *kept*'s (``held_ua``: its parameters, RMSE and gain over *kept*)
    and ``gain_over_held_ua`` is the joint fit's gain over it: a joint move along the valley is
    worth shipping only when it beats the gains refitted alone."""
    hour_frac, weekend = b2d.slot_calendar(d)
    diurnal = b2d.diurnal_matrix(hour_frac, weekend, cfg.model.diurnal_harmonics)
    w = observer_inputs(d, diurnal)
    window, _ = refit_window(d, cfg, today, skip_days)
    held = np.flatnonzero(window)[-holdout_days:]
    out: dict[str, Any] = {"days": int(held.size)}
    if held.size == 0:
        return out
    labels = [d.days[j][0] for j in held]
    out |= {"first": labels[0].isoformat(), "last": labels[-1].isoformat()}
    fitted = refit(sp, d, cfg, today, w=w, skip_days=set(skip_days) | set(labels))
    if not fitted["refitted"]:
        return out
    mask = np.zeros(len(d.days), dtype=bool)
    mask[held] = True
    slots = d.day_mask(mask)
    rmse, origins = open_loop_rmse(sp, d, fitted["params"], slots, w=w, diurnal=diurnal)
    kept_rmse, _ = open_loop_rmse(sp, d, kept, slots, w=w, diurnal=diurnal)
    out |= {
        "params": {n: fitted["params"][n] for n in fitted["reestimated"]},
        "origins": origins,
        "rmse_k": round(rmse, 4),
        "kept_rmse_k": round(kept_rmse, 4),
    }
    if math.isfinite(rmse) and math.isfinite(kept_rmse) and kept_rmse > 0:
        out["gain"] = round(1.0 - rmse / kept_rmse, 4)
    names = tuple(n for n in fitted["reestimated"] if n != "ua")
    if hold_ua and "ua" in fitted["reestimated"] and names:
        train, _ = refit_window(d, cfg, today, set(skip_days) | set(labels))
        base = {**sp.prior.params, "ua": float(kept["ua"])}
        alt, ok = b2d.reestimate(d, w, base, d.day_mask(train), names, sp.prior.n_diurnal)
        if ok:
            alt_rmse, _ = open_loop_rmse(sp, d, alt, slots, w=w, diurnal=diurnal)
            held: dict[str, Any] = {
                "params": {n: alt[n] for n in fitted["reestimated"]},
                "rmse_k": round(alt_rmse, 4),
            }
            if math.isfinite(alt_rmse) and math.isfinite(kept_rmse) and kept_rmse > 0:
                held["gain"] = round(1.0 - alt_rmse / kept_rmse, 4)
            out["held_ua"] = held
            if math.isfinite(rmse) and math.isfinite(alt_rmse) and alt_rmse > 0:
                out["gain_over_held_ua"] = round(1.0 - rmse / alt_rmse, 4)
    return out


# ---------------------------------------------------------------------------
# Inputs read from Home Assistant and the forecast archive
# ---------------------------------------------------------------------------


def detect_regime(state: str | None, *, exists: bool, synced: bool) -> str:
    """The control regime from ``input_boolean.comfort_control_enable`` (see :data:`REGIMES`)."""
    if not synced:
        return "unknown"
    if not exists:
        return "legacy"
    value = (state or "").strip().lower()
    if value == "on":
        return "comfort"
    if value == "off":
        return "comfort_off"
    return "unknown"


def detect_optimizer_regime(
    owner_state: str | None, *, synced: bool, legacy_writer_on: bool = False
) -> str:
    """The control regime while the optimizer's climate actuator is deployed live
    (``climate_actuation.mode: live``, ADR-0009).  There is no comfort-control helper then (it was
    removed at the switch of 2026-11-18); what decides is the owner's
    ``input_select.climate_optimizer_mode`` (*owner_state*, ``None`` when absent or unavailable):

    * the legacy controller's toggle on (the actuator then writes nothing): ``legacy``;
    * ``live``: ``comfort``, the optimizer is the controller of the new regime;
    * ``shadow`` or ``off``: ``comfort_off``, the optimizer writes nothing (the safe state once);
    * anything else, or no state: ``unknown``."""
    if not synced:
        return "unknown"
    if legacy_writer_on:
        return "legacy"
    value = (owner_state or "").strip().lower()
    if value == "live":
        return "comfort"
    if value in ("shadow", "off"):
        return "comfort_off"
    return "unknown"


def _instant(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return at.astimezone(UTC) if at.tzinfo is not None else None


def parse_dhw_plan(
    text: str | None, *, starts_us: np.ndarray, tz: ZoneInfo, day: date
) -> tuple[np.ndarray, np.ndarray] | None:
    """``(mask, covered)`` of the comfort controller's DHW plan on the slots *starts_us*, or
    ``None`` when it says nothing about *day* (the decision's local date).

    The homelab app (``comfort_control.py``) writes ``input_text.comfort_dhw_plan`` as JSON:
    ``{"day": "YYYY-MM-DD", "start": <ISO with offset> | null, "end": ... | null, "forced": ..,
    "target_written": .., "done": "YYYY-MM-DD" | null}``, or ``{"done": ...}`` alone.  The plan
    covers *day* only, so ``covered`` is the slots of that local date and the caller fills the
    rest of the horizon:

    * ``day`` equal to *day*: DHW where a slot starts in ``[start, end)``; ``start`` and ``end``
      both null (the window is over, or none was chosen) is no DHW for the rest of the day;
    * otherwise ``done`` equal to *day*: today's window is finished, no DHW for the rest of it;
    * anything else (a stale plan of another day, empty, ``unknown``, unparseable, one of
      ``start``/``end`` null or without an offset): ``None``."""
    if text is None or text.strip().lower() in ("", "unknown", "unavailable", "none"):
        return None
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if not isinstance(obj, Mapping):
        return None
    t = np.asarray(starts_us, dtype=np.int64)
    local = [datetime.fromtimestamp(int(u) / 1e6, tz=UTC).astimezone(tz).date() for u in t]
    covered = np.array([x == day for x in local], dtype=bool)
    if obj.get("day") == day.isoformat():
        if obj.get("start") is None and obj.get("end") is None:
            return np.zeros(t.size, dtype=bool), covered
        a, b = _instant(obj.get("start")), _instant(obj.get("end"))
        if a is None or b is None or b <= a:
            return None
        lo, hi = int(a.timestamp() * 1e6), int(b.timestamp() * 1e6)
        return covered & (t >= lo) & (t < hi), covered
    if obj.get("done") == day.isoformat():
        return np.zeros(t.size, dtype=bool), covered
    return None


def forecast_series(record: Mapping[str, Any] | None, starts_us: np.ndarray) -> np.ndarray:
    """Outdoor temperature of a ``weather.get_forecasts`` record at the slot midpoints: linear
    between the entries, the first and last entry held outside them; ``NaN`` without entries."""
    t = np.asarray(starts_us, dtype=np.int64) + STEP_US // 2
    if not record:
        return np.full(t.size, np.nan)
    points = []
    for entry in record.get("forecast") or []:
        if not isinstance(entry, Mapping):
            continue
        try:
            at = datetime.fromisoformat(str(entry["datetime"]))
            value = float(entry["temperature"])
        except KeyError, TypeError, ValueError:
            continue
        if at.tzinfo is None or not math.isfinite(value):
            continue
        points.append((int(at.timestamp() * 1e6), value))
    if not points:
        return np.full(t.size, np.nan)
    points.sort()
    xs = np.array([p[0] for p in points], dtype=float)
    ys = np.array([p[1] for p in points], dtype=float)
    return np.interp(t.astype(float), xs, ys)


@dataclass(frozen=True)
class LiveInputs:
    """What the service read from Home Assistant and its own archive for one decision."""

    regime: str
    regime_state: str | None = None
    dhw_plan: str | None = None
    forecast: Mapping[str, Any] | None = None
    #: The spike guard's audit (:func:`.room_guard.audit`), ``None`` when it is off.
    room_guard: Mapping[str, Any] | None = None
    #: The owner's vacation window at the decision (ADR-0010), ``None`` when not read.
    vacation: vacation.VacationRead | None = None
    #: The heat-pump telemetry's freshness (:func:`.hp_telemetry.summary`), ``None`` when off.
    heat_pump_telemetry: Mapping[str, Any] | None = None
    #: The sensor's offset to the forecast (:func:`fill_outdoor`), added to the plan's forecast
    #: outside an active vacation; ``None``: the plan reads the raw forecast.
    horizon_offset_k: float | None = None


@dataclass(frozen=True)
class VacationModel:
    """The three-node model of vacation planning at one decision (ADR-0011)."""

    prior: walls.WallsPrior
    #: the observer's state at the decision ``t0`` (``None``: no estimate)
    state: walls.ObserverState | None
    #: ``P_el`` (kW) on the decision's grid: measured before ``t0``, forecast from it
    p_el: np.ndarray
    #: 1 occupied, 0 inside a vacation window, on the decision's grid
    occupied: np.ndarray
    #: why the model cannot plan (an observer or input failure), ``None`` when it can
    error: str | None = None


def planning_model(
    vs: vacation.VacationSettings,
    window: vacation.VacationWindow | None,
    t0_at: datetime,
    vm: VacationModel | None,
) -> dict[str, Any]:
    """Which model plans the decision at *t0_at*: the three-node model while a vacation is
    active (``[start, end)``) and ``vacation.model`` selects it, else the current two-state
    model.  ``reason`` says why: ``no_vacation``, ``config``, ``vacation``, or what was missing
    (``no_walls_prior``, ``no_observer_state``, an input error) for a fall back."""
    active = window is not None and window.start <= t0_at < window.end
    out: dict[str, Any] = {"name": "air_slab", "reason": "no_vacation", "prior_id": None}
    if not active:
        return out
    if vs.model != walls.MODEL_NAME:
        return {**out, "reason": "config"}
    if vm is None:
        return {**out, "reason": "no_walls_prior"}
    out["prior_id"] = vm.prior.prior_id
    if vm.error:
        return {**out, "reason": vm.error}
    t0_us = int(t0_at.timestamp() * 1e6)
    if vm.state is None or vm.state.t_us != t0_us or not np.isfinite(vm.state.x).all():
        return {**out, "reason": "no_observer_state"}
    return {
        "name": walls.MODEL_NAME,
        "reason": "vacation",
        "prior_id": vm.prior.prior_id,
        "x0": [round(float(v), 3) for v in vm.state.x],
        "observer_age_slots": int(vm.state.age_slots),
    }


# ---------------------------------------------------------------------------
# Decision
# ---------------------------------------------------------------------------


def _slot_index(d: ClimateData, at: datetime) -> int | None:
    us = int(at.timestamp() * 1e6)
    i = int(np.searchsorted(d.starts_us, us))
    return i if i < d.n and int(d.starts_us[i]) == us else None


def _season_model(d: ClimateData, model, t0: int, w: np.ndarray) -> b2d.SeasonModel:
    lo = max(0, t0 - 2 * WARMUP_SLOTS)
    states = np.full((d.n, 2), np.nan)
    age = np.full(d.n, -1, dtype=np.int64)
    xs, ag = model.observe(w[lo : t0 + 1], d.t_air[lo : t0 + 1])
    states[lo : t0 + 1], age[lo : t0 + 1] = xs, ag
    return b2d.SeasonModel("live", "", [(0, model)], states, age, {})


def _context(
    sp: ShadowPrior,
    d: ClimateData,
    cfg: MpcConfig,
    model,
    t0: int,
    settings: PlanSettings,
    comfort: Mapping[str, Mapping[str, float]] | None = None,
    min_age: int = WARMUP_SLOTS,
) -> mpc_replay.Context:
    hour_frac, weekend = b2d.slot_calendar(d)
    diurnal = b2d.diurnal_matrix(hour_frac, weekend, cfg.model.diurnal_harmonics)
    if diurnal.shape[1] != sp.prior.n_diurnal:
        raise ValueError("model.diurnal_harmonics differs from the prior's")
    w = bridge_outages(observer_inputs(d, diurnal), d.cooling, t0)
    causal = mpc_replay.causal_outdoor(d)
    return mpc_replay.Context(
        d=d,
        cfg=cfg,
        settings=settings,
        season=_season_model(d, model, t0, w),
        cop_model=sp.cop_model,
        diurnal=diurnal,
        hour_frac=hour_frac,
        weekend=weekend,
        t_out_model=w[:, 1],
        t_out_causal=causal,
        space_heat=mpc_replay.space_heat_state(d),
        comfort_override=comfort,
        min_age=min_age,
    )


def _round(a: np.ndarray, nd: int) -> list[float | None]:
    return [None if not np.isfinite(v) else round(float(v), nd) for v in np.asarray(a, float)]


def decide(
    sp: ShadowPrior,
    model_rec: Mapping[str, Any],
    d: ClimateData,
    cfg: MpcConfig,
    t0_at: datetime,
    inputs: LiveInputs,
    *,
    settings: PlanSettings | None = None,
    comfort: Mapping[str, Mapping[str, float]] | None = None,
    vacation_settings: vacation.VacationSettings | None = None,
    min_observer_slots: int = WARMUP_SLOTS,
    vacation_model: VacationModel | None = None,
    cop_model: CopModel | None = None,
    dhw_control_enabled: bool = False,
    dhw_evening_window: tuple[int, int] = (18, 22),
    dhw_cop_prior: float = 2.4,
) -> dict[str, Any]:
    """The decision record at *t0_at* (a slot start of *d*; *d* extends one horizon past it).

    With a valid vacation window in *inputs* (ADR-0010, :mod:`.vacation`) the comfort minimum of the
    absence is the building guard, the return comfort applies from ``ready_at``, the horizon reaches
    the return once it is within the look-ahead (:func:`decision_hours`; *d* must hold it) and a
    horizon ending inside the absence has no terminal term.  The valve model keeps the normal
    schedule's setpoints: the thermostats are not touched.

    *comfort* is :func:`comfort_helper_levels` at *t0_at*: the per-room helper values and the
    house-wide day-window hours in effect at the decision, held over the horizon (the controller's
    schedule at the decision is the best knowledge of the schedule after it); absent values fall
    back to the config.

    ``origin`` (the observer state the predictions start from) is kept whenever the observer is
    at least *min_observer_slots* old, so the prediction is scored even if the plan fails;
    ``plan`` is the MPC's (never executed).  The live service passes ``live_min_observer_slots``
    (a few hours: the observer's error decays by a factor of about 0.8 per slot); an origin younger
    than ``WARMUP_SLOTS`` is a **warm start** (``origin.warm_start``), planned on but never scored
    (:func:`scorable`).  Without an origin the status is ``no_state``.

    While a vacation is active the plan is made with the three-node model of *vacation_model*
    when ``vacation.model`` selects it (ADR-0011, :func:`planning_model`): its own observer state
    and inputs, the same MILP, comfort, horizon and valves.  ``origin`` stays the two-state
    model's (the scoring and the gate read it); ``planning_model`` records which model planned.

    *cop_model* replaces the prior's electricity model in the plan (the weekly live refit of its
    lift table, :func:`refit_cop`); ``None`` plans with the prior's."""
    prior_id = sp.prior_id  # the lineage: the id hashes the COP model, so taken before the swap
    if cop_model is not None:
        sp = replace(sp, cop_model=cop_model)
    if not 1 <= min_observer_slots <= WARMUP_SLOTS:
        raise ValueError(f"min_observer_slots must be in 1 to {WARMUP_SLOTS}")
    base_cfg = live_config(cfg)
    vs = vacation_settings or vacation.VacationSettings()
    read = inputs.vacation or vacation.VacationRead(None, None)
    window = read.window
    t0 = _slot_index(d, t0_at)
    if t0 is None or t0 < 1:
        raise ValueError(f"the live grid does not hold the horizon of {t0_at.isoformat()}")
    model = sp.prior.model(dict(model_rec["params"]))
    planning = planning_model(vs, window, t0_at, vacation_model)
    outdoor = outdoor_series(d)
    hours = decision_hours(base_cfg, inputs, vs, t0_at)
    hz = _horizon(
        sp,
        d,
        base_cfg,
        model,
        t0,
        t0_at,
        hours,
        inputs,
        settings,
        comfort,
        outdoor,
        min_observer_slots,
    )
    levels = mpc_replay.comfort_levels(model.rooms, hz.cfg, comfort)
    return_minimum = np.zeros(len(model.rooms))
    check: recovery.RecoveryCheck | None = None
    if window is not None:
        return_minimum = _return_minimum(model.rooms, hz.cfg, levels, window, d.tz)
        if window.absent(t0_at):  # the recovery check (ADR-0010 amendment 2026-12-03)
            n = recovery.SIM_HOURS * 4
            sim_t_out = np.full(n, outdoor[t0 - 1])
            if hz.weather == "forecast":
                sim_starts = d.starts_us[t0] + np.arange(n, dtype=np.int64) * STEP_US
                sim_t_out = forecast_series(inputs.forecast, sim_starts)
            check = recovery.check(
                _planning_inputs(
                    mpc_replay.decision_inputs(hz.ctx, t0), planning, vacation_model, sp, hz.ctx, t0
                ),
                hz.ctx.settings,
                return_minimum,
                sim_t_out,
                window,
                t0_at,
                vs.recovery_factor,
            )
            if check is not None:
                check = recovery.plan_horizon(window, t0_at, hours, check, vs)
                if check.horizon_extended:
                    hours = recovery.extended_hours(window, t0_at, hours, vs)
                    hz = _horizon(
                        sp,
                        d,
                        base_cfg,
                        model,
                        t0,
                        t0_at,
                        hours,
                        inputs,
                        settings,
                        comfort,
                        outdoor,
                        min_observer_slots,
                    )
    # the window the comfort minimum reads: the return comfort from now when the warm-up is due
    plan_window = recovery.planning_window(window, t0_at, check) if window is not None else None
    cfg, ctx, hi = hz.cfg, hz.ctx, t0 + hz.h
    if vacation.terminal_off(plan_window, t0_at, hours):
        ctx.settings = replace(ctx.settings, terminal=False)
    checked = check.to_dict() if check is not None else None
    local = t0_at.astimezone(d.tz)
    rec: dict[str, Any] = {
        "kind": "climate_decision",
        "t0": t0_at.astimezone(UTC).isoformat(),
        "local_day": local.date().isoformat(),
        "local_hour": local.hour,
        "midnight": bool(t0 == d.days[int(d.day_of_slot[t0])][1]),
        "regime": inputs.regime,
        "regime_state": inputs.regime_state,
        "prior_id": prior_id,
        "model_hash": model_rec["model_hash"],
        "model_params": dict(model_rec["params"]),
        "mpc_config_sha256": cfg.sha256,
        "horizon_hours": hours,
        "terminal": bool(ctx.settings.terminal),
        "inputs": {
            "weather": hz.weather,
            "forecast_requested_at": (inputs.forecast or {}).get("requested_at"),
            "forecast_minus_observed_k": None
            if not (np.isfinite(hz.fc[0]) and np.isfinite(outdoor[t0 - 1]))
            else round(float(hz.fc[0] - outdoor[t0 - 1]), 3),
            "horizon_offset_k": hz.offset_k,
            "t_out": _round(hz.t_out, 2),
            "dhw_source": hz.dhw_source,
            "dhw_slots": [int(i) for i in np.flatnonzero(hz.dhw)],
            "room_guard": inputs.room_guard,
            "vacation": vacation.view(
                read, t0_at, guard_c=vs.guard_c, planning_model=planning["name"]
            ),
            "heat_pump_telemetry": inputs.heat_pump_telemetry,
        },
        "planning_model": planning,
    }
    if window is not None:
        rec["inputs"]["vacation"] = vacation.view(
            read,
            t0_at,
            guard_c=vs.guard_c,
            return_minimum=dict(zip(model.rooms, return_minimum.tolist(), strict=True)),
            recovery_check=checked,
            planning_model=planning["name"],
        )
    from_helpers = {k: sorted(v) for k, v in (comfort or {}).items() if v and k != "window"}
    if levels.window.from_helper:  # the window helpers that passed the window checks
        from_helpers["window"] = sorted(levels.window.from_helper)
    rec["inputs"]["comfort"] = {
        "rooms": list(model.rooms),
        "floor_c": levels.floor.tolist(),
        "day_min_c": levels.day_min.tolist(),
        "window_h": {
            "start_weekday": levels.window.start_weekday,
            "start_weekend": levels.window.start_weekend,
            "end": levels.window.end,
        },
        "from_helpers": from_helpers,
    }
    x0 = ctx.season.states[t0]
    age = int(ctx.season.age[t0])
    if np.isfinite(x0).all() and age >= min_observer_slots:
        rec["origin"] = {
            "x0": [float(v) for v in x0],
            "age_slots": age,
            "warm_start": age < WARMUP_SLOTS,
        }
    inp = mpc_replay.decision_inputs(ctx, t0)
    if inp is None:
        rec["status"] = "no_inputs" if "origin" in rec else "no_state"
        return rec
    if plan_window is not None:
        slot_ends = [
            datetime.fromtimestamp((int(u) + STEP_US) / 1e6, tz=UTC) for u in d.starts_us[t0:hi]
        ]
        inp["minimum"] = vacation.apply_minimum(
            inp["minimum"], slot_ends, plan_window, return_minimum, vs.guard_c
        )
        inp["penalty_weight"] = vacation.penalty_weights(
            slot_ends, plan_window, vs.return_penalty_factor
        )
    rec["inputs"].update(
        {
            "prev_on": bool(inp["prev_on"]),
            "prev_run_slots": int(min(inp["prev_run_slots"], 10**6)),
            "setpoints": [_round(row, 2) for row in inp["ex"].setpoints],
            "valve_setpoints": inp["valve_setpoints"],
        }
    )
    inp = _planning_inputs(inp, planning, vacation_model, sp, ctx, t0)
    plan_rec = mpc_replay.run_decision(ctx, t0, accuracy=False, per_slot=True, inp=inp)
    assert plan_rec is not None
    plan_rec.pop("t0", None)
    plan_rec.pop("local_hour", None)
    rec["plan"] = plan_rec
    ok = plan_rec["status"] in ("optimal", "gap", "time_limit")
    rec["status"] = "planned" if ok else "plan_failed"
    if ok and window is not None and "plan_on" in plan_rec:
        recovery_at = vacation.recovery_start(window, t0_at, list(plan_rec["plan_on"]))
        rec["inputs"]["vacation"] = vacation.view(
            read,
            t0_at,
            guard_c=vs.guard_c,
            recovery=recovery_at,
            return_minimum=dict(zip(model.rooms, return_minimum.tolist(), strict=True)),
            recovery_check=checked,
            planning_model=planning["name"],
        )
    # DHW plan (ADR-0012): rank cheap hours for DHW maintenance force windows.
    if dhw_control_enabled:
        step = timedelta(minutes=15)
        prices_slice = d.price[t0:hi].tolist() if t0 < hi else []
        outdoor_slice = outdoor[t0:hi].tolist() if t0 < hi else []
        # Vacation away: only one maintenance slot.
        vacation_away = window is not None and window.absent(t0_at)
        dhw_result = plan_dhw(
            prices=prices_slice,
            outdoor_temps=outdoor_slice,
            start=t0_at,
            step=step,
            evening_window=dhw_evening_window,
            cop_prior=dhw_cop_prior,
            vacation_away=vacation_away,
        )
        rec["dhw_plan"] = {
            "plan_id": dhw_result.plan.plan_id,
            "n_force_slots": dhw_result.n_force_slots,
            "cheapest_slot": dhw_result.cheapest_slot,
            "valid_until": dhw_result.plan.valid_until.isoformat(),
            "force_slots": [bool(f) for f in dhw_result.plan.force_slots],
            "elec_kwh": [float(e) if e is not None else None for e in dhw_result.plan.elec_kwh],
        }
    return rec


@dataclass
class _Horizon:
    """The horizon-dependent part of a decision (:func:`_horizon`)."""

    cfg: MpcConfig
    h: int
    fc: np.ndarray
    weather: str
    t_out: np.ndarray
    #: what ``t_out`` adds to ``fc``, ``None`` when nothing was added
    offset_k: float | None
    dhw: np.ndarray
    dhw_source: str
    ctx: mpc_replay.Context


def _horizon_offset(inputs: LiveInputs, t0_at: datetime) -> float | None:
    """What the plan at *t0_at* adds to the forecast: the sensor's offset to it.  The thermal model
    and the COP table are fitted on the sensor's basis, which runs some 3 K above the forecast in
    December; on the raw forecast the 24 h prediction was 0.8 K cold and the plan overheated.
    ``None`` while a vacation is active: its model, warm-up and recovery check keep the raw (colder,
    so earlier) forecast."""
    window = inputs.vacation.window if inputs.vacation is not None else None
    if window is not None and window.start <= t0_at < window.end:
        return None
    return inputs.horizon_offset_k


def _horizon(
    sp: ShadowPrior,
    d: ClimateData,
    base_cfg: MpcConfig,
    model,
    t0: int,
    t0_at: datetime,
    hours: int,
    inputs: LiveInputs,
    settings: PlanSettings | None,
    comfort: Mapping[str, Mapping[str, float]] | None,
    outdoor: np.ndarray,
    min_observer_slots: int,
) -> _Horizon:
    """The config, horizon outdoor and DHW series and the replay context of a decision at slot
    *t0* planning *hours* ahead (*d* must hold them)."""
    cfg = base_cfg
    if hours != int(cfg.horizon_hours):
        cfg = override(cfg, ("horizon_hours",), hours)  # the sha256 still names the file
    h = int(hours * 4)
    if t0 + h > d.n:
        raise ValueError(f"the live grid does not hold the horizon of {t0_at.isoformat()}")
    hi = t0 + h
    # horizon outdoor: the issued forecast on the sensor's basis, else the last reading held
    fc = forecast_series(inputs.forecast, d.starts_us[t0:hi])
    weather = "forecast" if np.isfinite(fc).all() else "persistence"
    offset = _horizon_offset(inputs, t0_at) if weather == "forecast" else None
    horizon_t_out = fc + (offset or 0.0) if weather == "forecast" else np.full(h, outdoor[t0 - 1])
    history_t_out = outdoor.copy()
    history_t_out[t0:hi] = horizon_t_out
    # horizon DHW: the controller's plan for today's slots, yesterday's measured slots elsewhere
    # (repeated day after day over a horizon longer than a day)
    back = t0 - mpc_replay.SLOTS_PER_DAY + (np.arange(t0, hi) - t0) % mpc_replay.SLOTS_PER_DAY
    horizon_dhw = np.where(back >= 0, d.dhw[np.maximum(back, 0)], False)
    local_day = t0_at.astimezone(d.tz).date()
    plan = parse_dhw_plan(inputs.dhw_plan, starts_us=d.starts_us[t0:hi], tz=d.tz, day=local_day)
    dhw_source = "history"
    if plan is not None:
        plan_mask, covered = plan
        horizon_dhw = np.where(covered, plan_mask, horizon_dhw)
        dhw_source = "plan_today+history" if not covered.all() else "plan"
    dhw = d.dhw.copy()
    dhw[t0:hi] = horizon_dhw
    live = replace(d, t_out_debiased=history_t_out, t_out_filled=None, dhw=dhw)
    ctx = _context(
        sp,
        live,
        cfg,
        model,
        t0,
        settings or PlanSettings.from_config(cfg),
        comfort,
        min_observer_slots,
    )
    return _Horizon(cfg, h, fc, weather, horizon_t_out, offset, horizon_dhw, dhw_source, ctx)


def _planning_inputs(
    inp: dict[str, Any] | None,
    planning: Mapping[str, Any],
    vacation_model: VacationModel | None,
    sp: ShadowPrior,
    ctx: mpc_replay.Context,
    t0: int,
) -> dict[str, Any] | None:
    """The decision inputs of the model that plans (:func:`planning_model`): *inp* for the
    two-state model; for the three-node model its own model, observer state and extra input
    columns over the horizon of *inp*, the rest (outdoor, setpoints, DHW, comfort) shared.  The
    plan and the recovery check both read this, so they always simulate the same model."""
    if inp is None or planning["name"] != walls.MODEL_NAME:
        return inp
    vm = vacation_model
    assert vm is not None and vm.state is not None
    hi = t0 + inp["ex"].length
    extra = walls.extra_columns(vm.p_el[t0:hi], vm.occupied[t0:hi], ctx.diurnal[t0:hi])
    return {
        **inp,
        "model": vm.prior.model(sp.prior.cap, sp.prior.rooms),
        "x0": np.array(vm.state.x, float),
        "ex": replace(inp["ex"], diurnal=extra),
    }


def _return_minimum(
    rooms: Sequence[str],
    cfg: MpcConfig,
    levels: mpc_replay.ComfortLevels,
    window: vacation.VacationWindow,
    tz: ZoneInfo,
) -> np.ndarray:
    """Per room, the comfort the house must have at the Return: the normal schedule's minimum
    there (:func:`.vacation.return_minimum_at`), the day minimum when the Return is in or at the
    edge of the day window, else the floor."""

    def at(end: datetime) -> np.ndarray:
        local = end.astimezone(tz)
        return mpc_replay.comfort_minimum(
            rooms,
            np.array([local.hour + local.minute / 60.0]),
            np.array([local.date().weekday() >= 5]),
            cfg,
            levels,
        )[:, 0]

    return vacation.return_minimum_at(at, window.end)


def decision_hours(
    cfg: MpcConfig,
    inputs: LiveInputs,
    vacation_settings: vacation.VacationSettings | None,
    t0_at: datetime,
) -> int:
    """The horizon of the decision at *t0_at*: the config's, or up to the return of a vacation
    whose ``ready_at`` is within the look-ahead (:func:`.vacation.horizon_hours`)."""
    vs = vacation_settings or vacation.VacationSettings()
    window = inputs.vacation.window if inputs.vacation is not None else None
    return vacation.horizon_hours(window, t0_at, int(cfg.horizon_hours), vs)


def data_hours(
    cfg: MpcConfig,
    inputs: LiveInputs,
    vacation_settings: vacation.VacationSettings | None,
    t0_at: datetime,
) -> int:
    """The hours past *t0_at* the live grid must hold for :func:`decide`: the decision's horizon,
    or inside ``[start, ready_at)`` of a vacation also the longest one the recovery check may
    extend it to (``recovery_max_horizon_hours``)."""
    vs = vacation_settings or vacation.VacationSettings()
    hours = decision_hours(cfg, inputs, vs, t0_at)
    window = inputs.vacation.window if inputs.vacation is not None else None
    if window is not None and window.absent(t0_at):
        return max(hours, min(int(vs.recovery_max_horizon_hours), vacation.MAX_HORIZON_HOURS))
    return hours


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def scorable(decision: Mapping[str, Any]) -> bool:
    """A decision whose prediction is scored: it has an origin and the origin is not a warm start
    (an observer younger than ``WARMUP_SLOTS``; the preregistered scoring keeps the full
    warm-up)."""
    origin = decision.get("origin")
    return isinstance(origin, Mapping) and not origin.get("warm_start", False)


def scoring_due(t0_at: datetime, horizon_hours: int, now: datetime, tz: ZoneInfo) -> bool:
    """An origin is scored once the local day holding its last horizon slot has ended."""
    last = t0_at + timedelta(hours=horizon_hours) - timedelta(minutes=15)
    day_end = datetime.combine(last.astimezone(tz).date() + timedelta(days=1), time(0), tzinfo=tz)
    return now >= day_end


def _room_mean(d: ClimateData, rooms: Sequence[str]) -> np.ndarray:
    return np.vstack([d.room_temp[r] for r in rooms]).mean(axis=0)  # NaN unless all known


def check_gate_rooms(d: ClimateData) -> None:
    """The gate's room-mean is ``t_air`` over the preregistered rooms; refuse any other set."""
    if tuple(d.comfort_rooms) != GATE_ROOMS:
        raise ValueError(
            f"comfort.rooms {list(d.comfort_rooms)} differ from the preregistered gate rooms "
            f"{list(GATE_ROOMS)}"
        )


def score(
    sp: ShadowPrior,
    decision: Mapping[str, Any],
    d: ClimateData,
    cfg: MpcConfig,
) -> dict[str, Any] | None:
    """The score record of one decision with an origin, from the measured *d*; ``None`` when *d*
    does not hold the origin and its horizon, or when the origin is a warm start."""
    if not scorable(decision):
        return None
    check_gate_rooms(d)
    cfg = live_config(cfg)
    h = int(cfg.horizon_hours * 4)
    t0_at = datetime.fromisoformat(decision["t0"])
    t0 = _slot_index(d, t0_at)
    if t0 is None or t0 < 1 or t0 + h > d.n:
        return None
    hi = t0 + h
    model = sp.prior.model(dict(decision["model_params"]))
    ctx = _context(sp, d, cfg, model, t0, PlanSettings.from_config(cfg))
    ex = Exogenous(
        t_out=outdoor_series(d)[t0:hi],
        solar=d.solar[t0:hi],
        diurnal=ctx.diurnal[t0:hi],
        local_hour=d.local_hour[t0:hi].astype(np.int64),
        setpoints=np.zeros((len(model.rooms), h)),
    )
    x0 = np.array(decision["origin"]["x0"], float)
    inp = {"x0": x0, "ex": ex, "dhw": d.dhw[t0:hi]}
    regime = decision.get("regime")
    action = "measured_run" if regime in ("comfort", "comfort_off") else "permission"
    midnight = bool(decision.get("midnight"))
    acc = mpc_replay.open_loop_accuracy(ctx, t0, inp, model, midnight, action=action)
    # the gate basis: measured heat and measured outdoor (B0 7.3, B1 air_q), whatever the action
    q_meas = np.where(d.dhw[t0:hi], 0.0, d.q_heat_kw[t0:hi])
    xs_q, n_q = mpc_replay.heat_driven(model, x0, ex, q_meas)
    # diagnostic: the same with the outdoor series the plan used (forecast or the reading held)
    planned = np.array([np.nan if v is None else v for v in decision["inputs"]["t_out"]], float)
    planned = planned[:h]  # a vacation decision may have planned past the scored horizon
    xs_f, n_f = (None, 0)
    if planned.size == h and np.isfinite(planned).all():
        xs_f, n_f = mpc_replay.heat_driven(model, x0, replace(ex, t_out=planned), q_meas)
    four = _room_mean(d, DESIGN_ROOMS)
    four_off = sp.room_mean_offsets(DESIGN_ROOMS)

    def err(xs: np.ndarray | None, n: int, j: int, y: float, off: float = 0.0) -> float | None:
        e = xs[j + 1, 0] + off - y if xs is not None and j < n else np.nan
        return float(e) if np.isfinite(e) else None

    def diff(a: float, b: float) -> float | None:
        return float(a - b) if np.isfinite(a - b) else None

    room_mean: dict[str, dict[str, float | None]] = {}
    design: dict[str, dict[str, float | None]] = {}
    for hh in cfg.replay.accuracy_horizons_hours:
        j = 4 * hh - 1
        y = d.t_air[t0 + j]  # the gate: comfort-room mean, zero offset
        room_mean[f"h{hh}"] = {
            "heat": err(xs_q, n_q, j, y),
            "heat_plan_weather": err(xs_f, n_f, j, y),
            "persistence": diff(d.t_air[t0 - 1], y),
        }
        off = four_off[int(d.local_hour[t0 + j])]
        design[f"h{hh}"] = {
            "heat": err(xs_q, n_q, j, four[t0 + j], off),
            "persistence": diff(four[t0 - 1], four[t0 + j]),
        }
    plan = decision.get("plan") or {}
    solves = plan.get("solves") or []
    out: dict[str, Any] = {
        "kind": "climate_score",
        "t0": decision["t0"],
        "local_day": decision["local_day"],
        "midnight": midnight,
        "regime": regime,
        "prior_id": decision.get("prior_id"),
        "mpc_config_sha256": decision.get("mpc_config_sha256"),
        "model_hash": decision.get("model_hash"),
        "action": action,
        "weather": decision["inputs"]["weather"],
        # tagged so the gate can leave vacation decisions out later (ADR-0010)
        "vacation_phase": (decision["inputs"].get("vacation") or {}).get("phase"),
        "gate_rooms": list(GATE_ROOMS),
        "room_mean": room_mean,
        "design_rooms": design,
        "accuracy": acc,
        "plan": {
            "status": plan.get("status"),
            "solve_s": float(sum(s.get("solve_s") or 0.0 for s in solves)),
            "heat_slots": plan.get("plan_heat_slots"),
            "top_slots": plan.get("plan_top_slots"),
            "kwh": plan.get("plan_kwh") if midnight else None,
        },
    }
    return out


def day_record(d: ClimateData, j: int) -> dict[str, Any]:
    """Validity of local day *j* (preregistration section 1): space heating in part of the day,
    and the gate rooms, the heat-pump energy and the outdoor series present in at least 90% of
    the slots."""
    label, lo, hi = d.days[j]
    n = hi - lo
    rooms = np.isfinite(np.vstack([d.room_temp[r][lo:hi] for r in GATE_ROOMS])).all(axis=0)
    energy = np.isfinite(d.q_heat_kwh[lo:hi]) & np.isfinite(d.e_heat_kwh[lo:hi])
    outdoor = np.isfinite(d.t_out[lo:hi])
    heating = mpc_replay.space_heat_state(d)[lo:hi] == 1.0
    coverage = {
        "rooms": float(rooms.mean()),
        "energy": float(energy.mean()),
        "outdoor": float(outdoor.mean()),
    }
    return {
        "kind": "climate_day",
        "day": label.isoformat(),
        "slots": int(n),
        "complete": bool(d.day_complete[j]),
        "coverage": coverage,
        "space_heat_slots": int(heating.sum()),
        "valid_heating_day": bool(
            d.day_complete[j] and heating.any() and min(coverage.values()) >= 0.9
        ),
        "gate_rooms": list(GATE_ROOMS),
    }
