"""Seed posts: a provider slot, the backend's own post action, and a strict owning GM."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from silisocs.environments.backends.base import ActionResult, app_action
from silisocs.environments.backends.social.app import CustomVerb, SocialBackendApp
from silisocs.environments.gm.components.resolve import ToolCallingResolveComponent
from silisocs.initialization.context import InitializationContext
from silisocs.initialization.simulation import (
    SeedPostsSimulationInitializer,
    build_simulation_initializer,
)
from silisocs.initialization.simulation.seed_posts import (
    AgentSeedPostProvider,
    FallbackSeedPostProvider,
    JsonSeedPostProvider,
    SeedPostProvider,
    build_seed_post_provider,
)
from silisocs.runtime.types import ToolCall
from tests._game_master import recorded


class _Agent:
    def __init__(self, name: str) -> None:
        self.name = name


class _Provider(SeedPostProvider):
    def __init__(self, prefix: str = "seed") -> None:
        self.prefix = prefix

    def get_seed_posts(self, *, agents: Any, context: Any) -> dict[str, str]:
        del context
        return {agent.name: f"{self.prefix} {agent.name}" for agent in agents}


class _PostingBackend:
    def post_action(self, author: str, text: str, **arguments: Any) -> ToolCall:
        return ToolCall("make_post", {"body": text, "channel": "main", **arguments})


class _GM:
    def __init__(self, name: str, owned_flows: tuple[str, ...], backend: Any = None) -> None:
        self.name = name
        self.owned_flows = owned_flows
        self.backend = backend if backend is not None else _PostingBackend()
        self.resolved: list[tuple[str, ToolCall]] = []

    def resolve_action(self, agent_name: str, action: Any) -> None:
        self.resolved.append((agent_name, action.tool_calls[0]))


def _seed(initializer: SeedPostsSimulationInitializer, agents: list[str], gms: list[_GM], **ctx):
    initializer.initialize(
        agents=[_Agent(name) for name in agents],  # type: ignore[misc]
        game_masters=gms,
        model=None,  # type: ignore[arg-type]
        context=InitializationContext(**ctx),
    )


# ------------------------------------------------------------------- provider slot


def test_provider_slot_defaults_to_the_agent_provider() -> None:
    assert isinstance(build_seed_post_provider(None), AgentSeedPostProvider)
    provider = build_seed_post_provider({"built_in": "agent", "params": {"prompt": "Say hi."}})
    assert isinstance(provider, AgentSeedPostProvider)
    assert provider.prompt == "Say hi."


def test_provider_slot_builds_file_built_ins(tmp_path: Path) -> None:
    path = tmp_path / "seeds.json"
    path.write_text(json.dumps({"A": "hello"}), encoding="utf-8")
    provider = build_seed_post_provider({"built_in": "json", "params": {"file_path": str(path)}})
    assert isinstance(provider, JsonSeedPostProvider)
    assert provider.get_seed_posts(agents=[_Agent("A")], context=InitializationContext()) == {  # type: ignore[list-item]
        "A": "hello"
    }
    fallback = build_seed_post_provider(
        {"built_in": "fallback", "params": {"file_path": str(path), "prompt": "p"}}
    )
    assert isinstance(fallback, FallbackSeedPostProvider)


def test_provider_slot_accepts_a_class_path() -> None:
    provider = build_seed_post_provider(
        {"class_path": f"{__name__}._Provider", "params": {"prefix": "hi"}}
    )
    assert isinstance(provider, _Provider)
    assert provider.prefix == "hi"


def test_provider_class_path_must_subclass_seed_post_provider() -> None:
    with pytest.raises(TypeError, match="must subclass"):
        build_seed_post_provider({"class_path": f"{__name__}._GM"})


def test_provider_slot_rejects_unknown_built_in_and_params() -> None:
    with pytest.raises(ValueError, match="Unknown .*provider.built_in 'tweets'"):
        build_seed_post_provider({"built_in": "tweets"})
    with pytest.raises(ValueError, match=r"Unsupported config param.*\['promt'\]"):
        build_seed_post_provider({"built_in": "agent", "params": {"promt": "x"}})


def test_provider_type_key_raises_a_migration_error() -> None:
    with pytest.raises(ValueError, match=r"provider.type was removed.*built_in: csv"):
        build_seed_post_provider({"type": "csv", "params": {"file_path": "x.csv"}})


# ------------------------------------------------------------------ retired params


@pytest.mark.parametrize(
    ("key", "hint"),
    [
        ("type", r"params.provider: \{built_in"),
        ("params", "params.provider.params"),
        ("action_mappings", "post_action capability"),
        ("default_subreddit", r"params.post_args: \{<argument>"),
    ],
)
def test_retired_seed_post_params_raise_a_migration_error(key: str, hint: str) -> None:
    with pytest.raises(ValueError, match=rf"params.{key} was removed: .*{hint}"):
        build_simulation_initializer({"built_in": "seed_posts", "params": {key: "x"}})


def test_seed_posts_slot_builds_with_provider_and_post_args() -> None:
    initializer = build_simulation_initializer(
        {
            "built_in": "seed_posts",
            "params": {"provider": {"built_in": "none"}, "post_args": {"channel": "news"}},
        }
    )
    assert isinstance(initializer, SeedPostsSimulationInitializer)
    assert initializer.post_args == {"channel": "news"}


# ------------------------------------------------------------- backend post action


def test_seed_posts_use_the_backend_post_action_with_post_args() -> None:
    gm = _GM("social", ("default",))
    initializer = SeedPostsSimulationInitializer(
        seed_post_provider=_Provider(), post_args={"channel": "news"}
    )
    _seed(initializer, ["A"], [gm])
    ((author, call),) = gm.resolved
    assert author == "A"
    assert call == ToolCall("make_post", {"body": "seed A", "channel": "news"})


def test_seed_posts_on_a_backend_without_a_post_action_fail_loudly() -> None:
    gm = _GM("market", ("default",), backend=object())
    with pytest.raises(ValueError, match=r"seed posts: .*does not provide post_action"):
        _seed(SeedPostsSimulationInitializer(seed_post_provider=_Provider()), ["A"], [gm])


# ----------------------------------------------------------------- owning GM


def test_seed_posts_go_to_the_gm_owning_the_agents_flow() -> None:
    first, second = _GM("first", ("a",)), _GM("second", ("b",))
    _seed(
        SeedPostsSimulationInitializer(seed_post_provider=_Provider()),
        ["A", "B"],
        [first, second],
        agent_flow_tags={"A": "a", "B": "b"},
    )
    assert [name for name, _ in first.resolved] == ["A"]
    assert [name for name, _ in second.resolved] == ["B"]


def test_a_single_gm_takes_every_seed_post() -> None:
    gm = _GM("only", ())
    _seed(SeedPostsSimulationInitializer(seed_post_provider=_Provider()), ["A"], [gm])
    assert [name for name, _ in gm.resolved] == ["A"]


def test_an_unowned_flow_with_several_gms_raises_instead_of_guessing() -> None:
    first, second = _GM("first", ("a",)), _GM("second", ("b",))
    with pytest.raises(ValueError, match=r"no game master owns flow 'c'.*flow_to_gms"):
        _seed(
            SeedPostsSimulationInitializer(seed_post_provider=_Provider()),
            ["A"],
            [first, second],
            agent_flow_tags={"A": "c"},
        )
    assert first.resolved == []


# ------------------------------------------------------------ rejected seed posts


class _ClosedForPostingApp(SocialBackendApp):
    """A social backend whose post action declines every post."""

    def name(self) -> str:
        return "closed"

    def description(self) -> str:
        return "posting is closed"

    def custom_verbs(self) -> Mapping[str, CustomVerb]:
        return {"post": CustomVerb("create_post", lambda content, _target: {"text": content})}

    @app_action(selectable_name="create_post", description="Post.")
    def create_post(self, agent_name: str, text: str = "") -> ActionResult:
        del agent_name, text
        return ActionResult("Posting is closed for the season.", committed=False)


class _ResolvingGM(_GM):
    """A GM that runs seed posts through the real tool-calling resolve path."""

    def __init__(self, backend: Any) -> None:
        super().__init__("social", ("default",), backend=backend)
        self._resolve = ToolCallingResolveComponent(backend=backend)

    def resolve_action(self, agent_name: str, action: Any) -> Any:
        return self._resolve.resolve_action(agent_name, action)


def test_a_seed_post_the_backend_rejects_fails_loudly() -> None:
    """A seed post has no agent to read the refusal: a rejected post fails the run."""
    app = recorded(_ClosedForPostingApp())
    gm = _ResolvingGM(app)
    with pytest.raises(ValueError, match=r"Seed post for 'A' was rejected: Posting is closed"):
        _seed(SeedPostsSimulationInitializer(seed_post_provider=_Provider()), ["A"], [gm])
    assert app.count_committed_events() == 0
