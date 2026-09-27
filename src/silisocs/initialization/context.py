"""Shared startup context for engine-owned initialization phases."""

from __future__ import annotations

import dataclasses

# Defined beside the GM initialize components (its lowest consumer); re-exported here.
from silisocs.environments.gm.components.initialize import InitializationContext

__all__ = ["AgentInitializationContext", "InitializationContext"]


@dataclasses.dataclass(frozen=True)
class AgentInitializationContext:
    """Typed payload passed to one agent's ``initialize`` method."""

    agent_name: str
    memories: tuple[str, ...] = ()
    shared_memories: tuple[str, ...] = ()
    specific_memories: tuple[str, ...] = ()
    player_context: str = ""
    sim_role: str = ""
    flow_tag: str = "default"
    bio: str = ""
