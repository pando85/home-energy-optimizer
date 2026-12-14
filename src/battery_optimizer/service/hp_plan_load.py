"""The heat-pump plan in the battery load forecast (C6, ``planning.heat_pump_plan``).

Much of the winter house load is the heat pump, and its space heating now follows the climate
optimizer's plan, which the trailing mean (LF-0) learns only by lag.  With the switch on, every slot
the climate plan covers reads

    ``LF-0(gross - measured space-heating electricity) + planned space-heating electricity``

and every other slot plain LF-0 (docs/components/hp-consumption-forecast.md).  Both heat-pump terms
are on the **HeishaMon** basis: the plan's ``plan_elec_slot`` comes from the COP model fitted on the
HeishaMon heat counters, and the residual removes ``sensor.aquarea_heat_energy_consumed``, the same
basis, so nothing is counted twice.  The branch meter's excess over HeishaMon (about 1.28 times)
stays in the residual and is learnt by LF-0 as before.  The plan holds **space heating only** (no
hot water: the MPC never heats in a DHW slot and prices no hot-water run, no standby), so hot water,
standby and cooling stay in the residual too.

The plan's electricity is scaled by a bounded online calibration (``calibrate``, on by default): the
measured space-heating electricity over the planned electricity of the slots the climate plan
executed (each live ``planned`` decision's first hour) in the last ``calibration_window_days`` days
of the history, clamped to ``[calibration_min_factor, calibration_max_factor]`` and 1.0 with fewer
than ``calibration_min_slots`` such slots.  After the 2026-12-10 thermal refit the plan's heat ran
about 1.13 times what the unit delivered at the water target the actuator wrote, and its COP about
0.9 of the measured one, so its electricity ran 1.2 to 1.3 times the counter; the ratio absorbs
both, refit to refit.

Pure: the runtime supplies the plan (:class:`HeatPumpPlan`, the in-process climate decision, only
while the climate actuator executes it) and the two forecasts.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

import numpy as np

from .history import LoadForecast, LoadHistory

__all__ = [
    "CALIBRATION_OFF",
    "SOURCE_LF0",
    "SOURCE_RESIDUAL_PLUS_PLAN",
    "HeatPumpPlan",
    "PlanCalibration",
    "apply_heat_pump_plan",
    "calibrate",
    "plan_from_record",
    "residual_history",
]

#: ``forecast_meta.heat_pump_plan.source``: what the forecast is.
SOURCE_LF0 = "lf0"
SOURCE_RESIDUAL_PLUS_PLAN = "lf0_residual_plus_hp_plan"


@dataclass(frozen=True)
class HeatPumpPlan:
    """The climate plan's space-heating electricity per slot (kWh, HeishaMon basis)."""

    plan_id: str
    start: datetime
    step: timedelta
    elec_kwh: tuple[float | None, ...]
    valid_until: datetime

    def at(self, slot: datetime) -> float | None:
        """The planned kWh of the slot starting at *slot*, ``None`` outside the plan or unknown."""
        offset = slot - self.start
        if offset < timedelta(0) or offset % self.step:
            return None
        i = offset // self.step
        if i >= len(self.elec_kwh):
            return None
        value = self.elec_kwh[i]
        if value is None or not math.isfinite(value) or value < 0:
            return None
        return float(value)


def residual_history(history: LoadHistory) -> LoadHistory | None:
    """The history with the measured space-heating electricity taken off each slot; a slot where
    either is unknown is unusable.  ``None`` without a heat-pump history or a usable slot."""
    hp = history.heat_pump_kwh
    if hp is None or len(hp) != len(history.starts):
        return None
    usable = history.usable & np.isfinite(hp)
    if not usable.any():
        return None
    load = np.where(usable, history.load_kwh - np.nan_to_num(hp), np.nan)
    return replace(history, load_kwh=load, usable=usable)


@dataclass(frozen=True)
class PlanCalibration:
    """The factor the plan's electricity is scaled by, and the evidence for it.

    ``factor`` is applied (1.0 when ``reason`` says why not); ``ratio`` is the unclamped measured /
    planned ratio, ``None`` without enough data."""

    factor: float
    reason: str | None
    ratio: float | None = None
    slots: int = 0
    planned_kwh: float = 0.0
    measured_kwh: float = 0.0
    window_start: datetime | None = None
    window_end: datetime | None = None

    def record(self) -> dict[str, Any]:
        return {
            "factor": round(self.factor, 4),
            "reason": self.reason,
            "ratio": None if self.ratio is None else round(self.ratio, 4),
            "slots": self.slots,
            "planned_kwh": round(self.planned_kwh, 4),
            "measured_kwh": round(self.measured_kwh, 4),
            "window_start": None if self.window_start is None else self.window_start.isoformat(),
            "window_end": None if self.window_end is None else self.window_end.isoformat(),
        }


