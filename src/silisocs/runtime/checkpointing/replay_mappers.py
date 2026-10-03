"""Action-event → replay-action mappers for the built-in replay restore strategy.

Checkpoint *mechanisms* are pluggable via ``sim.checkpoint.restore`` (a
``{built_in|class_path}`` strategy slot); replay is one such mechanism. A backend
"supports replay" exactly when it has a mapper: a plain function, living next to
the backend, that maps its logged action vocabulary to the actions that redo it.
A backend declares one as its ``replay_mapper`` ClassVar (inherited by subclasses);
:func:`register_replay_mapper` adds one for a ``backend_type`` without touching the
class (mirroring ``register_llm_provider``). A restore that a stateless mapper
cannot express is a custom ``sim.checkpoint.restore.class_path`` strategy instead.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from silisocs.runtime.types import ActionOutput

# A mapper translates one logged action event ``(label, data)`` into the action
# that replays it, or ``None`` for a non-replayable bookkeeping label.
ReplayEventMapper = Callable[[str, Mapping[str, Any]], ActionOutput | None]

# backend_type -> mapper, for backends that do not declare ``replay_mapper``.
_REPLAY_MAPPERS: dict[str, ReplayEventMapper] = {}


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
    """Return the mapper registered for ``backend_type``, or ``None``."""
    return _REPLAY_MAPPERS.get(str(backend_type or "").strip())


def replay_mapper_for(game_master: Any) -> ReplayEventMapper | None:
    """Return the mapper for a GM's backend: a registration wins, else the class's own."""
    registered = get_replay_mapper(str(getattr(game_master, "backend_type", "") or ""))
    if registered is not None:
        return registered
    backend = getattr(game_master, "backend", None)
    declared = getattr(type(backend), "replay_mapper", None)
    return declared if callable(declared) else None
