"""Checkpoint save policy."""

from collections.abc import Sequence
from typing import Any

# v6: per-object identity reconciliation, flow-scheduling fingerprint,
# recsys config in backend state, explicit backend checkpoint capability.
# v7: GM spec params persist backend_config.output_dir (was output_rootname);
# a v6 checkpoint restored here would rebuild its backend against an empty
# output dir and write logs/db relative to the CWD, so it must refuse loudly.
# v8: runtime_metadata.rng_state is plain JSON (was a pickled ``rng_state_b64``,
# which unpickling a shared checkpoint would execute).
CHECKPOINT_SCHEMA_VERSION = 8
# Versions restore still loads. A v7 checkpoint differs only in its RNG state, which
# is never unpickled: its Python RNG restore is skipped with a warning.
SUPPORTED_CHECKPOINT_SCHEMA_VERSIONS = frozenset({7, CHECKPOINT_SCHEMA_VERSION})


def checkpoint_schedule(checkpoint_cfg: Any | None) -> tuple[int | None, frozenset[int]]:
    """Return the validated ``(every_n_steps, explicit_steps)`` save schedule.

    A malformed value raises instead of silently meaning "never checkpoint".
    """
    if checkpoint_cfg is None:
        return None, frozenset()
    every_n = getattr(checkpoint_cfg, "every_n_steps", None)
    explicit = getattr(checkpoint_cfg, "explicit_steps", None) or []
    if every_n is not None and (not _is_int(every_n) or every_n <= 0):
        raise ValueError(
            f"sim.checkpoint.every_n_steps must be a positive integer or null; got {every_n!r}."
        )
    if (
        not isinstance(explicit, Sequence)
        or isinstance(explicit, str)
        or not all(_is_int(step) for step in explicit)
    ):
        raise ValueError(
            f"sim.checkpoint.explicit_steps must be a list of integers; got {explicit!r}."
        )
    return every_n, frozenset(explicit)


def should_save_checkpoint(step: int, checkpoint_cfg: Any | None = None) -> bool:
    """Return whether runtime config requests a checkpoint at this step."""
    every_n, explicit_steps = checkpoint_schedule(checkpoint_cfg)
    return step in explicit_steps or (every_n is not None and step % every_n == 0)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)