#: ``PlanCalibration`` with the switch off.
CALIBRATION_OFF = PlanCalibration(1.0, "disabled")


def calibrate(
    history: LoadHistory,
    executed: Mapping[datetime, float | None],
    *,
    window_days: int,
    min_slots: int,
    min_factor: float,
    max_factor: float,
) -> PlanCalibration:
    """Measured over planned space-heating electricity on the slots of the last *window_days* days
    before the history's cutoff that a live plan executed (*executed*: slot start -> the planned
    kWh, ``None`` for a slot no live plan ran) and whose history slot is usable with a known heat
    counter.  Clamped to ``[min_factor, max_factor]``; 1.0 with fewer than *min_slots* such slots or
    no planned energy."""
    end = history.cutoff
    start = end - timedelta(days=window_days)
    hp = history.heat_pump_kwh
    if hp is None or len(hp) != len(history.starts):
        return PlanCalibration(1.0, "no_heat_pump_history", window_start=start, window_end=end)
    planned = measured = 0.0
    n = 0
    for i, s in enumerate(history.starts):
        if s < start or s >= end or not history.usable[i] or not math.isfinite(hp[i]):
            continue
        kwh = executed.get(s)
        if kwh is None or not math.isfinite(kwh) or kwh < 0:
            continue
        planned += kwh
        measured += float(hp[i])
        n += 1
    out = PlanCalibration(
        1.0,
        None,
        slots=n,
        planned_kwh=planned,
        measured_kwh=measured,
        window_start=start,
        window_end=end,
    )
    if n < min_slots:
        return replace(out, reason="too_few_slots")
    if planned <= 0:
        return replace(out, reason="no_planned_energy")
    ratio = measured / planned
    return replace(out, factor=min(max_factor, max(min_factor, ratio)), ratio=ratio)


def apply_heat_pump_plan(
    base: LoadForecast,
    residual: LoadForecast | None,
    plan: HeatPumpPlan | None,
    *,
    reason: str | None = None,
    usable_slots: int | None = None,
    calibration: PlanCalibration | None = None,
) -> LoadForecast:
    """*base* (plain LF-0) with every slot the *plan* covers replaced by the *residual* forecast
    plus the planned kWh times the *calibration* factor (floored at 0).  Without a plan or a
    residual forecast, *base* unchanged and the record says why (*reason*).
    ``forecast_meta.heat_pump_plan`` records the source, the plan, how many slots it covered and the
    calibration."""
    factor = 1.0 if calibration is None else calibration.factor
    record: dict[str, Any] = {
        "source": SOURCE_LF0,
        "slots_total": len(base.starts),
        "slots_covered": 0,
        "reason": reason,
    }
    if calibration is not None:
        record["calibration"] = calibration.record()
    values = list(base.load_kwh)
    if plan is not None and residual is not None:
        if tuple(residual.starts) != tuple(base.starts):
            raise ValueError("the residual forecast is for other slots")
        covered: list[int] = []
        planned = replaced = 0.0
        for i, s in enumerate(base.starts):
            kwh = plan.at(s)
            if kwh is None:
                continue
            covered.append(i)
            planned += kwh
            replaced += values[i]
            values[i] = max(0.0, residual.load_kwh[i] + factor * kwh)
        record.update(
            plan_id=plan.plan_id,
            plan_start=plan.start.isoformat(),
            valid_until=plan.valid_until.isoformat(),
            residual_usable_slots=usable_slots,
        )
        if covered:
            record.update(
                source=SOURCE_RESIDUAL_PLUS_PLAN,
                reason=None,
                slots_covered=len(covered),
                first_covered=base.starts[covered[0]].isoformat(),
                last_covered=base.starts[covered[-1]].isoformat(),
                planned_hp_kwh=round(planned, 4),
                applied_hp_kwh=round(factor * planned, 4),
                lf0_kwh_replaced=round(replaced, 4),
                forecast_kwh_covered=round(sum(values[i] for i in covered), 4),
            )
        else:
            record["reason"] = "no_slot_covered"
    return LoadForecast(
        starts=base.starts,
        load_kwh=tuple(values),
        meta={**base.meta, "heat_pump_plan": record},
    )


def plan_from_record(
    plan_id: str, start: datetime, step: timedelta, elec: Sequence[Any], valid_until: datetime
) -> HeatPumpPlan:
    """A :class:`HeatPumpPlan` from raw per-slot values (non-numbers read as unknown)."""
    values: list[float | None] = []
    for v in elec:
        ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        values.append(float(v) if ok else None)
    return HeatPumpPlan(plan_id, start, step, tuple(values), valid_until)
