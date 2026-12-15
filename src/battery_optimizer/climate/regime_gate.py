"""The preregistered section-B comparison: the comfort controller's new regime against S3.

Source of every number here: ``docs/planning/climate-preregistration-2026-27.md`` section 3 and its
amendments (per-room comfort criteria, 2026-11-05); the thresholds may change only through a dated
amendment there **before go-live**, and a test pins them.

Inputs are :class:`DayRow` per local day, built by :func:`day_rows` from the climate signals on the
15-minute grid (:class:`~battery_optimizer.climate.data.ClimateData`): the S3 baseline from the
stored feature set, the new regime from the live series (``battery-optimizer
climate-regime-report``).  Both read the same columns: the heat-pump electricity is HeishaMon's
heat-mode power integrated per slot (``e_heat_kwh``, never the whole-house meter), the outdoor
temperature the model's series (``t_out_model``: the sensor's compressor-run gaps filled from the
reference station in S3 and from the archived forecasts live, as the shadow fills them), so the two
regimes share one basis.  The live slots whose heat-pump telemetry is stale are unknown.

* **Windows.** The new regime is go-live plus 7 days of settling through 2027-03-31.  The legacy
  side is the S3 winter (2025-26) of the feature set.
* **Valid heating day.** :func:`battery_optimizer.climate.shadow.day_record`'s definition (the
  climate shadow's ``climate_days``): space heating in part of the day, the gate rooms, the
  heat-pump energy and the outdoor series present in at least 90% of the slots.
* **Vacation days are left out** (declared deviation 2): the Leave day to the Return day inclusive
  of every recorded window, from the numerators, the day counts and the 4-week requirement.
* **Comfort** (amendment of 2026-11-05): per thermostat room, against the helper values in effect
  at each slot (``input_number.comfort_floor_<room>``, ``..._day_minimum_<room>``; the last sample
  at or before the slot start, at most 2 h old and inside the controller's range, else the
  default).
  (1) below its own floor at most 3% of the known slots; (2) a room whose effective day minimum
  (``max(day minimum, floor)``) is above its floor in a slot of the day window (weekdays from 12:00,
  weekends from 09:00, until 22:00 local) is below it at most 10% of those slots.  The shares
  against the default values are a diagnostic, not a gate.
* **Efficiency.** Electricity per heating degree-day (base 15 degC, daily mean outdoor), band
  matched: the days fall into the outdoor bands below 4, 4 to 8, 8 to 12 and 12 degC and above; a
  band with fewer than 10 days in either regime is pooled with its warmer neighbour (the warmest
  with its colder one).  The ratio is the new regime's electricity over what S3's kWh per
  degree-day of each pooled band would have used on the new regime's degree-days of that band; at
  most 1.20.
* **Machine.** The median of the daily compressor starts at most 20; the DHW heater's operating
  hours unchanged over the window (the room heater's hours are reported, defrost uses it).
* **DHW.** The tank never above 50 degC.  The share of hot-water energy in the scheduled window is
  **not evaluable**: hot water stays with AppDaemon ``dhw_control`` (ADR-0009, owner decision
  2026-11-18), the comfort controller schedules no hot-water window, and the report says so.

**Verdict.** UNDETERMINED with fewer than 28 valid days in the new window (the values are shown as
provisional); otherwise NO-GO if any criterion fails, UNDETERMINED if any lacks data, else GO.  A
before/after comparison is weaker than a randomised trial: a GO means "no sign of harm against
these limits", not a measured saving.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import numpy as np

from battery_optimizer.climate import shadow
from battery_optimizer.climate.data import ClimateData
from battery_optimizer.features import RawSeries

__all__ = [
    "BAND_EDGES_C",
    "COMFORT_DAY_MAX_SHARE",
    "COMFORT_FLOOR_MAX_SHARE",
    "HDD_BASE_C",
    "KWH_PER_HDD_MAX_RATIO",
    "MEDIAN_STARTS_MAX",
    "MIN_BAND_DAYS",
    "MIN_VALID_DAYS",
    "SEASON_END",
    "SETTLING_DAYS",
    "TANK_MAX_C",
    "THERMOSTAT_ROOMS",
    "DayRow",
    "band_ratio",
    "daily_increase",
    "daily_max",
    "day_rows",
    "evaluate",
    "helper_changes",
    "render_markdown",
]

COMFORT_FLOOR_MAX_SHARE = 0.03
COMFORT_DAY_MAX_SHARE = 0.10
KWH_PER_HDD_MAX_RATIO = 1.20
MEDIAN_STARTS_MAX = 20.0
TANK_MAX_C = 50.0
HDD_BASE_C = 15.0  # hack/system_sim.py HDD_BASE_C, the replay's basis
#: Inner edges of the outdoor bands (daily mean, degC): below 4, 4 to 8, 8 to 12, 12 and above.
BAND_EDGES_C = (4.0, 8.0, 12.0)
MIN_BAND_DAYS = 10
MIN_VALID_DAYS = 28  # 4 weeks of valid heating days
SETTLING_DAYS = 7
SEASON_END = date(2027, 3, 31)
#: The thermostat rooms of the comfort criteria (office A included, amendment of 2026-11-05).
THERMOSTAT_ROOMS = ("hall_kitchen", "bedroom", "office_a", "office_t")
DEFAULT_FLOOR_C = 21.0
DEFAULT_DAY_MIN_C = {"hall_kitchen": 23.5}
DEFAULT_DAY_MIN_OTHER_C = 21.0
#: The shared day window, local hours ``[start, end)``: weekdays, weekends.
DAY_WINDOW_H = {"weekday": (12, 22), "weekend": (9, 22)}
PASS, FAIL, UNDETERMINED, NOT_EVALUABLE = "PASS", "FAIL", "UNDETERMINED", "NOT_EVALUABLE"
SLOT_US = 15 * 60 * 1_000_000


@dataclass(frozen=True)
class RoomDay:
    """One room's comfort slot counts on one day (helper values and the defaults)."""

    known: int = 0
    below_floor: int = 0
    below_floor_default: int = 0
    window: int = 0
    below_day_min: int = 0
    window_default: int = 0
    below_day_min_default: int = 0
    defaulted: int = 0


