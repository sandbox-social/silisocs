"""Worker-cap planning for the engine's concurrent action and probe phases.

``sim.max_concurrent_actions`` is the configured ceiling; the adaptive cap tightens
under observed retry pressure and recovers when it subsides.
"""

from __future__ import annotations

from typing import Any

from omegaconf import OmegaConf


def resolve_configured_worker_cap(cfg: Any) -> int | None:
    """Read optional worker cap from config. `null` keeps existing behavior."""
    raw_cap = OmegaConf.select(cfg, "sim.max_concurrent_actions")
    if raw_cap is None:
        return None

    try:
        cap = int(raw_cap)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"sim.max_concurrent_actions must be an integer or null, got: {raw_cap!r}"
        ) from exc

    if cap <= 0:
        raise ValueError(f"sim.max_concurrent_actions must be > 0, got: {cap}")
    return cap


# Sensible default when no configured cap and no prior adaptive history.
# Prevents cold-start overload on local inference servers.
_DEFAULT_COLD_START_CAP = 256


def compute_dynamic_worker_limit(
    requested_workers: int,
    phase_cap: int | None,
    configured_worker_cap: int | None,
) -> tuple[int, int]:
    """Compute dynamic and effective worker caps for the current phase.

    When no prior adaptive cap exists (cold start), applies a conservative
    default to avoid overwhelming backend servers — even when a configured cap
    is present, since the configured cap may still be too high for the backend
    to handle on the very first episode.
    """
    if requested_workers <= 0:
        return 0, 0

    dynamic_cap = requested_workers
    if phase_cap is not None:
        dynamic_cap = min(dynamic_cap, max(1, int(phase_cap)))

    effective_cap = dynamic_cap
    if configured_worker_cap is not None:
        effective_cap = min(effective_cap, configured_worker_cap)
    if phase_cap is None:
        # Cold start: no adaptive history yet.  Apply conservative ceiling
        # regardless of whether a configured cap exists.
        effective_cap = min(effective_cap, _DEFAULT_COLD_START_CAP)

    return dynamic_cap, max(1, effective_cap)


def update_adaptive_worker_cap(
    previous_cap: int | None,
    requested_workers: int,
    calls: int,
    retry_per_call: float,
    failure_ratio: float,
) -> int | None:
    """Update a cross-episode worker cap using observed retry pressure.

    Uses a proportional controller that scales reduction smoothly with
    retry pressure and recovers gradually when pressure subsides.  The goal
    is to converge on the highest throughput the backend can sustain.
    """
    if requested_workers <= 0:
        return previous_cap
    if calls <= 0:
        return previous_cap

    # Absolute floor - must not scale with agent count so that even
    # 1M-agent runs can throttle down to a safe level under heavy load.
    min_cap = 8
    cap = min(previous_cap or requested_workers, requested_workers)

    # --- reduction: proportional to severity ---
    if failure_ratio >= 0.10 or retry_per_call >= 4.0:
        cap = max(min_cap, int(cap * 0.40))
    elif failure_ratio >= 0.05 or retry_per_call >= 2.0:
        cap = max(min_cap, int(cap * 0.55))
    elif retry_per_call >= 1.0:
        cap = max(min_cap, int(cap * 0.70))
    elif retry_per_call >= 0.5:
        cap = max(min_cap, int(cap * 0.85))
    # --- recovery: gentle ramp when pressure is low ---
    elif retry_per_call <= 0.25 and failure_ratio <= 0.01:
        headroom = requested_workers - cap
        if headroom > 0:
            recovery = max(1, int(headroom * 0.15))
            cap = min(requested_workers, cap + recovery)

    return max(1, min(cap, requested_workers))
