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

Amendment 2026-12-14 (the 12-10 acceptance): the check scored one fit and the job shipped another.
The full-window candidate (``ua`` 0.194, ``q0`` 1.59) was not the tested fit (0.145, 1.10), and on
the next three unseen days the tested fit predicted a third better (pooled RMSE 0.40 K against
0.59 K, the kept parameters 0.70 K).  So:

* ``ship_tested``: an override ships the parameters the check scored, not the full-window fit.
* ``hold_ua_check``: the check also refits the gains with ``ua`` held at the kept value (the
  valley's other way out: the same unseen days explained by free heat alone) and accepts the joint
  ``ua``/``q0`` move only when it beats that fit by ``joint_margin``; otherwise that fit is shipped
  when it beats the kept parameters by ``min_holdout_gain``.
* ``max_override_deviation``: an outer cap no override passes (a fraction of ``|prior|``, 0: none);
  the bounds measure from the last accepted refit, so without it a run of overrides could drift
  without limit.

Amendment 2026-12-17 (a way back): the bounds are symmetric, so parameters an override moved far
out were protected against the fit that undoes it.  The 12-10 model (``q0`` +403 % from the prior,
past the outer cap added after it) stayed on 12-17 although the tested fit (+130 %) predicted the
unseen days 16 % better.  A fit of the check that is **nearer the prior** than the kept parameters
(:func:`returns`) needs only ``return_gain`` (0: off, the same gains as any other fit) in place of
both ``min_holdout_gain`` and ``joint_margin``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

__all__ = ["RefitGuard", "check", "holdout_choice", "override_check", "returns"]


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
    #: An override ships the fit the held-out check scored (``False``: the full-window fit).
    ship_tested: bool = True
    #: The check also scores a fit with ``ua`` held at the kept value (the gains alone).
    hold_ua_check: bool = True
    #: Smallest relative RMSE gain of the joint fit over the ``ua``-held fit to ship the joint fit.
    joint_margin: float = 0.1
    #: Largest distance of an override from the prior, as a fraction of ``|prior|`` (0: no cap).
    max_override_deviation: float = 4.0
    #: Smallest relative RMSE gain, over the kept parameters and over the ``ua``-held fit, of a fit
    #: nearer the prior than the kept parameters (0: no exception).
    return_gain: float = 0.05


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


def returns(
    names: Sequence[str],
    fit: Mapping[str, float],
    kept: Mapping[str, float],
    prior: Mapping[str, float],
) -> bool:
    """Whether *fit* is nearer *prior* than *kept*: no parameter further from it and at least one
    nearer (relative distance, with a tolerance for a parameter held at the kept value)."""
    nearer = False
    for name in names:
        base = float(prior[name])
        scale = max(abs(base), 1e-9)
        new = abs(float(fit[name]) - base) / scale
        old = abs(float(kept[name]) - base) / scale
        if new > old + 1e-9:
            return False
        nearer = nearer or new < old - 1e-9
    return nearer


def holdout_choice(
    guard: RefitGuard,
    result: Mapping[str, object],
    names: Sequence[str] = (),
    kept: Mapping[str, float] | None = None,
    prior: Mapping[str, float] | None = None,
) -> str | None:
    """Which fit of the held-out check *result* (:func:`.shadow.holdout_check`) overrides the
    bounds: ``"joint"`` (the re-estimated parameters together), ``"held_ua"`` (``ua`` held at the
    kept value, the rest refitted) or ``None`` (the rejection stands).

    With *names*, *kept* and *prior*, a fit that :func:`returns` toward the prior needs only
    ``return_gain``."""
    origins = result.get("origins")
    if not isinstance(origins, int) or origins < guard.min_holdout_origins:
        return None

    def gain(r: Mapping[str, object] | None) -> float | None:
        g = None if r is None else r.get("gain")
        return float(g) if isinstance(g, float | int) else None

    def needed(r: Mapping[str, object], usual: float) -> float:
        params = r.get("params")
        if guard.return_gain <= 0 or not names or kept is None or prior is None:
            return usual
        if not isinstance(params, Mapping) or not returns(names, params, kept, prior):
            return usual
        return min(usual, guard.return_gain)

    joint = gain(result)
    held = result.get("held_ua") if guard.hold_ua_check else None
    held = held if isinstance(held, Mapping) else None
    held_gain = gain(held)
    joint_ok = joint is not None and joint >= needed(result, guard.min_holdout_gain)
    if held is None or held_gain is None:  # no alternative fit (off, or it failed)
        return "joint" if joint_ok else None
    over = result.get("gain_over_held_ua")
    if joint_ok and isinstance(over, float | int) and over >= needed(result, guard.joint_margin):
        return "joint"
    return "held_ua" if held_gain >= needed(held, guard.min_holdout_gain) else None


def override_check(
    guard: RefitGuard,
    names: Sequence[str],
    candidate: Mapping[str, float],
    prior: Mapping[str, float],
) -> list[str]:
    """Why the parameters an override would ship are past the outer cap (empty: they are not)."""
    if guard.max_override_deviation <= 0:
        return []
    reasons: list[str] = []
    for name in names:
        new, base = float(candidate[name]), float(prior[name])
        dev = (new - base) / max(abs(base), 1e-9)
        if abs(dev) > guard.max_override_deviation:
            reasons.append(
                f"{name} {new:.4g} is {dev:+.0%} from the prior {base:.4g} "
                f"(held-out override limit {guard.max_override_deviation:.0%})"
            )
    return reasons
