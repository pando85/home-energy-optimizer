"""Plausibility bounds of the weekly ``ua``/``q0`` re-estimation (ADR-0010, refit guard).

The two-state model's ``ua`` and ``q0`` trade off along a nearly flat valley: on the first
vacation's 20 clean days a 4.6 % better air RMSE moved ``ua`` by +73 % and ``q0`` by +136 % (a
window of mild days that also holds the day the optimizer took over heating).  A fit that far from
what the model has held, or from the season prior, is a poorly identified window, not a new
plant: the last accepted parameters stay and the rejection is recorded.

Two checks per re-estimated parameter, both on the candidate against reference values:

* **Change from the last accepted refit** (the prior while there is none): at most ``max_change``
  of ``max(|last|, 0.5 |prior|)`` (the floor keeps a parameter near zero from making any change
  look large).
* **Distance from the prior**: at most ``max_prior_deviation`` of ``|prior|``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

__all__ = ["RefitGuard", "check"]


@dataclass(frozen=True)
class RefitGuard:
    """``climate_shadow.refit_guard`` of the service config."""

    enabled: bool = True
    #: Largest change from the last accepted refit, as a fraction of its magnitude.
    max_change: float = 0.5
    #: Largest distance from the season prior, as a fraction of the prior's magnitude.
    max_prior_deviation: float = 1.0


def check(
    guard: RefitGuard,
    names: Sequence[str],
    candidate: Mapping[str, float],
    last: Mapping[str, float] | None,
    prior: Mapping[str, float],
) -> list[str]:
    """Why *candidate* is not plausible (empty: it is).  *last* is ``None`` before any refit."""
    if not guard.enabled:
        return []
    reasons: list[str] = []
    for name in names:
        new, base = float(candidate[name]), float(prior[name])
        floor = max(0.5 * abs(base), 1e-9)
        ref = base if last is None else float(last.get(name, base))
        scale = max(abs(ref), floor)
        change = (new - ref) / scale
        if abs(change) > guard.max_change:
            reasons.append(
                f"{name} {new:.4g} is {change:+.0%} from the "
                f"{'last refit' if last is not None else 'prior'} {ref:.4g} "
                f"(limit {guard.max_change:.0%})"
            )
        dev = (new - base) / max(abs(base), 1e-9)
        if abs(dev) > guard.max_prior_deviation:
            reasons.append(
                f"{name} {new:.4g} is {dev:+.0%} from the prior {base:.4g} "
                f"(limit {guard.max_prior_deviation:.0%})"
            )
    return reasons
