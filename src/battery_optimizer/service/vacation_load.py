"""Empty-house load profile for the battery planner during a vacation.

ADR-0010, amendment 2026-12-03.  The live forecast is the trailing 28-day same-slot mean of the
**whole-house** gross load (``history.forecast_load``).  During an owner-set absence it
over-predicts: the occupied days it averages carry the people (the first vacation: about 19 kWh a
day forecast against 12 measured).  Inside the absence the planner reads an **empty-house profile**:

* **Window.** The owner's Leave and Return (the same read the climate side uses,
  :func:`battery_optimizer.climate.vacation.read_window`; a rejected window is no window).  The
  profile covers the slots that start in ``[start, ready_at - warmup_hours)``: the *away* phase.
  From there to the Return the heat pump warms the house up and the normal forecast runs, which
  carries the heat pump's own measured history.  Slots after the Return are the normal forecast.
* **Profile.** The median by local hour of day of the gross load over the recorded absences' away
  slots (``[start + trim, ready_at - warmup_hours)`` of every window in the ``climate_vacations``
  records, at most ``max_age_days`` old), kWh per slot.  The median ignores the few heat-pump and
  hot-water runs of an empty week.  With fewer than ``min_days`` of such slots (the first absence
  ever, or the data is gone) the **fallback** is the ``fallback_quantile`` (10 %) by hour of day of
  the trailing history, the always-on floor of the occupied house.
* **Pure.** No I/O here: the runtime fetches the absence slots and passes arrays.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from battery_optimizer.climate.vacation import VacationWindow

from .config import VacationLoadSettings
from .history import LoadForecast, LoadHistory

__all__ = [
    "SOURCE_FALLBACK",
    "SOURCE_RECORDED",
    "AbsenceSlots",
    "EmptyHouseProfile",
    "VacationLoadSettings",
    "absence_intervals",
    "apply_profile",
    "away_end",
    "build_profile",
    "fallback_profile",
    "make_profile",
]

SOURCE_RECORDED = "recorded"
SOURCE_FALLBACK = "fallback_quantile"
#: A recorded profile needs this many usable slots in every local hour (two whole days at 15 min
#: give 8): a profile with an empty hour would be a guess.
MIN_SLOTS_PER_HOUR = 4


@dataclass(frozen=True)
class AbsenceSlots:
    """Gross load (kWh per slot) of the away intervals, on the UTC slot grid."""

    starts: tuple[datetime, ...]
    load_kwh: np.ndarray
    usable: np.ndarray


@dataclass(frozen=True)
class EmptyHouseProfile:
    """kWh per slot by local hour of day (24 values)."""

    kwh_per_slot: tuple[float, ...]
    source: str
    #: Usable slots behind it: the recorded away slots, or the trailing history's.
    slots: int
    #: ``(start, end)`` ISO of the recorded windows behind a recorded profile.
    windows: tuple[tuple[str, str], ...] = ()
    interval_seconds: int = 900
    #: Notes, e.g. why a recorded profile was not used.
    notes: tuple[str, ...] = field(default_factory=tuple)

    def daily_kwh(self) -> float:
        return float(sum(self.kwh_per_slot)) * (3600 // self.interval_seconds)

    def summary(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "slots": self.slots,
            "days": round(self.slots * self.interval_seconds / 86400.0, 2),
            "daily_kwh": round(self.daily_kwh(), 3),
            "windows": [list(w) for w in self.windows],
            "notes": list(self.notes),
        }


def away_end(window: VacationWindow, settings: VacationLoadSettings) -> datetime:
    """First instant of the warm-up: from here to the Return the normal forecast runs."""
    return window.ready_at - timedelta(hours=settings.warmup_hours)


def absence_intervals(
    windows: Sequence[tuple[datetime, datetime, datetime | None]],
    settings: VacationLoadSettings,
    *,
    now: datetime,
    cutoff: datetime,
) -> list[tuple[datetime, datetime]]:
    """The away intervals ``[start + trim, min(ready_at, end) - warmup)`` of recorded windows
    ``(start, end, ready_at)`` (``ready_at`` ``None``: ``end``), clipped to the measured past
    (*cutoff*, the history's local midnight) and to ``max_age_days``.  Empty ones are dropped."""
    out: list[tuple[datetime, datetime]] = []
    oldest = now - timedelta(days=settings.max_age_days)
    for start, end, ready in windows:
        if end <= oldest or end <= start:
            continue
        lo = start + timedelta(hours=settings.trim_start_hours)
        hi = min(ready or end, end) - timedelta(hours=settings.warmup_hours)
        hi = min(hi, cutoff)
        if hi > lo:
            out.append((lo, hi))
    return sorted(set(out))


def _local_hours(starts: Sequence[datetime], tz: ZoneInfo) -> np.ndarray:
    return np.array([s.astimezone(tz).hour for s in starts], dtype=int)


def _by_hour(
    starts: Sequence[datetime],
    load: np.ndarray,
    keep: np.ndarray,
    tz: ZoneInfo,
    reduce: Any,
) -> tuple[float, ...] | None:
    hours = _local_hours(starts, tz)
    out: list[float] = []
    for hour in range(24):
        values = load[keep & (hours == hour)]
        if values.size < MIN_SLOTS_PER_HOUR:
            return None
        out.append(float(reduce(values)))
    return tuple(out)


def build_profile(
    absence: AbsenceSlots,
    windows: Sequence[tuple[datetime, datetime]],
    settings: VacationLoadSettings,
    *,
    tz: ZoneInfo,
    interval_seconds: int = 900,
    recorded: Sequence[tuple[str, str]] = (),
) -> EmptyHouseProfile | None:
    """The recorded profile: the median by local hour of the usable *absence* slots inside the
    away *windows*.  ``None`` with fewer than ``min_days`` of such slots or an empty hour."""
    if not absence.starts:
        return None
    starts = absence.starts
    inside = np.zeros(len(starts), dtype=bool)
    for lo, hi in windows:
        inside |= np.array([lo <= s < hi for s in starts], dtype=bool)
    keep = inside & absence.usable & np.isfinite(absence.load_kwh)
    if keep.sum() * interval_seconds < settings.min_days * 86400.0:
        return None
    hourly = _by_hour(starts, absence.load_kwh, keep, tz, np.median)
    if hourly is None:
        return None
    return EmptyHouseProfile(
        kwh_per_slot=hourly,
        source=SOURCE_RECORDED,
        slots=int(keep.sum()),
        windows=tuple(recorded),
        interval_seconds=interval_seconds,
    )


def fallback_profile(
    history: LoadHistory, settings: VacationLoadSettings, *, tz: ZoneInfo, interval_seconds: int
) -> EmptyHouseProfile | None:
    """The fallback: the ``fallback_quantile`` by local hour of the trailing history (at least a
    week of usable slots)."""
    keep = history.usable & np.isfinite(history.load_kwh)
    if keep.sum() * interval_seconds < 7 * 86400.0:
        return None
    hourly = _by_hour(
        history.starts,
        history.load_kwh,
        keep,
        tz,
        lambda v: np.quantile(v, settings.fallback_quantile),
    )
    if hourly is None:
        return None
    return EmptyHouseProfile(
        kwh_per_slot=hourly,
        source=SOURCE_FALLBACK,
        slots=int(keep.sum()),
        interval_seconds=interval_seconds,
    )


def make_profile(
    history: LoadHistory,
    absence: AbsenceSlots | None,
    windows: Sequence[tuple[datetime, datetime]],
    settings: VacationLoadSettings,
    *,
    tz: ZoneInfo,
    interval_seconds: int,
    recorded: Sequence[tuple[str, str]] = (),
    note: str | None = None,
) -> EmptyHouseProfile | None:
    """The recorded profile when the recorded absences carry enough data, else the fallback."""
    profile = None
    if absence is not None:
        profile = build_profile(
            absence,
            windows,
            settings,
            tz=tz,
            interval_seconds=interval_seconds,
            recorded=recorded,
        )
    notes = [note] if note else []
    if profile is None:
        profile = fallback_profile(history, settings, tz=tz, interval_seconds=interval_seconds)
        if profile is not None and absence is not None and not note:
            notes.append("recorded absences gave too little data")
    return None if profile is None else replace(profile, notes=tuple(notes))


def apply_profile(
    forecast: LoadForecast,
    window: VacationWindow | None,
    profile: EmptyHouseProfile | None,
    settings: VacationLoadSettings,
    *,
    tz: ZoneInfo,
) -> LoadForecast:
    """*forecast* with the empty-house profile on every slot that starts in the away phase.

    No window: *forecast* itself.  A window: ``meta["vacation_load"]`` says what happened, also when
    nothing was replaced (switch off, no profile, no slot in the away phase)."""
    if window is None:
        return forecast
    stop = away_end(window, settings)
    info: dict[str, Any] = {
        "window": {
            "start": window.start.astimezone(UTC).isoformat(),
            "end": window.end.astimezone(UTC).isoformat(),
        },
        "away_until": stop.astimezone(UTC).isoformat(),
        "used": False,
        "profile": None if profile is None else profile.summary(),
        "slots": 0,
    }
    load = list(forecast.load_kwh)
    if not settings.enabled:
        info["reason"] = "disabled"
    elif profile is None:
        info["reason"] = "no_profile"
    else:
        for i, start in enumerate(forecast.starts):
            if window.start <= start < stop:
                load[i] = profile.kwh_per_slot[start.astimezone(tz).hour]
                info["slots"] += 1
        info["used"] = info["slots"] > 0
        if not info["used"]:
            info["reason"] = "no_slot_in_away_phase"
    return LoadForecast(
        starts=forecast.starts, load_kwh=tuple(load), meta={**forecast.meta, "vacation_load": info}
    )
