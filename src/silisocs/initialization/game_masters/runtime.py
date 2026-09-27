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
from silisocs.runtime.class_loading import (
    instantiate_with_supported_kwargs as _instantiate_with_supported_kwargs,
)
from silisocs.runtime.class_loading import (
    load_class as _load_class,
)
from silisocs.runtime.class_loading import slot_parts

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
    "silisocs.environments.gm.components.factory.build_initialize_component)."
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
    built_in, class_path, params = slot_parts(slot_cfg or {})
    if class_path:
        strategy = _instantiate_with_supported_kwargs(_load_class(class_path), params)
    else:
        built_in = built_in or "default"
        built_ins: dict[str, type[GameMasterInitializerStrategy]] = {
            "default": DefaultGameMasterInitializerStrategy,
            "none": NoOpGameMasterInitializerStrategy,
            "disabled": NoOpGameMasterInitializerStrategy,
        }
        if built_in not in built_ins:
            options = ", ".join(sorted(built_ins))
            raise ValueError(
                f"Unknown sim.initialization.game_masters built_in '{built_in}'. "
                f"Available: {options}"
            )
        strategy = _instantiate_with_supported_kwargs(built_ins[built_in], params)
    if not isinstance(strategy, GameMasterInitializerStrategy):
        raise TypeError(
            "Game-master initialization strategy must subclass "
            "silisocs.initialization.game_masters.runtime.GameMasterInitializerStrategy"
        )
    return strategy
