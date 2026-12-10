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

Pure: the runtime supplies the plan (:class:`HeatPumpPlan`, the in-process climate decision, only
while the climate actuator executes it) and the two forecasts.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

import numpy as np

from .history import LoadForecast, LoadHistory

__all__ = [
    "SOURCE_LF0",
    "SOURCE_RESIDUAL_PLUS_PLAN",
    "HeatPumpPlan",
    "apply_heat_pump_plan",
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


def apply_heat_pump_plan(
    base: LoadForecast,
    residual: LoadForecast | None,
    plan: HeatPumpPlan | None,
    *,
    reason: str | None = None,
    usable_slots: int | None = None,
) -> LoadForecast:
    """*base* (plain LF-0) with every slot the *plan* covers replaced by the *residual* forecast
    plus the planned kWh (floored at 0).  Without a plan or a residual forecast, *base* unchanged
    and the record says why (*reason*).  ``forecast_meta.heat_pump_plan`` records the source, the
    plan and how many slots it covered."""
    record: dict[str, Any] = {
        "source": SOURCE_LF0,
        "slots_total": len(base.starts),
        "slots_covered": 0,
        "reason": reason,
    }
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
            values[i] = max(0.0, residual.load_kwh[i] + kwh)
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
