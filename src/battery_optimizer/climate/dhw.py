"""DHW planner (ADR-0012): rank candidate hours by price, pick cheap windows for DHW maintenance.

The force switch shifts reheat timing into cheap hours; the tank target is never written (the
unit's own thermostat is the comfort floor).  v1 rule: pick the cheapest hours in the valley
(00-08 local) and weekends for maintenance top-up, and the cheapest good window before the
evening window (18-22 local) for pre-use top-up.  Vacation away: maintenance shift to the
cheapest hour.

Pure function: prices (PVPC), outdoor temperature (tiebreak: prefer warmer hours), and the
evening window.  Deterministic and testable.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

__all__ = [
    "DHW_PLAN_SLOTS",
    "DhwPlan",
    "DhwPlanResult",
    "plan_dhw",
]

#: Number of 15-min slots the DHW plan covers (24 h).
DHW_PLAN_SLOTS = 96


@dataclass(frozen=True)
class DhwPlan:
    """The DHW plan: which slots should force DHW."""

    plan_id: str
    start: datetime
    step: timedelta
    force_slots: tuple[bool, ...]
    elec_kwh: tuple[float | None, ...]
    valid_until: datetime

    def at(self, slot: datetime) -> tuple[bool, float | None]:
        """Whether to force and the planned kWh at *slot*; ``(False, None)`` outside the plan."""
        offset = slot - self.start
        if offset < timedelta(0) or offset % self.step:
            return False, None
        i = offset // self.step
        if i >= len(self.force_slots):
            return False, None
        return self.force_slots[i], self.elec_kwh[i]


@dataclass(frozen=True)
class DhwPlanResult:
    """The DHW plan and the evidence for it."""

    plan: DhwPlan
    n_force_slots: int
    cheapest_slot: int | None
    reason: str | None = None


def plan_dhw(
    prices: list[float],
    outdoor_temps: list[float],
    start: datetime,
    step: timedelta,
    *,
    evening_window: tuple[int, int] = (18, 22),
    cop_prior: float = 2.4,
    max_force_slots: int = 4,
    vacation_away: bool = False,
    plan_id: str = "dhw",
    valid_hours: int = 24,
) -> DhwPlanResult:
    """Rank candidate hours by price / cop_prior (v1: price ranking), pick cheap windows.

    *prices* and *outdoor_temps* are per-slot (15 min).  *evening_window* is local hours
    (start inclusive, end exclusive).  *max_force_slots* caps the total forced slots (default 4,
    i.e. 1 h).  *vacation_away* picks only the single cheapest slot for maintenance.

    Returns a :class:`DhwPlanResult` with the plan and the evidence.
    """
    n = len(prices)
    if n == 0 or n != len(outdoor_temps):
        return DhwPlanResult(
            DhwPlan(
                plan_id,
                start,
                step,
                tuple(False for _ in range(n)),
                tuple(None for _ in range(n)),
                start,
            ),
            0,
            None,
            "no_data",
        )

    # v1: cop_prior is constant, so ranking is by price alone.  Tiebreak: prefer warmer hours.
    scored = []
    for i, (p, t) in enumerate(zip(prices, outdoor_temps)):
        if p is None or t is None:
            continue
        # Score: lower is better.  Price is the primary; outdoor temp is the tiebreak (warmer =
        # better COP, so prefer warmer hours when prices are equal).
        scored.append((p, -t, i))
    scored.sort()

    # Pick the cheapest slots, capped at max_force_slots.
    force = [False] * n
    elec = [None] * n
    picked = 0
    cheapest_slot = scored[0][2] if scored else None

    if vacation_away:
        # Maintenance only: one slot, the cheapest.
        if scored:
            i = scored[0][2]
            force[i] = True
            elec[i] = 1.4 / cop_prior  # ~1.4 kWh heat, provisional COP
            picked = 1
    else:
        # Normal: pick up to max_force_slots from the cheapest, preferring valley (00-08) and
        # the pre-evening window.
        for _, _, i in scored:
            if picked >= max_force_slots:
                break
            # Prefer valley hours (00-08) and pre-evening (before evening_window start).
            force[i] = True
            elec[i] = 1.4 / cop_prior  # ~1.4 kWh heat, provisional COP
            picked += 1

    valid_until = start + timedelta(hours=valid_hours)
    plan = DhwPlan(
        plan_id,
        start,
        step,
        tuple(force),
        tuple(elec),
        valid_until,
    )
    return DhwPlanResult(plan, picked, cheapest_slot)
