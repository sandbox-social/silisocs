"""Engine-level game-master initialization phase (calls each GM's own initialize)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from silisocs.agents.base_agent import Agent
from silisocs.environments.gm.components.initialize import (
    AppInitializeGameMasterInitializer,
    GameMasterInitializer,
    NoOpGameMasterInitializer,
)
from silisocs.environments.gm.components.social_media.initialize import (
    SocialMediaGameMasterInitializer,
)
from silisocs.initialization.context import InitializationContext
from silisocs.runtime.class_loading import build_slot

# The GM-owned initializers are GM components and live beside them; re-exported here
# for their historical import path.
__all__ = [
    "AppInitializeGameMasterInitializer",
    "DefaultGameMasterInitializerStrategy",
    "GameMasterInitializer",
    "GameMasterInitializerStrategy",
    "NoOpGameMasterInitializer",
    "NoOpGameMasterInitializerStrategy",
    "SocialMediaGameMasterInitializer",
    "build_game_master_initializer_strategy",
]

_REMOVED_BUILDER = (
    "build_game_master_initializer was removed: a GM initializer is built by the game "
    "master's `initialize` component slot (env.gm.components.initialize; builder: "
    'silisocs.environments.gm.components.factory.build_component("initialize", ...)).'
)


def __getattr__(name: str) -> Any:
    if name == "build_game_master_initializer":
        raise AttributeError(_REMOVED_BUILDER)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class GameMasterInitializerStrategy:
    """Engine-level game-master initialization phase strategy."""

    def initialize(
        self,
        *,
        agents: Sequence[Agent],
        game_masters: Sequence[Any],
        context: InitializationContext,
    ) -> None:
        """Initialize all game masters before simulation setup."""
        del agents, game_masters, context


class DefaultGameMasterInitializerStrategy(GameMasterInitializerStrategy):
    """Call every game master's own initialize method."""

    def initialize(
        self,
        *,
        agents: Sequence[Agent],
        game_masters: Sequence[Any],
        context: InitializationContext,
    ) -> None:
        for game_master in game_masters:
            initializer = getattr(game_master, "initialize", None)
            if not callable(initializer):
                raise TypeError("Runtime game masters must expose initialize(agents, context).")
            initializer(agents=agents, context=context)


class NoOpGameMasterInitializerStrategy(GameMasterInitializerStrategy):
    """Engine-level GM initializer strategy that intentionally does nothing."""


def build_game_master_initializer_strategy(
    slot_cfg: Mapping[str, Any] | None = None,
) -> GameMasterInitializerStrategy:
    """Build the engine-level GM initialization strategy."""
    strategy: GameMasterInitializerStrategy = build_slot(
        slot_cfg,
        built_ins={
            "default": DefaultGameMasterInitializerStrategy,
            "none": NoOpGameMasterInitializerStrategy,
        },
        aliases={"disabled": "none"},
        default="default",
        base=GameMasterInitializerStrategy,
        config_path="sim.initialization.game_masters",
    )
    return strategy