@dataclass(frozen=True)
class DayRow:
    day: date
    valid: bool
    t_out_c: float | None
    e_heat_kwh: float
    starts: float | None
    tank_max_c: float | None = None
    dhw_heater_h: float | None = None
    room_heater_h: float | None = None
    rooms: dict[str, RoomDay] = field(default_factory=dict)

    @property
    def hdd(self) -> float:
        return max(0.0, HDD_BASE_C - self.t_out_c) if self.t_out_c is not None else math.nan


# ---------------------------------------------------------------------------
# Day rows
# ---------------------------------------------------------------------------


def _helper_slots(raw: RawSeries | None, starts_us: np.ndarray, lo: float, hi: float) -> np.ndarray:
    """The helper value in effect at each slot start (``NaN``: missing, stale or out of range)."""
    out = np.full(starts_us.size, np.nan)
    if raw is None or raw.t_us.size == 0:
        return out
    i = np.searchsorted(raw.t_us, starts_us, side="right") - 1
    ok = i >= 0
    j = np.where(ok, i, 0)
    v = np.asarray(raw.values, float)[j]
    age = starts_us - np.asarray(raw.t_us)[j]
    ok &= (age <= shadow.COMFORT_MAX_AGE_S * 1_000_000) & np.isfinite(v) & (v >= lo) & (v <= hi)
    out[ok] = v[ok]
    return out


def _day_window(d: ClimateData) -> np.ndarray:
    weekend = np.array([d.days[j][0].weekday() >= 5 for j in d.day_of_slot])
    hour = np.asarray(d.local_hour, float)
    w_lo, w_hi = DAY_WINDOW_H["weekday"]
    e_lo, e_hi = DAY_WINDOW_H["weekend"]
    return np.where(weekend, (hour >= e_lo) & (hour < e_hi), (hour >= w_lo) & (hour < w_hi))


