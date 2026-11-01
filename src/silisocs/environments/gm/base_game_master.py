"""Native game-master base interfaces."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import Any

from silisocs.runtime.types import ActionOutput, ActionSpec


class BaseGameMaster(ABC):
    """Abstract native game-master surface used by runtime engines."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Return this game master's stable runtime name."""

    @abstractmethod
    def initialize(self, *, agents: Sequence[Any], context: Any) -> None:
        """Initialize backend/environment state before the simulation loop."""

    @abstractmethod
    def update(self, *, step: int, agents: Sequence[Any], context: Any | None = None) -> None:
        """Run one pre-turn update for this game master."""

    @abstractmethod
    def acting_agents(self, candidate_agents: Sequence[Any]) -> list[str]:
        """Return selected agent names for this turn."""

    @abstractmethod
    def action_prompt(self, agent_name: str) -> ActionSpec:
        """Return the action prompt for one agent."""

    @abstractmethod
    def make_observation(self, agent_name: str) -> str:
        """Build an observation for one agent."""

    @abstractmethod
    def resolve_action(self, agent_name: str, action: ActionOutput) -> str:
        """Resolve one agent action through the backend."""

    def get_state(self) -> dict[str, Any]:
        """Return serializable game-master state for checkpoints."""
        return {}

    def set_state(self, state: dict[str, Any]) -> None:
        """Restore game-master state from a checkpoint payload."""
        del state


def named_backends(game_master: Any) -> list[tuple[str, str, Any]]:
    """Each backend a game master acts on, as ``(record name, backend type, backend)``.

    Every game master has at least one entry (its backend may be ``None`` in a test
    double).

    The record name is the game master's own name for its single backend, and
    ``<game master>.<backend>`` for each of several backends: one run-record entry per
    backend (its database, event semantics and viewer). Such a game master's rows carry
    the game master's name plus the ``backend`` name, which compose the same key.
    """
    backend = getattr(game_master, "backend", None)
    name = str(getattr(game_master, "name", ""))
    backends = getattr(backend, "backends", None)
    if backends:
        types = getattr(backend, "backend_types", {})
        return [
            (f"{name}.{key}", str(types.get(key, "")), value) for key, value in backends.items()
        ]
    return [(name, str(getattr(game_master, "backend_type", "") or ""), backend)]
