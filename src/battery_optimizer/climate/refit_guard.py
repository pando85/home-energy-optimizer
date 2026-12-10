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

The bounds have no way out on their own: after the first vacation the plant ran colder than any
window the kept parameters had seen and every candidate failed them for a week while the 24 h
prediction stayed 1.2 K warm.  With ``holdout_days`` the job then runs a **held-out check**
(:func:`battery_optimizer.climate.shadow.holdout_check`, ADR-0010 amendment 2026-12-10): the last
``holdout_days`` valid window days are refitted without, and a rejected candidate is accepted when
that fit predicts them at least ``min_holdout_gain`` better than the kept parameters (pooled
open-loop RMSE, at least ``min_holdout_origins`` origins).  A move along the flat valley does not
predict unseen days better; a real change of the plant does.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

__all__ = ["RefitGuard", "check", "holdout_passes"]


@dataclass(frozen=True)
class RefitGuard:
    """``climate_shadow.refit_guard`` of the service config."""

    enabled: bool = True
    #: Largest change from the last accepted refit, as a fraction of its magnitude.
    max_change: float = 0.5
    #: Largest distance from the season prior, as a fraction of the prior's magnitude.
    max_prior_deviation: float = 1.0
    #: Days of the held-out check of a rejected candidate (0: none, the rejection stands).
    holdout_days: int = 7
    #: Smallest relative RMSE gain over the kept parameters on the held-out days.
    min_holdout_gain: float = 0.2
    #: Fewest scored origins on the held-out days for the check to count.
    min_holdout_origins: int = 48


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


def holdout_passes(guard: RefitGuard, result: Mapping[str, object]) -> bool:
    """Whether the held-out check *result* (:func:`.shadow.holdout_check`) overrides the bounds."""
    gain, origins = result.get("gain"), result.get("origins")
    if not isinstance(gain, float | int) or not isinstance(origins, int):
        return False
    return origins >= guard.min_holdout_origins and gain >= guard.min_holdout_gain