def _room_levels(
    d: ClimateData, room: str, helpers: Mapping[str, RawSeries]
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """``(floor, effective day minimum, defaulted)`` per slot of *room*."""
    f_lo_hi = shadow.COMFORT_HELPERS["floor"][1]
    m_lo_hi = shadow.COMFORT_HELPERS["day_min"][1]
    floor = _helper_slots(helpers.get(f"comfort_floor_{room}"), d.starts_us, *f_lo_hi)
    day_min = _helper_slots(helpers.get(f"comfort_day_min_{room}"), d.starts_us, *m_lo_hi)
    defaulted = ~np.isfinite(floor) | ~np.isfinite(day_min)
    floor = np.where(np.isfinite(floor), floor, DEFAULT_FLOOR_C)
    dm_default = DEFAULT_DAY_MIN_C.get(room, DEFAULT_DAY_MIN_OTHER_C)
    day_min = np.where(np.isfinite(day_min), day_min, dm_default)
    return floor, np.maximum(day_min, floor), defaulted


def daily_max(raw: RawSeries | None, d: ClimateData) -> list[float | None]:
    """The largest raw sample of each local day of *d* (``None`` without samples)."""
    out: list[float | None] = []
    for lo, hi in _day_bounds_us(d):
        if raw is None:
            out.append(None)
            continue
        sel = (raw.t_us >= lo) & (raw.t_us < hi) & np.isfinite(raw.values)
        out.append(float(np.max(raw.values[sel])) if sel.any() else None)
    return out


def daily_increase(raw: RawSeries | None, d: ClimateData) -> list[float | None]:
    """The increase of a counter (*raw*) over each local day of *d*, from the last sample before
    the day; a decrease (a reset) counts as zero.  ``None`` without samples in the day."""
    out: list[float | None] = []
    for lo, hi in _day_bounds_us(d):
        if raw is None:
            out.append(None)
            continue
        t, v = np.asarray(raw.t_us), np.asarray(raw.values, float)
        ok = np.isfinite(v)
        t, v = t[ok], v[ok]
        sel = (t >= lo) & (t < hi)
        if not sel.any():
            out.append(None)
            continue
        first = int(np.argmax(sel))
        vals = v[max(first - 1, 0) : first + int(sel.sum())]
        out.append(float(np.clip(np.diff(vals), 0.0, None).sum()))
    return out


def _day_bounds_us(d: ClimateData) -> list[tuple[int, int]]:
    return [(int(d.starts_us[lo]), int(d.starts_us[hi - 1]) + SLOT_US) for _day, lo, hi in d.days]


def day_rows(
    d: ClimateData,
    *,
    helpers: Mapping[str, RawSeries] | None = None,
    tank_max_c: list[float | None] | None = None,
    dhw_heater_h: list[float | None] | None = None,
    room_heater_h: list[float | None] | None = None,
) -> list[DayRow]:
    """One :class:`DayRow` per local day of *d*.  *helpers* are the raw comfort-helper series
    keyed as :func:`battery_optimizer.climate.shadow.live_sources` keys them (absent: the defaults,
    as for S3, which had no helpers).  *tank_max_c* and the heater hours are per day of *d*
    (:func:`daily_max`, :func:`daily_increase`); without them the tank reads the slot means."""
    helpers = helpers or {}
    window = _day_window(d)
    levels = {room: _room_levels(d, room, helpers) for room in THERMOSTAT_ROOMS}
    starts = d.columns.get("compressor_starts_delta")
    tank = d.columns.get("tank_temp_mean_c")
    t_out = d.t_out_model
    rows: list[DayRow] = []
    for j, (label, lo, hi) in enumerate(d.days):
        sl = slice(lo, hi)
        n = hi - lo
        rec = shadow.day_record(d, j)
        to = t_out[sl]
        st = starts[sl] if starts is not None else None
        rooms: dict[str, RoomDay] = {}
        for room in THERMOSTAT_ROOMS:
            temp = d.room_temp.get(room)
            if temp is None:
                continue
            ta = temp[sl]
            known = np.isfinite(ta)
            floor, day_min, defaulted = (x[sl] for x in levels[room])
            dm_default = DEFAULT_DAY_MIN_C.get(room, DEFAULT_DAY_MIN_OTHER_C)
            win = window[sl] & known & (day_min > floor)
            win_default = window[sl] & known & (dm_default > DEFAULT_FLOOR_C)
            rooms[room] = RoomDay(
                known=int(known.sum()),
                below_floor=int((known & (ta < floor)).sum()),
                below_floor_default=int((known & (ta < DEFAULT_FLOOR_C)).sum()),
                window=int(win.sum()),
                below_day_min=int((win & (ta < day_min)).sum()),
                window_default=int(win_default.sum()),
                below_day_min_default=int((win_default & (ta < dm_default)).sum()),
                defaulted=int((known & defaulted).sum()),
            )
        tank_day = tank_max_c[j] if tank_max_c is not None else None
        if tank_max_c is None and tank is not None and np.isfinite(tank[sl]).any():
            tank_day = float(np.nanmax(tank[sl]))
        rows.append(
            DayRow(
                day=label,
                valid=bool(rec["valid_heating_day"]),
                t_out_c=float(np.nanmean(to)) if np.isfinite(to).sum() >= n / 2 else None,
                e_heat_kwh=float(np.nansum(d.e_heat_kwh[sl])),
                starts=(
                    float(np.nansum(st))
                    if st is not None and np.isfinite(st).mean() >= 0.95
                    else None
                ),
                tank_max_c=tank_day,
                dhw_heater_h=dhw_heater_h[j] if dhw_heater_h is not None else None,
                room_heater_h=room_heater_h[j] if room_heater_h is not None else None,
                rooms=rooms,
            )
        )
    return rows


def helper_changes(
    helpers: Mapping[str, RawSeries], start: datetime, end: datetime
) -> list[dict[str, Any]]:
    """Every change of a comfort helper's value on ``[start, end)``: time, helper, old, new."""
    lo, hi = int(start.timestamp() * 1e6), int(end.timestamp() * 1e6)
    out: list[dict[str, Any]] = []
    for key in sorted(helpers):
        if not key.startswith(("comfort_floor_", "comfort_day_min_")):
            continue
        raw = helpers[key]
        t, v = np.asarray(raw.t_us), np.asarray(raw.values, float)
        ok = np.isfinite(v)
        t, v = t[ok], v[ok]
        for i in np.flatnonzero(np.diff(v) != 0) + 1:
            if lo <= t[i] < hi:
                out.append(
                    {
                        "at": datetime.fromtimestamp(int(t[i]) / 1e6, UTC).isoformat(),
                        "helper": key,
                        "old": float(v[i - 1]),
                        "new": float(v[i]),
                    }
                )
    return sorted(out, key=lambda c: c["at"])


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------


def _band(t_out: float) -> int:
    return int(np.searchsorted(BAND_EDGES_C, t_out, side="right"))


def _band_name(lo: int, hi: int) -> str:
    edges = (-math.inf, *BAND_EDGES_C, math.inf)
    a, b = edges[lo], edges[hi + 1]
    if math.isinf(a) and math.isinf(b):
        return "all"
    if math.isinf(a):
        return f"below {b:g}"
    if math.isinf(b):
        return f"{a:g} and above"
    return f"{a:g} to {b:g}"


def _pool(legacy: list[int], new: list[int]) -> list[tuple[int, int]]:
    """Contiguous band groups ``(first, last)``: a group with fewer than :data:`MIN_BAND_DAYS` in
    either regime is pooled with its warmer neighbour (the warmest with its colder one)."""
    groups = [(b, b) for b in range(len(legacy))]

    def short(g: tuple[int, int]) -> bool:
        lo, hi = g
        return min(sum(legacy[lo : hi + 1]), sum(new[lo : hi + 1])) < MIN_BAND_DAYS

    while len(groups) > 1:
        k = next((i for i, g in enumerate(groups) if short(g)), None)
        if k is None:
            break
        m = k + 1 if k + 1 < len(groups) else k - 1
        a, b = sorted((k, m))
        groups[a : b + 1] = [(groups[a][0], groups[b][1])]
    return groups


def band_ratio(legacy: list[DayRow], new: list[DayRow]) -> dict[str, Any]:
    """The band-matched electricity ratio of *new* against *legacy* (days with an outdoor mean)."""
    leg = [r for r in legacy if r.t_out_c is not None]
    nw = [r for r in new if r.t_out_c is not None]
    nb = len(BAND_EDGES_C) + 1
    count_l = [sum(_band(r.t_out_c) == b for r in leg) for b in range(nb)]
    count_n = [sum(_band(r.t_out_c) == b for r in nw) for b in range(nb)]
    out: dict[str, Any] = {
        "legacy_days": len(leg),
        "new_days": len(nw),
        "bands": [],
        "ratio": None,
    }
    if not leg or not nw:
        out["reason"] = "no days with an outdoor mean in a regime"
        return out
    expected = used = 0.0
    for lo, hi in _pool(count_l, count_n):
        in_l = [r for r in leg if lo <= _band(r.t_out_c) <= hi]
        in_n = [r for r in nw if lo <= _band(r.t_out_c) <= hi]
        hdd_l = sum(r.hdd for r in in_l)
        hdd_n = sum(r.hdd for r in in_n)
        e_l = sum(r.e_heat_kwh for r in in_l)
        e_n = sum(r.e_heat_kwh for r in in_n)
        rate_l = e_l / hdd_l if hdd_l > 0 else None
        rate_n = e_n / hdd_n if hdd_n > 0 else None
        row = {
            "band": _band_name(lo, hi),
            "legacy_days": len(in_l),
            "new_days": len(in_n),
            "legacy_kwh_per_hdd": rate_l,
            "new_kwh_per_hdd": rate_n,
            "new_hdd": hdd_n,
            "used": bool(in_l and in_n and rate_l is not None and hdd_n > 0),
        }
        if row["used"]:
            expected += rate_l * hdd_n
            used += e_n
        out["bands"].append(row)
    if expected > 0:
        out["ratio"] = used / expected
    else:
        out["reason"] = "no band with days and degree-days in both regimes"
    return out


def _criterion(name: str, text: str, value: float | None, op: str, limit: float) -> dict[str, Any]:
    if value is None or not math.isfinite(value):
        status = UNDETERMINED
    else:
        status = PASS if (value <= limit if op == "<=" else value >= limit) else FAIL
    return {
        "name": name,
        "text": text,
        "value": value,
        "op": op,
        "threshold": limit,
        "status": status,
    }


def evaluate(
    legacy: Iterable[DayRow],
    new: Iterable[DayRow],
    *,
    go_live: date | None,
    vacation_days: frozenset[date] = frozenset(),
    changes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The section-B report: criteria, verdict and diagnostics.  *legacy* are the S3 days (all of
    them; only valid days count), *new* the live days (only those of the new window count)."""
    legacy_valid = [r for r in legacy if r.valid]
    report: dict[str, Any] = {
        "go_live": go_live.isoformat() if go_live else None,
        "legacy_valid_days": len(legacy_valid),
        "min_valid_days": MIN_VALID_DAYS,
        "changes": changes or [],
    }
    if go_live is None:
        report.update(verdict=UNDETERMINED, reason="no go-live date", criteria=[])
        return report
    first = go_live + timedelta(days=SETTLING_DAYS)
    in_window = [r for r in new if first <= r.day <= SEASON_END]
    dropped = sorted(r.day for r in in_window if r.day in vacation_days)
    days = [r for r in in_window if r.day not in vacation_days]
    valid = [r for r in days if r.valid]
    report.update(
        window={
            "first": first.isoformat(),
            "last": max((r.day for r in in_window), default=first).isoformat(),
        },
        new_days=len(days),
        new_valid_days=len(valid),
        vacation_days_dropped=[d.isoformat() for d in dropped],
        invalid_days=[r.day.isoformat() for r in days if not r.valid],
    )
    criteria: list[dict[str, Any]] = []
    comfort: dict[str, Any] = {}
    for room in THERMOSTAT_ROOMS:
        rd = [r.rooms[room] for r in valid if room in r.rooms]
        known = sum(x.known for x in rd)
        win = sum(x.window for x in rd)
        win_def = sum(x.window_default for x in rd)
        share = sum(x.below_floor for x in rd) / known if known else None
        criteria.append(
            _criterion(
                f"floor_{room}",
                f"{room} below its floor, share of all time",
                share,
                "<=",
                COMFORT_FLOOR_MAX_SHARE,
            )
        )
        day_share = sum(x.below_day_min for x in rd) / win if win else None
        if win:
            criteria.append(
                _criterion(
                    f"day_min_{room}",
                    f"{room} below its effective day minimum, share of the day-window time",
                    day_share,
                    "<=",
                    COMFORT_DAY_MAX_SHARE,
                )
            )
        comfort[room] = {
            "known_slots": known,
            "below_floor_share": share,
            "day_window_slots": win,
            "below_day_min_share": day_share,
            "defaults_below_floor_share": (
                sum(x.below_floor_default for x in rd) / known if known else None
            ),
            "defaults_below_day_min_share": (
                sum(x.below_day_min_default for x in rd) / win_def if win_def else None
            ),
            "defaulted_slot_share": sum(x.defaulted for x in rd) / known if known else None,
        }
    eff = band_ratio(legacy_valid, valid)
    criteria.append(
        _criterion(
            "kwh_per_hdd",
            "Heat-pump electricity per degree-day against S3, band matched",
            eff["ratio"],
            "<=",
            KWH_PER_HDD_MAX_RATIO,
        )
    )
    starts = [r.starts for r in valid if r.starts is not None]
    criteria.append(
        _criterion(
            "starts_median",
            "Compressor starts per day, median",
            float(np.median(starts)) if starts else None,
            "<=",
            MEDIAN_STARTS_MAX,
        )
    )
    heater = [r.dhw_heater_h for r in days]
    criteria.append(
        _criterion(
            "dhw_heater_hours",
            "DHW heater operating hours added in the window",
            float(sum(heater)) if heater and all(h is not None for h in heater) else None,
            "<=",
            0.0,
        )
    )
    tank = [r.tank_max_c for r in days if r.tank_max_c is not None]
    criteria.append(
        _criterion(
            "tank_max",
            "Tank temperature, maximum",
            max(tank) if tank else None,
            "<=",
            TANK_MAX_C,
        )
    )
    criteria.append(
        {
            "name": "dhw_window_share",
            "text": "Share of DHW heat-pump energy in the scheduled window",
            "value": None,
            "op": ">=",
            "threshold": 0.80,
            "status": NOT_EVALUABLE,
            "reason": (
                "hot water stays with AppDaemon dhw_control (ADR-0009, owner decision "
                "2026-11-18): the comfort controller schedules no hot-water window"
            ),
        }
    )
    statuses = [c["status"] for c in criteria if c["status"] != NOT_EVALUABLE]
    if len(valid) < MIN_VALID_DAYS:
        verdict = UNDETERMINED
        report["reason"] = f"{len(valid)} valid days in the new window, {MIN_VALID_DAYS} required"
        report["provisional"] = True
    elif FAIL in statuses:
        verdict = "NO-GO"
    elif UNDETERMINED in statuses:
        verdict = UNDETERMINED
        report["reason"] = "a criterion lacks data"
    else:
        verdict = "GO"
    room_heater = [r.room_heater_h for r in days if r.room_heater_h is not None]
    report.update(
        verdict=verdict,
        criteria=criteria,
        comfort=comfort,
        efficiency=eff,
        room_heater_hours=float(sum(room_heater)) if room_heater else None,
        not_evaluable=[c["name"] for c in criteria if c["status"] == NOT_EVALUABLE],
    )
    return report


def _fmt(x: Any) -> str:
    if x is None:
        return "-"
    if isinstance(x, float):
        return f"{x:.3f}"
    return str(x)


def render_markdown(report: dict[str, Any]) -> str:
    lines = ["# Climate section B: new regime against S3", ""]
    reason = f" ({report['reason']})" if report.get("reason") else ""
    lines.append(f"- **Verdict: {report['verdict']}**{reason}")
    if report.get("provisional"):
        lines.append("- The values below are **provisional**: the data requirement is not met.")
    lines.append(f"- Go-live: {report.get('go_live')}; window: {report.get('window')}")
    lines.append(
        f"- New window: {report.get('new_days', 0)} days, {report.get('new_valid_days', 0)} valid "
        f"(at least {report['min_valid_days']}); S3 valid days: {report['legacy_valid_days']}"
    )
    if report.get("vacation_days_dropped"):
        lines.append(f"- Vacation days left out: {', '.join(report['vacation_days_dropped'])}")
    if report.get("invalid_days"):
        lines.append(f"- Invalid days: {', '.join(report['invalid_days'])}")
    lines += ["", "| Criterion | Value | Limit | Status |", "|---|---|---|---|"]
    for c in report.get("criteria", []):
        lines.append(
            f"| {c['text']} | {_fmt(c['value'])} | {c['op']} {c['threshold']:g} | {c['status']} |"
        )
    for c in report.get("criteria", []):
        if c.get("reason"):
            lines.append(f"\n{c['name']}: {c['status']}, {c['reason']}.")
    eff = report.get("efficiency")
    if eff:
        lines += [
            "",
            "| Band (degC) | S3 days | New days | S3 kWh/HDD | New kWh/HDD | Used |",
            "|---|---|---|---|---|---|",
        ]
        for b in eff["bands"]:
            lines.append(
                f"| {b['band']} | {b['legacy_days']} | {b['new_days']} | "
                f"{_fmt(b['legacy_kwh_per_hdd'])} | {_fmt(b['new_kwh_per_hdd'])} | {b['used']} |"
            )
    if report.get("comfort"):
        lines += [
            "",
            "| Room | Below floor | Below day min | Defaults: below floor | Defaults: below day "
            "min | Default-valued slots |",
            "|---|---|---|---|---|---|",
        ]
        for room, c in report["comfort"].items():
            lines.append(
                f"| {room} | {_fmt(c['below_floor_share'])} | {_fmt(c['below_day_min_share'])} | "
                f"{_fmt(c['defaults_below_floor_share'])} | "
                f"{_fmt(c['defaults_below_day_min_share'])} | {_fmt(c['defaulted_slot_share'])} |"
            )
    if report.get("room_heater_hours") is not None:
        hours = report["room_heater_hours"]
        lines.append(f"\nRoom heater hours added (defrost, reported only): {hours:g}")
    if report.get("changes"):
        lines += ["", "Helper changes in the window:", ""]
        for ch in report["changes"]:
            lines.append(f"- {ch['at']} {ch['helper']}: {ch['old']:g} -> {ch['new']:g}")
    lines += [
        "",
        "A before/after comparison is weaker than a randomised trial: weather, occupancy, tariff, "
        "the setpoints and the water target differ between the periods. A GO means no sign of "
        "harm against these limits, not a measured saving.",
    ]
    return "\n".join(lines) + "\n"
