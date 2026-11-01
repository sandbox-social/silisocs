"""Simulation initialization phase implementations."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, ClassVar, cast

from silisocs.agents.base_agent import Agent
from silisocs.environments.gm.backend_set import posting_backend
from silisocs.initialization.context import InitializationContext
from silisocs.initialization.simulation.seed_posts import (
    SeedPostProvider,
    build_seed_post_provider,
)
from silisocs.runtime.class_loading import build_slot, call_capability
from silisocs.runtime.language_models import LanguageModel
from silisocs.runtime.types import ActionOutput, ToolCall, require_committed


class SimulationInitializer:
    """Base class for engine-owned simulation initialization."""

    # Params this initializer no longer takes, each mapped to its migration hint.
    # ``build_slot`` refuses them with that hint instead of the generic
    # "unsupported param" error.
    retired_params: ClassVar[Mapping[str, str]] = {}

    def initialize(
        self,
        *,
        agents: Sequence[Agent],
        game_masters: Sequence[Any],
        model: LanguageModel,
        context: InitializationContext,
    ) -> None:
        """Initialize application-level simulation content."""
        del agents, game_masters, model, context


class NoOpSimulationInitializer(SimulationInitializer):
    """Simulation initializer that intentionally does nothing."""


class SeedPostsSimulationInitializer(SimulationInitializer):
    """Post each agent's seed text through the game master that owns its flow.

    ``provider`` is the slot choosing where the text comes from; the post itself is
    the owning backend's declared post action (``post_action``), with ``post_args``
    overriding that action's defaults. On a game master with several backends, the
    post goes to the one named ``backend`` (needed when more than one takes posts).
    """

    retired_params: ClassVar[Mapping[str, str]] = {
        "type": "the seed-post provider is a slot now: write "
        "params.provider: {built_in: <type>, params: {...}}",
        "params": "the seed-post provider is a slot now: move its params under "
        "params.provider.params",
        "action_mappings": "seed posts use the backend's declared post action (the "
        "SocialBackendApp.post_action capability); params.post_args overrides that "
        "action's arguments",
        "default_subreddit": "backend-specific post arguments go in params.post_args: "
        "{<argument>: <value>} (unset = the backend's own default)",
    }

    def __init__(
        self,
        *,
        seed_post_provider: SeedPostProvider | None = None,
        provider: Mapping[str, Any] | None = None,
        post_args: Mapping[str, Any] | None = None,
        backend: str | None = None,
    ) -> None:
        self.seed_post_provider = seed_post_provider or build_seed_post_provider(provider)
        self.post_args = dict(post_args or {})
        self.backend = backend

    def initialize(
        self,
        *,
        agents: Sequence[Agent],
        game_masters: Sequence[Any],
        model: LanguageModel,
        context: InitializationContext,
    ) -> None:
        del model
        if not game_masters:
            raise ValueError("Seed-post simulation initialization requires at least one GM.")
        posts = {}
        for agent in agents:
            # An agent whose flow may not post (a moderator, say) has no seed post.
            if (poster := self._poster(agent.name, game_masters, context)) is not None:
                posts[agent.name] = poster
        posters = [agent for agent in agents if agent.name in posts]
        seed_posts = self.seed_post_provider.get_seed_posts(agents=posters, context=context)
        for agent in posters:
            post_text = str(seed_posts.get(agent.name, "") or "").strip()
            if not post_text:
                continue
            game_master, post = posts[agent.name]
            report = game_master.resolve_action(
                agent.name, ActionOutput.from_tool_calls([post(post_text)])
            )
            require_committed(report, what=f"Seed post for {agent.name!r}")

    def _poster(
        self, agent_name: str, game_masters: Sequence[Any], context: InitializationContext
    ) -> tuple[Any, Callable[[str], ToolCall]] | None:
        """The game master posting ``agent_name``'s seed post, and how text becomes the call.

        ``None`` when the resolve component serving the agent's flow forbids posting.
        """
        game_master = _owning_game_master(agent_name, game_masters, context)
        backend, qualify = posting_backend(game_master, self.backend)

        def post(text: str) -> ToolCall:
            call = call_capability(
                backend,
                "post_action",
                agent_name,
                text,
                kwargs=self.post_args,
                requester="seed posts",
                hint="Seed posts need a backend that can take a post.",
            )
            return cast(ToolCall, qualify(call))

        allowed = getattr(game_master, "action_allowed", None)
        if callable(allowed) and not allowed(agent_name, post("").name):
            return None
        return game_master, post


def build_simulation_initializer(
    slot_cfg: Mapping[str, Any] | None = None,
) -> SimulationInitializer:
    """Build a simulation initializer from ``sim.initialization.simulation`` config."""
    initializer: SimulationInitializer = build_slot(
        slot_cfg,
        built_ins={
            "none": NoOpSimulationInitializer,
            "seed_posts": SeedPostsSimulationInitializer,
        },
        aliases={"disabled": "none"},
        default="none",
        base=SimulationInitializer,
        config_path="sim.initialization.simulation",
    )
    return initializer


def _owning_game_master(
    agent_name: str,
    game_masters: Sequence[Any],
    context: InitializationContext,
) -> Any:
    """Return the first game master whose flow chain covers the agent's flow.

    A single-GM run posts through its one GM; with several, an agent whose flow no
    GM owns has no place to post, which is a config error rather than a guess.
    """
    flow = str(context.agent_flow_tags.get(agent_name, "default") or "default")
    for game_master in game_masters:
        if flow in {str(item) for item in getattr(game_master, "owned_flows", ())}:
            return game_master
    if len(game_masters) == 1:
        return game_masters[0]
    names = [str(getattr(gm, "name", "?")) for gm in game_masters]
    raise ValueError(
        f"Seed posts: no game master owns flow '{flow}' of agent {agent_name!r} "
        f"(game masters: {names}); map the flow to a GM in "
        "env.gm_orchestration.flow_bindings.flow_to_gms."
    )
