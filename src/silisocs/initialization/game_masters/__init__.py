"""Game-master initialization helpers."""

from silisocs.initialization.game_masters.runtime import (
    AppInitializeGameMasterInitializer,
    DefaultGameMasterInitializerStrategy,
    GameMasterInitializer,
    GameMasterInitializerStrategy,
    NoOpGameMasterInitializer,
    NoOpGameMasterInitializerStrategy,
    SocialMediaGameMasterInitializer,
    build_game_master_initializer_strategy,
)
from silisocs.initialization.game_masters.runtime import (
    __getattr__ as __getattr__,  # the removed builder's migration error
)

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
