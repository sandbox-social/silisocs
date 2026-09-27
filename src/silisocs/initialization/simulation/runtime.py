"""Simulation initialization phase implementations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

from silisocs.agents.base_agent import Agent
from silisocs.environments.backends.social.app import backend_post_call
from silisocs.exceptions import ConfigurationError
from silisocs.initialization.context import InitializationContext
from silisocs.initialization.simulation.seed_posts import (
    SeedPostProvider,
    build_seed_post_provider,
)
from silisocs.runtime.class_loading import (
    instantiate_with_supported_kwargs as _instantiate_with_supported_kwargs,
)
from silisocs.runtime.class_loading import (
    load_class as _load_class,
)
from silisocs.runtime.class_loading import slot_parts
from silisocs.runtime.language_models import LanguageModel
from silisocs.runtime.types import ActionOutput


class SimulationInitializer:
    """Base class for engine-owned simulation initialization."""

    # Params this initializer no longer takes, each mapped to its migration hint.
    # ``build_simulation_initializer`` refuses them with that hint instead of the
    # generic "unsupported param" error.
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
    overriding that action's defaults.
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
    ) -> None:
        self.seed_post_provider = seed_post_provider or build_seed_post_provider(provider)
        self.post_args = dict(post_args or {})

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
        seed_posts = self.seed_post_provider.get_seed_posts(agents=agents, context=context)
        for agent in agents:
            post_text = str(seed_posts.get(agent.name, "") or "").strip()
            if not post_text:
                continue
            game_master = _owning_game_master(agent.name, game_masters, context)
            call = backend_post_call(
                game_master.backend, agent.name, post_text, self.post_args, requester="seed posts"
            )
            game_master.resolve_action(agent.name, ActionOutput.from_tool_calls([call]))


def build_simulation_initializer(
    slot_cfg: Mapping[str, Any] | None = None,
) -> SimulationInitializer:
    """Build a simulation initializer from ``sim.initialization.simulation`` config."""
    built_in, class_path, params = slot_parts(slot_cfg or {})
    if class_path:
        cls = _load_class(class_path)
    else:
        built_in = built_in or "none"
        built_ins: dict[str, type[SimulationInitializer]] = {
            "none": NoOpSimulationInitializer,
            "disabled": NoOpSimulationInitializer,
            "seed_posts": SeedPostsSimulationInitializer,
        }
        if built_in not in built_ins:
            options = ", ".join(sorted(built_ins))
            raise ValueError(
                f"Unknown sim.initialization.simulation built_in '{built_in}'. Available: {options}"
            )
        cls = built_ins[built_in]
    _reject_retired_params(cls, params)
    initializer = _instantiate_with_supported_kwargs(
        cls, params, config_path="sim.initialization.simulation.params"
    )
    if not isinstance(initializer, SimulationInitializer):
        raise TypeError(
            "Simulation initializer must subclass "
            "silisocs.initialization.simulation.runtime.SimulationInitializer"
        )
    return initializer


def _reject_retired_params(cls: type[Any], params: Mapping[str, Any]) -> None:
    retired = dict(getattr(cls, "retired_params", {}) or {})
    hits = sorted(set(params) & set(retired))
    if hits:
        raise ConfigurationError(
            f"sim.initialization.simulation.params.{hits[0]} was removed: {retired[hits[0]]}."
        )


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
