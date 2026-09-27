"""The social GM initializer: its home, its hub-role check, and its setup call."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from silisocs.environments.gm.components.initialize import (
    AppInitializeGameMasterInitializer,
    GameMasterInitializer,
    InitializationContext,
    NoOpGameMasterInitializer,
)
from silisocs.environments.gm.components.social_media.initialize import (
    SocialMediaGameMasterInitializer,
)


class _SocialBackend:
    def __init__(self) -> None:
        self.setup: dict[str, Any] = {}
        self.rows: list[tuple[str, str, dict]] = []

    def setup_social_state(self, **kwargs: Any) -> None:
        self.setup = kwargs

    def _log_action_event(self, source_user: str, label: str, data: dict) -> None:
        self.rows.append((source_user, label, data))


def _run(
    graph: dict[str, Any], roles: dict[str, str], declared: frozenset[str] = frozenset()
) -> _SocialBackend:
    backend = _SocialBackend()
    agents = [SimpleNamespace(name=name) for name in roles]
    SocialMediaGameMasterInitializer(graph=graph).initialize(
        agents=agents,  # type: ignore[arg-type]
        gm_context=SimpleNamespace(backend=backend),
        context=InitializationContext(sim_roles=roles, declared_sim_roles=declared),
    )
    return backend


def test_hub_roles_naming_a_class_instead_of_its_sim_role_fail() -> None:
    roles = {"A": "voter", "B": "news_account"}
    with pytest.raises(ValueError, match=r"unknown sim role\(s\) \['news'\]") as exc:
        _run({"fully_connected_targets": ["voter", "news"]}, roles)
    assert "['news_account', 'voter']" in str(exc.value)
    assert "sim_role_name" in str(exc.value)


def test_a_declared_hub_role_with_no_agents_is_an_ablation_not_a_typo() -> None:
    # A study arm sets the hub class to ``count: 0``: the role is declared, just empty.
    backend = _run(
        {"network_type": "random", "fully_connected_targets": ["news_account"]},
        {"A": "voter", "B": "voter"},
        declared=frozenset({"voter", "news_account"}),
    )
    assert backend.setup["agent_names"] == ["A", "B"]


def test_hub_roles_must_be_a_list() -> None:
    with pytest.raises(ValueError, match="must be a list"):
        _run({"fully_connected_targets": "voter"}, {"A": "voter"})


def test_known_hub_roles_set_up_the_backend() -> None:
    backend = _run(
        {"network_type": "random", "fully_connected_targets": ["news_account"]},
        {"A": "voter", "B": "news_account"},
    )
    assert backend.setup["agent_names"] == ["A", "B"]
    assert backend.setup["graph_config"]["fully_connected_targets"] == ["news_account"]
    assert "A" in backend.setup["following_graph"]
    # The backend's setup_social_state logs its own ``initialize`` summary row.
    assert backend.rows == []


def test_initializers_keep_their_historical_import_paths() -> None:
    from silisocs.environments import gm
    from silisocs.initialization import game_masters

    assert game_masters.SocialMediaGameMasterInitializer is SocialMediaGameMasterInitializer
    assert gm.SocialMediaGameMasterInitializer is SocialMediaGameMasterInitializer
    assert game_masters.NoOpGameMasterInitializer is NoOpGameMasterInitializer
    assert gm.AppInitializeGameMasterInitializer is AppInitializeGameMasterInitializer
    assert gm.GameMasterInitializer is GameMasterInitializer
    assert not hasattr(game_masters, "build_game_master_initializer")
