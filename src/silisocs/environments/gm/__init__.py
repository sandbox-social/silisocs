"""Game-master extension package."""

__all__ = [
    "AppInitializeGameMasterInitializer",
    "BaseGameMaster",
    "ComponentGameMaster",
    "GameMasterInitializer",
    "MultiFlowGameMaster",
    "NoOpGameMasterInitializer",
    "SocialMediaGameMasterInitializer",
]


def __getattr__(name: str):
    if name == "BaseGameMaster":
        from silisocs.environments.gm.base_game_master import BaseGameMaster

        return BaseGameMaster
    if name == "ComponentGameMaster":
        from silisocs.environments.gm.game_master import ComponentGameMaster

        return ComponentGameMaster
    if name == "MultiFlowGameMaster":
        from silisocs.environments.gm.game_master import MultiFlowGameMaster

        return MultiFlowGameMaster
    if name == "SocialMediaGameMasterInitializer":
        from silisocs.environments.gm.components.social_media import initialize as social

        return social.SocialMediaGameMasterInitializer
    if name in __all__:
        from silisocs.environments.gm.components import initialize

        return getattr(initialize, name)
    if name == "build_game_master_initializer":
        raise AttributeError(
            "build_game_master_initializer was removed: a GM initializer is built by the game "
            "master's `initialize` component slot (env.gm.components.initialize; builder: "
            'silisocs.environments.gm.components.factory.build_component("initialize", ...)).'
        )
    raise AttributeError(name)
