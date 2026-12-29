"""The DHW plan in the battery load forecast (ADR-0012, no-double-count).

When ``dhw_control.enabled`` the DHW planner's electricity is added to the load forecast (the
planned DHW slots), and the measured DHW electricity is removed from the residual (so it is not
counted twice: once in the plan and once in the trailing mean).  When disabled or shadow, the
existing behaviour is unchanged (no regression to the battery plan).

Pure: the runtime supplies the plan and the DHW history.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

import numpy as np

from .history import LoadForecast, LoadHistory

__all__ = [
    "DhwPlan",
    "apply_dhw_plan",
    "dhw_residual_history",
]


@dataclass(frozen=True)
class DhwPlan:
    """The DHW plan's electricity per slot (kWh, HeishaMon basis)."""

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


def dhw_residual_history(
    history: LoadHistory,
    *,
    dhw_kwh: np.ndarray | None,
    enabled: bool,
) -> LoadHistory | None:
    """The history with measured DHW electricity taken off each slot when *enabled*; ``None``
    without usable data.  When *enabled* is ``False`` the history is returned unchanged (no
    regression)."""
    if not enabled or dhw_kwh is None:
        return history
    if len(dhw_kwh) != len(history.starts):
        return None
    usable = history.usable & np.isfinite(dhw_kwh)
    if not usable.any():
        return None
    load = np.where(usable, history.load_kwh - np.nan_to_num(dhw_kwh), np.nan)
    return replace(history, load_kwh=load, usable=usable)


def apply_dhw_plan(
    base: LoadForecast,
    plan: DhwPlan | None,
    *,
    reason: str | None = None,
) -> LoadForecast:
    """*base* with every slot the DHW *plan* covers increased by the planned kWh.  Without a
    plan, *base* unchanged and the record says why (*reason*)."""
    record: dict[str, Any] = {
        "source": "lf0",
        "slots_total": len(base.starts),
        "slots_covered": 0,
        "reason": reason,
    }
    values = list(base.load_kwh)
    if plan is not None:
        covered: list[int] = []
        planned = 0.0
        for i, s in enumerate(base.starts):
            kwh = plan.at(s)
            if kwh is None:
                continue
            covered.append(i)
            planned += kwh
            values[i] = values[i] + kwh
        record.update(
            plan_id=plan.plan_id,
            plan_start=plan.start.isoformat(),
            valid_until=plan.valid_until.isoformat(),
        )
        if covered:
            record.update(
                source="lf0_plus_dhw_plan",
                reason=None,
                slots_covered=len(covered),
                first_covered=base.starts[covered[0]].isoformat(),
                last_covered=base.starts[covered[-1]].isoformat(),
                planned_dhw_kwh=round(planned, 4),
            )
        else:
            record["reason"] = "no_slot_covered"
    return LoadForecast(
        starts=base.starts,
        load_kwh=tuple(values),
        meta={**base.meta, "dhw_plan": record},
    )
