"""Social-media GM initializer: accounts, the follow graph, and backend social state."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any, ClassVar

from silisocs.agents.base_agent import Agent
from silisocs.environments.backends.social.app import SocialBackendApp
from silisocs.environments.backends.social.network import generate_follow_network
from silisocs.environments.gm.components.initialize import (
    GameMasterInitializer,
    InitializationContext,
    backend_for_context,
)


class SocialMediaGameMasterInitializer(GameMasterInitializer):
    """Create the run's users, generate their follow graph, and hand both to the backend.

    ``graph`` is the backend-facing graph config (``network_type``,
    ``fully_connected_targets``, subreddits, ...); the follow network is generated
    here and passed to the backend's ``setup_social_state``.
    """

    required_backend: ClassVar[type | None] = SocialBackendApp

    def __init__(self, *, graph: Mapping[str, Any] | None = None) -> None:
        self.graph = dict(graph or {})

    def initialize(
        self,
        *,
        agents: Sequence[Agent],
        gm_context: Any,
        context: InitializationContext,
    ) -> None:
        backend = backend_for_context(gm_context)
        agent_names = [agent.name for agent in agents]
        sim_roles = dict(context.sim_roles or {})
        self._validate_hub_roles(sim_roles, context.declared_sim_roles)
        backend.setup_social_state(
            agent_names=agent_names,
            sim_roles=sim_roles,
            graph_config=dict(self.graph),
            following_graph=generate_follow_network(agent_names, sim_roles, self.graph),
            agent_bios=dict(context.agent_bios or {}),
        )

    def _validate_hub_roles(
        self, sim_roles: Mapping[str, str], declared_roles: Collection[str] = ()
    ) -> None:
        """Reject a ``fully_connected_targets`` role the run neither carries nor declares.

        The follow-graph generator matches targets against agent sim roles, so an
        unknown one (typically the persona CLASS name where ``sim_role_name``
        differs) would silently produce a graph with no hubs. A declared role with
        no agents (a ``count: 0`` ablation arm) is fine: it simply has no hubs.
        """
        targets = self.graph.get("fully_connected_targets") or []
        if not isinstance(targets, (list, tuple)):
            raise ValueError(
                "social_media initializer: graph.fully_connected_targets must be a list "
                f"of sim roles, got {type(targets).__name__}."
            )
        roles = {str(role) for role in (*sim_roles.values(), *declared_roles) if role}
        unknown = sorted({str(role) for role in targets} - roles)
        if unknown:
            raise ValueError(
                f"social_media initializer: graph.fully_connected_targets references unknown "
                f"sim role(s) {unknown}; roles in this run are {sorted(roles)} (a persona "
                "class's `sim_role_name`, defaulting to the class name)."
            )
