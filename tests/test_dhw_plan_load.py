"""Tests for the DHW plan load forecast integration (service/dhw_plan_load.py)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from battery_optimizer.service.dhw_plan_load import DhwPlan, apply_dhw_plan, dhw_residual_history
from battery_optimizer.service.history import LoadForecast, LoadHistory

CET = timezone(timedelta(hours=1))


def _forecast(n: int = 96) -> LoadForecast:
    starts = tuple(
        datetime(2026, 12, 29, 0, 0, tzinfo=CET) + timedelta(minutes=15) * i for i in range(n)
    )
    return LoadForecast(
        starts=starts,
        load_kwh=tuple(1.0 for _ in range(n)),
        meta={},
    )


def _history(n: int = 96) -> LoadHistory:
    from datetime import date

    starts = tuple(
        datetime(2026, 12, 29, 0, 0, tzinfo=CET) + timedelta(minutes=15) * i for i in range(n)
    )
    return LoadHistory(
        starts=starts,
        load_kwh=np.full(n, 1.0),
        usable=np.ones(n, dtype=bool),
        cutoff=datetime(2026, 12, 29, 0, 0, tzinfo=CET),
        cutoff_day=date(2026, 12, 29),
        window_days=28,
        basis="branch_meter",
        fetched_at=datetime(2026, 12, 29, 0, 0, tzinfo=CET),
        heat_pump_kwh=None,
    )


def _dhw_plan(n: int = 96) -> DhwPlan:
    start = datetime(2026, 12, 29, 0, 0, tzinfo=CET)
    elec = [None] * n
    elec[0] = 0.5  # 0.5 kWh in slot 0
    elec[4] = 0.5  # 0.5 kWh in slot 4 (01:00)
    return DhwPlan(
        plan_id="dhw-test",
        start=start,
        step=timedelta(minutes=15),
        elec_kwh=tuple(elec),
        valid_until=start + timedelta(hours=24),
    )


class TestApplyDhwPlan:
    def test_adds_planned_dhw_to_forecast(self) -> None:
        base = _forecast()
        plan = _dhw_plan()
        result = apply_dhw_plan(base, plan)
        # Slot 0: 1.0 + 0.5 = 1.5
        assert result.load_kwh[0] == pytest.approx(1.5)
        # Slot 4: 1.0 + 0.5 = 1.5
        assert result.load_kwh[4] == pytest.approx(1.5)
        # Other slots unchanged.
        assert result.load_kwh[1] == pytest.approx(1.0)

    def test_no_plan_returns_base(self) -> None:
        base = _forecast()
        result = apply_dhw_plan(base, None, reason="disabled")
        assert result.load_kwh == base.load_kwh
        assert result.meta["dhw_plan"]["reason"] == "disabled"

    def test_plan_record_has_source(self) -> None:
        base = _forecast()
        plan = _dhw_plan()
        result = apply_dhw_plan(base, plan)
        assert result.meta["dhw_plan"]["source"] == "lf0_plus_dhw_plan"
        assert result.meta["dhw_plan"]["slots_covered"] == 2


class TestDhwResidualHistory:
    def test_removes_dhw_when_enabled(self) -> None:
        hist = _history()
        dhw = np.zeros(96)
        dhw[0] = 0.3
        result = dhw_residual_history(hist, dhw_kwh=dhw, enabled=True)
        assert result is not None
        # Slot 0: 1.0 - 0.3 = 0.7
        assert result.load_kwh[0] == pytest.approx(0.7)
        # Slot 1 unchanged.
        assert result.load_kwh[1] == pytest.approx(1.0)

    def test_unchanged_when_disabled(self) -> None:
        hist = _history()
        dhw = np.zeros(96)
        dhw[0] = 0.3
        result = dhw_residual_history(hist, dhw_kwh=dhw, enabled=False)
        assert result is hist  # Same object, unchanged.

    def test_no_dhw_data_returns_history(self) -> None:
        hist = _history()
        result = dhw_residual_history(hist, dhw_kwh=None, enabled=True)
        assert result is hist
