"""Game-master initialize components: the base, its startup context, and generic built-ins.

A GM's ``initialize`` slot sets up its backend before the first step. The base and the
domain-neutral built-ins live here, beside the other component roles; a domain's own
initializer lives with that domain (the social one is
``gm/components/social_media/initialize.py``).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from typing import Any

from silisocs.agents.base_agent import Agent
from silisocs.environments.gm.components.base import InitializeComponent


@dataclasses.dataclass(frozen=True)
class InitializationContext:
    """Inputs available during engine startup initialization.

    Defined at the lowest layer that consumes it (GM initialize components), so the
    agent / GM / simulation initializers above all share one type. Re-exported from
    ``silisocs.initialization.context``.
    """

    # Run-wide shared memories (``agents.shared_memories`` / persona defaults).
    shared_memories: tuple[str, ...] = ()
    # Each agent's own shared memories: the run-wide ones plus its class's
    # ``shared_memories`` (class-scoped, never leaked to other classes).
    player_shared_memories: Mapping[str, tuple[str, ...]] = dataclasses.field(default_factory=dict)
    player_specific_memories: Mapping[str, tuple[str, ...]] = dataclasses.field(
        default_factory=dict
    )
    player_specific_context: Mapping[str, str] = dataclasses.field(default_factory=dict)
    sim_roles: Mapping[str, str] = dataclasses.field(default_factory=dict)
    # Every sim role the config declares, including classes that build no agent
    # (``count: 0`` in an ablation arm), so a role check can tell "absent from this
    # run" from "misspelled".
    declared_sim_roles: frozenset[str] = frozenset()
    agent_flow_tags: Mapping[str, str] = dataclasses.field(default_factory=dict)
    agent_bios: Mapping[str, str] = dataclasses.field(default_factory=dict)
    checkpoint: Mapping[str, Any] = dataclasses.field(default_factory=dict)

    def shared_memories_for(self, agent_name: str) -> tuple[str, ...]:
        """One agent's shared memories (run-wide plus its class's)."""
        return tuple(self.player_shared_memories.get(agent_name, self.shared_memories))


class GameMasterInitializer(InitializeComponent):
    """Initialize component owned by one native game master."""

    def initialize(
        self,
        *,
        agents: Sequence[Agent],
        gm_context: Any,
        context: InitializationContext,
    ) -> None:
        """Initialize backend/environment state for one game master."""
        del agents, gm_context, context


class NoOpGameMasterInitializer(GameMasterInitializer):
    """GM initializer that intentionally does nothing."""


class AppInitializeGameMasterInitializer(GameMasterInitializer):
    """Initialize a backend app through its public ``initialize`` hook."""

    def initialize(
        self,
        *,
        agents: Sequence[Agent],
        gm_context: Any,
        context: InitializationContext,
    ) -> None:
        backend = backend_for_context(gm_context)
        initializer = getattr(backend, "initialize", None)
        if not callable(initializer):
            raise TypeError(f"Backend {backend!r} has no initialize(...) method.")
        initializer(
            agent_names=[agent.name for agent in agents],
            sim_roles=dict(context.sim_roles or {}),
        )


def backend_for_context(gm_context: Any) -> Any:
    """Return the backend of the GM an initializer runs for (raises if it has none)."""
    backend = getattr(gm_context, "backend", None)
    if backend is None:
        raise TypeError(f"Game master context {gm_context!r} has no backend.")
    return backend
