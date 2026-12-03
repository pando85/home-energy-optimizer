"""Freshness of the heat pump's telemetry for the live climate decision.  Read-only.

The heat-pump bridge (GoHeishaMon on the unit's CZ-TAW1B module) froze for about 68 h from
2026-11-26: it published nothing while Home Assistant kept the last values, and the optimizer
planned on them (outdoor frozen at 5 degC, heat frozen at 0).  Availability says nothing about
that; the age of the values does.

**Rule.**  The age of the telemetry at an instant is the instant minus the newest Home Assistant
``last_updated`` among :attr:`TelemetryRule.entities` (Prometheus
``hass_last_updated_time_seconds``, the sample in effect at that instant).  A slot is **stale** when
the age at its end exceeds ``max_age_minutes``; every column of a heat-pump signal (an entity of the
unit, :data:`HEAT_PUMP_PREFIXES`) is then unknown in the decision's data, exactly like a slot with
no samples: the observer bridges at most an hour of unknown heat and restarts after a longer gap.

The entity set must hold sensors that change while the bridge is alive, whatever the unit does.
HA stamps ``last_updated`` only when a value changes, so the water-circuit temperatures, the flow
and the outdoor sensor go 30 min to 2.4 h without an update while the unit idles (their freshest
was older than 30 min in 281 runs from 2026-09-15 to the outage, all healthy).  The bridge's
power topics are re-stamped about every 5 min even at 0 W: with them in the set the freshest age
never exceeded 12.2 min outside the outage (2026-09-15 to 2026-12-03, one-minute steps) and crossed
30 min at 2026-11-26 09:00Z, half an hour after the bridge's last publication.  A Home Assistant
restart re-stamps every entity: it can hide staleness for ``max_age_minutes``, never create it.

Applied to the decision's inputs only (like the room spike guard): scoring, the weekly refit and
the day records read the data as measured.  Nothing here does I/O.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from battery_optimizer.features import RawSeries, Signal

__all__ = [
    "DEFAULT_ENTITIES",
    "HEAT_PUMP_PREFIXES",
    "METRIC",
    "TelemetryRule",
    "mask_table",
    "slot_age_s",
    "source_key",
    "sources",
    "stale",
    "summary",
]

#: Home Assistant's Prometheus exporter: the entity's ``last_updated`` as a Unix time.
METRIC = "hass_last_updated_time_seconds"
#: Entities of the heat pump (its bridge): their signals are unknown in a stale slot.
HEAT_PUMP_PREFIXES = ("sensor.aquarea_", "binary_sensor.aquarea_", "switch.aquarea_")
#: The water circuit (as the homelab alert) plus the bridge's power topics, which are re-stamped
#: every few minutes while the bridge runs, even when the unit is idle.
DEFAULT_ENTITIES: tuple[str, ...] = (
    "sensor.aquarea_outlet_temperature",
    "sensor.aquarea_inlet_temperature",
    "sensor.aquarea_pump_flow",
    "sensor.aquarea_outside_ambient_temperature",
    "sensor.aquarea_heat_power_consumed",
    "sensor.aquarea_heat_power_produced",
    "sensor.aquarea_dhw_power_consumed",
)
_KEY_PREFIX = "hp_last_updated:"


@dataclass(frozen=True)
class TelemetryRule:
    """``climate_shadow.heat_pump_telemetry`` of the service config."""

    enabled: bool = True
    max_age_minutes: int = 30
    entities: tuple[str, ...] = field(default=DEFAULT_ENTITIES)

    @property
    def max_age_s(self) -> float:
        return 60.0 * self.max_age_minutes


def source_key(entity: str) -> str:
    """Key of an entity's ``last_updated`` series in the raw samples."""
    return f"{_KEY_PREFIX}{entity}"


def sources(rule: TelemetryRule) -> dict[str, tuple[str, str]]:
    """``source key -> (entity, metric)`` of the series the job fetches (none when disabled)."""
    if not rule.enabled:
        return {}
    return {source_key(e): (e, METRIC) for e in rule.entities}


def slot_age_s(
    series: Mapping[str, RawSeries], rule: TelemetryRule, edges_us: np.ndarray
) -> np.ndarray:
    """``(n_slots,)`` age of the telemetry at every slot's end, in seconds: the end minus the
    newest ``last_updated`` in effect there among the rule's entities; ``NaN`` where no entity has
    a sample at or before the end (nothing known, so nothing is called stale)."""
    ends = np.asarray(edges_us, dtype=np.int64)[1:]
    newest = np.full(ends.size, np.nan)
    for entity in rule.entities:
        raw = series.get(source_key(entity))
        if raw is None or raw.t_us.size == 0:
            continue
        i = np.searchsorted(raw.t_us, ends, side="right") - 1
        value = np.where(i >= 0, np.asarray(raw.values, float)[np.maximum(i, 0)], np.nan)
        newest = np.fmax(newest, value)
    return ends / 1e6 - newest


def stale(age_s: np.ndarray, rule: TelemetryRule) -> np.ndarray:
    """Slots whose telemetry is older than the rule's limit (unknown age is not stale)."""
    age = np.asarray(age_s, float)
    with np.errstate(invalid="ignore"):
        return np.isfinite(age) & (age > rule.max_age_s)


def _is_heat_pump(entity: str) -> bool:
    return entity.startswith(HEAT_PUMP_PREFIXES)


def mask_table(table: pa.Table, mask: np.ndarray, signals: Sequence[Signal]) -> pa.Table:
    """*table* with every column of a heat-pump signal null in the slots of *mask*."""
    flags = pa.array(np.asarray(mask, dtype=bool))
    if not flags.to_numpy(zero_copy_only=False).any():
        return table
    for sig in signals:
        if not _is_heat_pump(sig.entity):
            continue
        for col in sig.columns():
            i = table.schema.get_field_index(col)
            if i < 0:
                continue
            column = table.column(i)
            nulled = pc.if_else(flags, pa.scalar(None, column.type), column)
            table = table.set_column(i, table.schema.field(i), nulled)
    return table


def summary(age_s: np.ndarray, t0: int, rule: TelemetryRule, window: int) -> dict[str, Any]:
    """The decision record's ``inputs.heat_pump_telemetry``: the age at the decision (the end of
    the slot before *t0*), whether that is stale, and the stale slots of the *window* before it."""
    age = float(age_s[t0 - 1]) if 0 < t0 <= len(age_s) else float("nan")
    flags = stale(age_s[max(0, t0 - window) : t0], rule)
    return {
        "age_s": round(age, 1) if np.isfinite(age) else None,
        "max_age_s": rule.max_age_s,
        "stale": bool(np.isfinite(age) and age > rule.max_age_s),
        "stale_slots": int(flags.sum()),
    }
