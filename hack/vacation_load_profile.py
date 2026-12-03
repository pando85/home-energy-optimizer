#!/usr/bin/env python3
"""Empty-house load profile of a vacation, replayed on a past absence (read-only).

For one absence window (``--window LEAVE RETURN``, local ``YYYY-MM-DDTHH:MM``, the owner's helpers)
it fetches the gross load from Prometheus (the service's own reconstruction, grid minus charge plus
discharge) and, for every local day of the window, reproduces what the planner would have forecast
on that day with the trailing mean alone (**before**) and with the vacation load profile
(**after**, ``service/vacation_load.py`` as configured in ``--service-config``: the recorded profile
from the elapsed away days of the same window once there are ``min_days`` of them, else the fallback
quantile of the trailing history).  Per day and over the away phase it prints the daily energy of
actual, before and after, and the per-slot MAE and bias.

``--after-days N`` instead replays the **days after the Return** (the Return day plus 1 to N, as far
as data exists): the normal forecast with the full trailing history (**before**) and with the
recorded vacation days left out of it (**after**, ``vacation_load.exclude_vacation_days``, with
``--settle`` extra days after the Return left out too), against the measured load.

``--replay`` also runs the battery planner's day-ahead policy (one MILP per local day, the
benchmark's ``policy_day_ahead``, SOC rolled forward) over the whole window with each forecast
against the measured load and the realised PVPC price, and prints the grid energy and the meter
cost of each (the plan only differs through the forecast).  A sanity check of the profile, not a
benchmark: the live planner replans every slot and sees the measured SOC.

Prometheus is only read (``--prometheus-url``, e.g. a ``kubectl port-forward`` of the long-term
instance); nothing is written.  The figures are private household data: never commit them.

Usage:
    uv run python hack/vacation_load_profile.py --prometheus-url http://localhost:19090 \\
        --window 2026-11-25T00:00 2026-12-02T22:00 [--replay] [--service-config config/service.yaml]
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

_PROJECT = Path(__file__).resolve().parent.parent
if str(_PROJECT / "src") not in sys.path:
    sys.path.insert(0, str(_PROJECT / "src"))

import httpx  # noqa: E402

from battery_optimizer.battery import Horizon  # noqa: E402
from battery_optimizer.battery_telemetry import load_battery_telemetry  # noqa: E402
from battery_optimizer.climate.vacation import VacationSettings, VacationWindow  # noqa: E402
from battery_optimizer.config import load_config  # noqa: E402
from battery_optimizer.policies import DayAheadDay, policy_day_ahead  # noqa: E402
from battery_optimizer.service.config import load_service_config  # noqa: E402
from battery_optimizer.service.history import (  # noqa: E402
    BASIS_GRID_PLUS_BATTERY,
    PRICE_METRIC,
    LoadHistory,
    PrometheusHistory,
    fetch_points,
    forecast_load,
)
from battery_optimizer.service.planner import battery_spec_from_tariff  # noqa: E402
from battery_optimizer.service.timegrid import (  # noqa: E402
    local_day_bounds_utc,
    slot_range,
)
from battery_optimizer.service.vacation_load import (  # noqa: E402
    AbsenceSlots,
    absence_intervals,
    apply_profile,
    make_profile,
)

HISTORY_DAYS = 28


def _local(text: str, tz: ZoneInfo) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=tz).astimezone(UTC)


def _history(starts, load, day: date, tz: ZoneInfo, interval: int) -> LoadHistory:
    """The trailing history the service holds on local *day* (28 days, cut at its midnight)."""
    cutoff, _ = local_day_bounds_utc(day, tz)
    first, _ = local_day_bounds_utc(day - timedelta(days=HISTORY_DAYS), tz)
    keep = [i for i, s in enumerate(starts) if first <= s < cutoff]
    values = load[keep]
    return LoadHistory(
        starts=tuple(starts[i] for i in keep),
        load_kwh=values,
        usable=~np.isnan(values),
        cutoff=cutoff,
        cutoff_day=day,
        window_days=HISTORY_DAYS,
        basis=BASIS_GRID_PLUS_BATTERY,
        fetched_at=cutoff,
    )


def _prices(
    client,
    base_url: str,
    entity: str,
    starts,
) -> np.ndarray:
    """Realised hourly price per slot (EUR/kWh): the last sample at or before the slot start."""
    points = fetch_points(
        client,
        base_url,
        entity,
        PRICE_METRIC,
        starts[0] - timedelta(hours=3),
        starts[-1] + timedelta(hours=1),
    )
    points.sort(key=lambda p: p.ts)
    out = np.full(len(starts), np.nan)
    j = -1
    for i, s in enumerate(starts):
        while j + 1 < len(points) and points[j + 1].ts <= s:
            j += 1
        if j >= 0:
            out[i] = points[j].value
    return out


def _after_return(starts, load, window, config, tz, interval, days, settle, settings) -> None:
    """Forecast of the days after the Return with and without the vacation days in the history."""
    from battery_optimizer.climate.shadow_gates import vacation_days
    from battery_optimizer.service.vacation_load import exclude_vacation_days

    index = {s: i for i, s in enumerate(starts)}
    skip = vacation_days([(window.start, window.end + timedelta(days=settle))], tz)
    ret = window.end.astimezone(tz).date()
    scale = 3600 // interval * 1000
    print(f"after the Return ({ret}), vacation days left out + {settle} settle day(s)")
    print(
        f"{'day':<11}{'slots':>6}{'actual':>8}{'before':>8}{'after':>8}"
        f"   MAE W/slot before/after   bias W/slot before/after   (kWh over the slots with data)"
    )
    agg: dict[str, list[np.ndarray]] = {"actual": [], "before": [], "after": []}
    for k in range(0, days + 1):
        day = ret + timedelta(days=k)
        cutoff, day_end = local_day_bounds_utc(day, tz)
        slots = slot_range(cutoff, day_end, interval)
        actual = np.array([load[index[s]] if s in index else np.nan for s in slots])
        ok = ~np.isnan(actual)
        if ok.sum() < 8:
            break
        history = _history(starts, load, day, tz, interval)
        kept, info = exclude_vacation_days(
            history, skip, settings, tz=tz, interval_seconds=interval
        )
        before = np.array(
            forecast_load(
                history, slots, tz=tz, window_days=HISTORY_DAYS, interval_seconds=interval
            ).load_kwh
        )
        after = np.array(
            forecast_load(
                kept, slots, tz=tz, window_days=HISTORY_DAYS, interval_seconds=interval
            ).load_kwh
        )
        label = "return" if k == 0 else f"+{k}"
        note = "" if info is None or info["applied"] else f"  [{info['reason']}]"
        print(
            f"{day.isoformat():<11}{int(ok.sum()):>6}{actual[ok].sum():8.2f}{before[ok].sum():8.2f}"
            f"{after[ok].sum():8.2f}   {np.mean(np.abs(before - actual)[ok]) * scale:9.0f} /"
            f"{np.mean(np.abs(after - actual)[ok]) * scale:5.0f}   "
            f"{np.mean((before - actual)[ok]) * scale:10.0f} /"
            f"{np.mean((after - actual)[ok]) * scale:5.0f}    {label}{note}"
        )
        if k >= 1:
            for name, vec in (("actual", actual), ("before", before), ("after", after)):
                agg[name].append(vec[ok])
    if not agg["actual"]:
        return
    act, bef, aft = (np.concatenate(agg[n]) for n in ("actual", "before", "after"))
    n_days = len(act) * interval / 86400.0
    print(
        f"\ndays after the Return ({n_days:.2f} days): actual {act.sum() / n_days:.2f}, before "
        f"{bef.sum() / n_days:.2f}, after {aft.sum() / n_days:.2f} kWh/day; MAE before "
        f"{np.mean(np.abs(bef - act)) * scale:.0f} W, after "
        f"{np.mean(np.abs(aft - act)) * scale:.0f} W; bias before "
        f"{np.mean(bef - act) * scale:.0f} W, after {np.mean(aft - act) * scale:.0f} W per slot"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--prometheus-url", required=True)
    ap.add_argument("--window", nargs=2, metavar=("LEAVE", "RETURN"), required=True)
    ap.add_argument("--service-config", default=str(_PROJECT / "config" / "service.yaml"))
    ap.add_argument("--tariff", default=str(_PROJECT / "config" / "tariff.yaml"))
    ap.add_argument("--replay", action="store_true", help="also replay the day-ahead battery plan")
    ap.add_argument("--after-days", type=int, default=0, help="replay the N days after the Return")
    ap.add_argument("--settle", type=int, default=0, help="--after-days: extra days left out")
    args = ap.parse_args()

    config = load_service_config(Path(args.service_config))
    tz, settings = config.tz, config.planning.vacation_load
    interval = config.planning.interval_seconds
    start, end = _local(args.window[0], tz), _local(args.window[1], tz)
    ready = max(start, end - timedelta(minutes=VacationSettings().ready_margin_minutes))
    window = VacationWindow(start, end, ready)
    fetcher = PrometheusHistory(
        base_url=args.prometheus_url,
        timeout_s=120.0,
        tz=tz,
        window_days=HISTORY_DAYS,
        grid_energy_entity=config.entities.get("grid_energy"),
        price_entity=None,
        battery_charge_energy_entity=config.entities.get("battery_charge_energy"),
        battery_discharge_energy_entity=config.entities.get("battery_discharge_energy"),
        battery_commissioned_at=load_battery_telemetry(Path(args.service_config)).commissioned_at,
        interval_seconds=interval,
    )
    first_day = start.astimezone(tz).date()
    last_day = end.astimezone(tz).date()
    fetch_from, _ = local_day_bounds_utc(first_day - timedelta(days=HISTORY_DAYS + 1), tz)
    _, fetch_to = local_day_bounds_utc(last_day + timedelta(days=max(args.after_days, 0)), tz)
    fetch_to = min(fetch_to, datetime.now(UTC).replace(minute=0, second=0, microsecond=0))
    starts, load, _usable = fetcher.fetch_intervals([(fetch_from, fetch_to)])
    starts = list(starts)
    index = {s: i for i, s in enumerate(starts)}
    if args.after_days:
        _after_return(
            starts, load, window, config, tz, interval, args.after_days, args.settle, settings
        )
        return 0
    away_until = ready - timedelta(hours=settings.warmup_hours)
    print(
        f"window {window.start.isoformat()} .. {window.end.isoformat()}  "
        f"ready {ready.isoformat()}  away until {away_until.isoformat()}"
    )
    print(
        f"{'day':<11}{'profile':<18}{'actual':>8}{'before':>8}{'after':>8}"
        f"   MAE W/slot before/after   bias W/slot before/after   (kWh per local day)"
    )

    forecasts: dict[str, list[np.ndarray]] = {"before": [], "after": []}
    day_slots: list[list[datetime]] = []
    agg = {"before": [], "after": [], "actual": []}
    day = first_day
    while day <= last_day:
        cutoff, day_end = local_day_bounds_utc(day, tz)
        slots = slot_range(cutoff, day_end, interval)
        history = _history(starts, load, day, tz, interval)
        before = forecast_load(
            history, slots, tz=tz, window_days=HISTORY_DAYS, interval_seconds=interval
        )
        noon = cutoff + timedelta(hours=12)
        intervals = absence_intervals(
            [(window.start, window.end, window.ready_at)], settings, now=noon, cutoff=cutoff
        )
        keep = [i for i, s in enumerate(starts) if any(lo <= s < hi for lo, hi in intervals)]
        absence = (
            AbsenceSlots(tuple(starts[i] for i in keep), load[keep], ~np.isnan(load[keep]))
            if keep
            else None
        )
        profile = make_profile(
            history, absence, intervals, settings, tz=tz, interval_seconds=interval
        )
        after = apply_profile(before, window, profile, settings, tz=tz)
        actual = np.array([load[index[s]] if s in index else np.nan for s in slots])
        ok = ~np.isnan(actual)
        b, a = np.array(before.load_kwh), np.array(after.load_kwh)
        away = np.array(
            [window.start <= s < ready - timedelta(hours=settings.warmup_hours) for s in slots]
        )
        for name, vec in (("before", b), ("after", a), ("actual", actual)):
            agg[name].append(vec[ok & away])
        scale = 3600 // interval * 1000
        label = profile.source if profile else "none"
        print(
            f"{day.isoformat():<11}{label:<18}{np.nansum(actual):8.2f}{b[ok].sum():8.2f}"
            f"{a[ok].sum():8.2f}   {np.mean(np.abs(b - actual)[ok]) * scale:9.0f} /"
            f"{np.mean(np.abs(a - actual)[ok]) * scale:5.0f}   "
            f"{np.mean((b - actual)[ok]) * scale:10.0f} /{np.mean((a - actual)[ok]) * scale:5.0f}"
            f"    away slots {int((away & ok).sum())}"
        )
        forecasts["before"].append(b)
        forecasts["after"].append(a)
        day_slots.append(slots)
        day += timedelta(days=1)

    act, bef, aft = (np.concatenate(agg[k]) for k in ("actual", "before", "after"))
    scale = 3600 // interval * 1000
    days = len(act) * interval / 86400.0
    print(
        f"\naway phase ({days:.2f} days, {len(act)} slots): actual {act.sum() / days:.2f}, "
        f"before {bef.sum() / days:.2f}, after {aft.sum() / days:.2f} kWh/day; "
        f"MAE before {np.mean(np.abs(bef - act)) * scale:.0f} W, after "
        f"{np.mean(np.abs(aft - act)) * scale:.0f} W; bias before "
        f"{np.mean(bef - act) * scale:.0f} W, after {np.mean(aft - act) * scale:.0f} W per slot"
    )
    if not args.replay:
        return 0

    tariff = load_config(Path(args.tariff))
    spec, import_limit, _ = battery_spec_from_tariff(tariff, 0.5)
    all_slots = [s for d in day_slots for s in d]
    actual = np.array([load[index[s]] if s in index else np.nan for s in all_slots])
    usable = ~np.isnan(actual)
    with httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0)) as client:
        price = _prices(client, fetcher._base_url, config.entities.get("price"), all_slots)
    usable &= ~np.isnan(price)
    horizon = Horizon(
        interval_seconds=interval,
        prices=np.nan_to_num(price),
        load_kwh=np.nan_to_num(actual),
        usable=usable,
        import_limit_kw=import_limit,
    )
    cursor, days_ahead = 0, {"before": [], "after": []}
    for k, slots in enumerate(day_slots):
        for name in days_ahead:
            days_ahead[name].append(
                DayAheadDay(
                    (first_day + timedelta(days=k)).isoformat(),
                    cursor,
                    cursor + len(slots),
                    np.nan_to_num(forecasts[name][k]),
                )
            )
        cursor += len(slots)
    terminal = float(np.nanmean(price))
    print(f"\nreplay: {len(all_slots)} slots, terminal value {terminal:.4f} EUR/kWh")
    results = {}
    for name in ("before", "after"):
        schedule, telemetry = policy_day_ahead(
            spec,
            horizon,
            days_ahead[name],
            terminal_value_eur_per_kwh=terminal,
            time_limit_s=60.0,
            mip_rel_gap=1e-4,
            mip_abs_gap=1e-6,
            throughput_cost_eur_per_kwh=config.planning.throughput_cost_eur_per_kwh,
        )
        results[name] = schedule
        print(
            f"  {name:<7} grid import {schedule.grid_kwh[usable].sum():7.2f} kWh  charge "
            f"{schedule.charge_kwh[usable].sum():6.2f}  discharge "
            f"{schedule.discharge_kwh[usable].sum():6.2f}  meter cost "
            f"{schedule.meter_cost_eur:7.3f} EUR  terminal SOC {schedule.terminal_soc_kwh:5.2f} kWh"
        )
    b, a = results["before"], results["after"]
    d_grid = a.grid_kwh[usable].sum() - b.grid_kwh[usable].sum()
    d_cost = a.meter_cost_eur - b.meter_cost_eur
    d_soc = a.terminal_soc_kwh - b.terminal_soc_kwh
    print(
        f"  after minus before: grid import {d_grid:+.2f} kWh, meter cost {d_cost:+.3f} EUR, "
        f"terminal SOC {d_soc:+.2f} kWh"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
