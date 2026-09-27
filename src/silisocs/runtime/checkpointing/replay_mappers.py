"""Action-event → replay-action mappers for the built-in replay restore strategy.

Checkpoint *mechanisms* are pluggable via ``sim.checkpoint.restore`` (a
``{built_in|class_path}`` strategy slot) — replay is just one such mechanism.
Rather than bolt a replay-specific method onto every backend, the replay
mechanism keeps a small registry keyed by ``backend_type``: each entry is a plain
function, living next to its backend (``twitter_like/replay.py``), that maps the
backend's logged action vocabulary to the actions that reconstruct it. Backends
stay clean (they implement only ``get_state`` / ``set_state`` for the
authoritative-snapshot path); a backend "supports replay" exactly when its
``backend_type`` has a registered mapper.

Custom backends opt into the built-in replay strategy with
:func:`register_replay_mapper` (mirroring ``register_llm_provider``) — no core
edit and no backend method required. A backend needing bespoke restore logic
that a stateless mapper cannot express writes a custom
``sim.checkpoint.restore.class_path`` strategy instead.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from silisocs.environments.backends.twitter_like.replay import microblog_event_to_replay_action
from silisocs.runtime.types import ActionOutput

# A mapper translates one logged action event ``(label, data)`` into the action
# that replays it, or ``None`` for a non-replayable bookkeeping label.
ReplayEventMapper = Callable[[str, Mapping[str, Any]], ActionOutput | None]


# backend_type -> mapper. Seeded with the built-in backends that support replay;
# extend it with register_replay_mapper.
_REPLAY_MAPPERS: dict[str, ReplayEventMapper] = {
    "twitter_like": microblog_event_to_replay_action,
}


def register_replay_mapper(backend_type: str, mapper: ReplayEventMapper) -> None:
    """Register a replay mapper for ``backend_type`` (idempotent overwrite).

    Call before a resume runs so the built-in ``social_action_event_replay``
    strategy can reconstruct a custom backend from its logged action events.
    """
    key = str(backend_type or "").strip()
    if not key:
        raise ValueError("register_replay_mapper requires a non-empty backend_type.")
    _REPLAY_MAPPERS[key] = mapper


def get_replay_mapper(backend_type: str) -> ReplayEventMapper | None:
    """Return the replay mapper for ``backend_type``, or ``None`` if none is registered."""
    return _REPLAY_MAPPERS.get(str(backend_type or "").strip())
