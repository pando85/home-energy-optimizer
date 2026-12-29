"""Tests for the DHW planner (climate/dhw.py)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from battery_optimizer.climate.dhw import plan_dhw

CET = timezone(timedelta(hours=1))


def _prices_cheap_valley(n: int = 96) -> list[float]:
    """96 slots (24 h): cheap 00-08, expensive 08-24."""
    prices = []
    for i in range(n):
        hour = i // 4
        prices.append(0.05 if hour < 8 else 0.20)
    return prices


def _temps_warm(n: int = 96) -> list[float]:
    return [10.0] * n


class TestPlanDhw:
    def test_picks_cheapest_slots(self) -> None:
        prices = _prices_cheap_valley()
        temps = _temps_warm()
        start = datetime(2026, 12, 29, 0, 0, tzinfo=CET)
        result = plan_dhw(prices, temps, start, timedelta(minutes=15))
        assert result.n_force_slots > 0
        assert result.n_force_slots <= 4
        # All forced slots should be in the valley (00-08).
        for i, force in enumerate(result.plan.force_slots):
            if force:
                hour = i // 4
                assert hour < 8, f"slot {i} (hour {hour}) forced but not in valley"

    def test_respects_max_force_slots(self) -> None:
        prices = _prices_cheap_valley()
        temps = _temps_warm()
        start = datetime(2026, 12, 29, 0, 0, tzinfo=CET)
        result = plan_dhw(prices, temps, start, timedelta(minutes=15), max_force_slots=2)
        assert result.n_force_slots == 2

    def test_vacation_away_picks_one_slot(self) -> None:
        prices = _prices_cheap_valley()
        temps = _temps_warm()
        start = datetime(2026, 12, 29, 0, 0, tzinfo=CET)
        result = plan_dhw(prices, temps, start, timedelta(minutes=15), vacation_away=True)
        assert result.n_force_slots == 1
        # The cheapest slot (hour 0).
        assert result.plan.force_slots[0] is True

    def test_empty_data(self) -> None:
        start = datetime(2026, 12, 29, 0, 0, tzinfo=CET)
        result = plan_dhw([], [], start, timedelta(minutes=15))
        assert result.n_force_slots == 0
        assert result.reason == "no_data"

    def test_mismatched_lengths(self) -> None:
        start = datetime(2026, 12, 29, 0, 0, tzinfo=CET)
        result = plan_dhw([0.1], [0.1, 0.2], start, timedelta(minutes=15))
        assert result.n_force_slots == 0
        assert result.reason == "no_data"

    def test_plan_at_returns_correct_slot(self) -> None:
        prices = _prices_cheap_valley()
        temps = _temps_warm()
        start = datetime(2026, 12, 29, 0, 0, tzinfo=CET)
        result = plan_dhw(prices, temps, start, timedelta(minutes=15))
        # Slot 0 should be forced (cheapest).
        force, elec = result.plan.at(start)
        assert force is True
        assert elec is not None and elec > 0
        # Outside the plan.
        outside = start - timedelta(hours=1)
        force, elec = result.plan.at(outside)
        assert force is False
        assert elec is None

    def test_evening_window_default(self) -> None:
        prices = _prices_cheap_valley()
        temps = _temps_warm()
        start = datetime(2026, 12, 29, 0, 0, tzinfo=CET)
        result = plan_dhw(prices, temps, start, timedelta(minutes=15), evening_window=(18, 22))
        # Should still work with default window.
        assert result.n_force_slots > 0
