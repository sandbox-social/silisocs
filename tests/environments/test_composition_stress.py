"""Stress designs for composition: several backends, compose, and the code-reading check.

Each test is one design a scenario author might reach for, built the way they would
build it, asserting the concepts hold together: every component gets all the
backends; a compose part may name one; a component written for one backend is reused
unchanged; the game master records everything; flows, retuning, hot-swap,
checkpoints, interventions and harness agents all treat a compose as one component.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from omegaconf import OmegaConf

from silisocs.agents.harness.fake import FakeHarnessAgent
from silisocs.environments.backends.social.app import SocialBackendApp
from silisocs.environments.gm.components.action_prompt import DefaultActionPromptComponent
from silisocs.environments.gm.components.backend_use import backend_uses, component_backend
from silisocs.environments.gm.components.base import ObservationComponent, UpdateComponent
from silisocs.environments.gm.components.compose import ComposedUpdate
from silisocs.environments.gm.components.initialize import InitializationContext
from silisocs.environments.gm.game_master import ComponentGameMaster, MultiFlowGameMaster
from silisocs.runtime.io import flush_jsonl_writers
from silisocs.runtime.language_models import ScriptedLanguageModel
from silisocs.runtime.types import TOOL_SURFACE_KEY, ActionOutput

_HERE = "tests.environments.test_composition_stress"


class _Agent:
    def __init__(self, name: str) -> None:
        self.name = name


def _agents(*names: str) -> list[Any]:
    return [_Agent(name) for name in (names or ("Alice", "Zed"))]


def _gm(
    tmp_path: Path,
    backends: dict[str, str],
    *,
    components: dict[str, Any] | None = None,
    agents: list[Any] | None = None,
    cls: type = ComponentGameMaster,
    **kwargs: Any,
) -> Any:
    agents = agents if agents is not None else _agents()
    gm = cls(
        name="gm",
        backends={
            name: {"backend_type": kind, "output_dir": str(tmp_path / name)}
            for name, kind in backends.items()
        },
        components={"resolve": {"built_in": "tool_calling"}, **(components or {})},
        tool_calling_mode="single",
        agents=agents,
        output_dir=str(tmp_path),
        **kwargs,
    )
    gm.initialize(agents=agents, context=InitializationContext())
    gm.recorder.set_episode(0)
    return gm


def _compose(*parts: dict[str, Any]) -> dict[str, Any]:
    return {"built_in": "compose", "params": {"parts": list(parts)}}


def _act(gm: Any, agent: str, name: str, **arguments: Any) -> Any:
    return gm.resolve_action(agent, ActionOutput.from_tool_calls([(name, arguments)]))


_TOWN = {"feed": "twitter_like", "market": "resource_market"}
_TWIN_FEEDS = {"north": "twitter_like", "south": "twitter_like"}


# ------------------------------------------------------------------ doubles


class _Probe(UpdateComponent):
    """Records which backend it runs on and the roster it gets."""

    seen: ClassVar[list[tuple[str, Any, list[str]]]] = []

    def __init__(self, *, backend: Any, label: str = "probe", full: bool = False) -> None:
        super().__init__()
        self._backend = backend
        self.label = label
        self.requires_full_roster = full

    def update(self, *, step: int, agents: Sequence[Any], context: Any | None = None) -> None:
        self._backend.current_episode()
        _Probe.seen.append((self.label, self._backend, [agent.name for agent in agents]))


class _Counting(UpdateComponent):
    """A stateful part: counts its updates (checkpointed) and has a tunable label."""

    runtime_tunable: ClassVar[frozenset[str]] = frozenset({"label"})

    def __init__(self) -> None:
        super().__init__()
        self.label = "counting"
        self.updates = 0

    def update(self, *, step: int, agents: Sequence[Any], context: Any | None = None) -> None:
        self.updates += 1

    def get_state(self) -> dict[str, Any]:
        return {"updates": self.updates} if self.updates else {}

    def set_state(self, state: Any) -> None:
        self.updates = int(dict(state or {}).get("updates", 0))


class _ReadsTheFeed(ObservationComponent):
    """A custom observation that addresses one backend by name."""

    def observe_agent(self, agent_name: str, flow: str) -> str:
        feed = self._backend.backends["feed"]
        return f"feed has {feed.count_committed_events(labels={'post'})} post(s)"


class _GuardedOptional(ObservationComponent):
    """Uses a capability only where the backend has it."""

    def observe_agent(self, agent_name: str, flow: str) -> str:
        if hasattr(self._backend, "get_trending_posts"):
            return "trending available"
        return "no trending here"


class _BaseNeedsTimeline(ObservationComponent):
    def observe_agent(self, agent_name: str, flow: str) -> str:
        return str(self._backend.get_timeline(agent_name))


class _InheritsTheNeed(_BaseNeedsTimeline):
    """Uses nothing itself; its base class's uses count."""


class _DeclaresMarket(ObservationComponent):
    """Uses only what every backend has, but declares it needs a market."""

    from silisocs.environments.backends.resource_market.app import ResourceMarketApp

    required_backend = ResourceMarketApp

    def observe_agent(self, agent_name: str, flow: str) -> str:
        return str(self._backend.current_episode())


# ------------------------------------------------------------------ observation designs


def test_a_rich_timeline_and_the_market_each_appear_once(tmp_path: Path) -> None:
    """Named compose parts: the feed's rich timeline and the market's state, no repeats."""
    gm = _gm(
        tmp_path,
        _TOWN,
        components={
            "observe": _compose(
                {"backend": "feed", "built_in": "timeline_every_turn"},
                {"backend": "market"},
            )
        },
    )
    _act(gm, "Zed", "feed__create_tweet", status="fresh bread")
    observation = gm.make_observation("Alice")

    assert observation.startswith("[feed]\nSTARTING SOCIAL MEDIA SESSION")
    assert observation.count("fresh bread") == 1
    assert observation.count("RESOURCE MARKET STATE") == 1
    assert "\n\n[market]\nRESOURCE MARKET STATE" in observation
    assert gm.observation_is_lock_free("Alice")
    flush_jsonl_writers()
    exposures = [json.loads(row) for row in (tmp_path / "exposure_events.jsonl").open()]
    assert {row["backend"] for row in exposures} == {"feed"}


def test_two_feeds_of_one_type_are_composed_by_name(tmp_path: Path) -> None:
    """Same-type backends: unnamed is ambiguous; named parts give each its own timeline."""
    with pytest.raises(TypeError, match=r"could run on backends \['north', 'south'\]"):
        _gm(
            tmp_path / "a", _TWIN_FEEDS, components={"observe": {"built_in": "timeline_every_turn"}}
        )

    gm = _gm(
        tmp_path / "b",
        _TWIN_FEEDS,
        components={
            "observe": _compose(
                {"backend": "north", "built_in": "timeline_every_turn"},
                {"backend": "south", "built_in": "timeline_every_turn"},
            ),
            "update": _compose(
                {"backend": "north", "built_in": "social_recommendation"},
                {"backend": "south", "built_in": "social_recommendation"},
            ),
        },
    )
    _act(gm, "Zed", "north__create_tweet", status="up north")
    _act(gm, "Zed", "south__create_tweet", status="down south")
    observation = gm.make_observation("Alice")
    north, south = observation.split("\n\n[south]\n")
    assert north.startswith("[north]\n") and "up north" in north and "down south" not in north
    assert "down south" in south and "up north" not in south

    # One retune reaches the recommender of both feeds (what set_recsys sends).
    assert gm.set_component_params({"recsys_type": "twitter"}, role="update") == {"recsys_type"}
    assert [part.default_recsys_type for part in gm.update_component.parts] == [
        "twitter",
        "twitter",
    ]
    assert [part.backend for part in gm.update_component.parts] == [
        gm.backend.backends["north"],
        gm.backend.backends["south"],
    ]


_TWO_PLATFORMS = {"tweets": "twitter_like", "forum": "reddit_like", "market": "resource_market"}


def _schedule(*actions: dict[str, Any]) -> Any:
    from silisocs.simulation_engines.interventions.schedule import InterventionSchedule

    return InterventionSchedule.parse({"interventions": [{"at_step": 1, "actions": list(actions)}]})


def test_a_retune_reaches_only_the_backend_it_names(tmp_path: Path) -> None:
    """Two platforms, each with its own recommender: switch one, leave the other."""
    gm = _gm(
        tmp_path,
        _TWO_PLATFORMS,
        components={
            "update": _compose(
                {"backend": "tweets", "built_in": "social_recommendation"},
                {"backend": "forum", "built_in": "social_recommendation"},
                {"class_path": f"{_HERE}._Counting"},
            )
        },
    )
    tweets, forum, counting = gm.update_component.parts

    def recsys() -> list[Any]:
        return [tweets.default_recsys_type, forum.default_recsys_type]

    # Untargeted, the forum's recommender refuses a type only the tweets backend has,
    # and the refused retune changes neither.
    with pytest.raises(ValueError, match="twitter"):
        gm.set_component_params({"recsys_type": "twitter"}, role="update")
    assert recsys() == [None, None]

    assert gm.set_component_params({"recsys_type": "twitter"}, backend="tweets") == {"recsys_type"}
    assert gm.set_component_params({"recsys_type": "reddit"}, backend="forum") == {"recsys_type"}
    assert recsys() == ["twitter", "reddit"]
    # Untargeted, it reaches the parts and leaves the compose itself alone.
    assert gm.set_component_params({"max_posts": 3}) == {"max_posts"}
    assert [tweets.max_posts, forum.max_posts] == [3, 3]
    assert "max_posts" not in vars(gm.update_component)
    # A part naming no backend runs on all of them, so no one backend's retune reaches it.
    assert gm.set_component_params({"label": "x"}, backend="tweets") == set()
    assert counting.label == "counting"
    with pytest.raises(
        ValueError, match=r"no backend 'tweet' \(it has \['forum', 'market', 'tweets'\]\)"
    ):
        gm.set_component_params({"recsys_type": "twitter"}, backend="tweet")

    # The interventions take the same 'backend', and a misspelled one fails before step 0.
    _schedule({"kind": "set_recsys", "recsys_type": "twhin", "backend": "forum"}).apply_due(
        step=1, engine=SimpleNamespace(), game_masters=[gm], agents=gm.agents
    )
    assert recsys() == ["twitter", "twhin"]
    with pytest.raises(ValueError, match="running on backend 'market'"):
        _schedule({"kind": "set_recsys", "recsys_type": "twhin", "backend": "market"}).apply_due(
            step=1, engine=SimpleNamespace(), game_masters=[gm], agents=gm.agents
        )
    typo = _schedule(
        {"kind": "set_component_params", "params": {"max_posts": 5}, "backend": "forums"},
        {"kind": "inject_post", "author": "Alice", "text": "hi", "backend": "forums"},
    )
    with pytest.raises(ValueError, match="names backend 'forums', which game master 'gm'"):
        typo.validate_targets(agent_names=["Alice", "Zed"], max_steps=5, game_masters=[gm])


def test_a_scheduled_retune_is_checked_before_the_first_step(tmp_path: Path) -> None:
    from silisocs.simulation_engines.interventions.schedule import InterventionSchedule

    gm = _gm(
        tmp_path,
        _TWO_PLATFORMS,
        components={
            "update": _compose(
                {"backend": "tweets", "built_in": "social_recommendation"},
                {"backend": "forum", "built_in": "social_recommendation"},
                {"backend": "market"},
            )
        },
    )
    tweets, forum, _ = gm.update_component.parts

    def schedule(*entries: tuple[int, dict[str, Any]]) -> Any:
        return InterventionSchedule.parse(
            {"interventions": [{"at_step": at, "actions": [action]} for at, action in entries]}
        )

    def prepare(plan: Any, start_step: int = 0) -> None:
        plan.prepare(
            engine=SimpleNamespace(),
            game_masters=[gm],
            agents=gm.agents,
            start_step=start_step,
            max_steps=10,
        )

    # The forum's recommender has no 'twitter': refused at startup, not at step 3.
    with pytest.raises(
        ValueError, match=r"'set_recsys' at step 3: Unsupported recommendation algorithm 'twitter'"
    ):
        prepare(schedule((3, {"kind": "set_recsys", "recsys_type": "twitter"})))
    # Named to the backend that has it, it passes, and checking changed nothing.
    prepare(schedule((3, {"kind": "set_recsys", "recsys_type": "twitter", "backend": "tweets"})))
    assert [tweets.default_recsys_type, forum.default_recsys_type] == [None, None]
    # A parameter no component takes (a typo) fails at startup too.
    with pytest.raises(ValueError, match=r"accepts parameter\(s\) \['max_post'\]"):
        prepare(schedule((3, {"kind": "set_component_params", "params": {"max_post": 5}})))
    # On resume, before the persistent retunes already due are replayed.
    resumed = schedule(
        (1, {"kind": "set_component_params", "params": {"max_posts": 5}}),
        (2, {"kind": "set_recsys", "recsys_type": "twitter"}),
    )
    with pytest.raises(ValueError, match="'twitter'"):
        prepare(resumed, start_step=5)
    assert [tweets.max_posts, forum.max_posts] == [10, 10]
    # After a swap, the swapped game master's later actions are checked when they fire.
    prepare(
        schedule(
            (
                1,
                {
                    "kind": "swap_component",
                    "role": "observe",
                    "slot": {"built_in": "app_observation"},
                },
            ),
            (2, {"kind": "set_component_params", "params": {"max_post": 5}}),
        )
    )


def test_a_component_written_for_one_backend_is_retuned_by_its_name(tmp_path: Path) -> None:
    # The recommender part names no backend: it runs on the feed, the one that fits it.
    update = {
        "built_in": "compose",
        "params": {"parts": [{"built_in": "social_recommendation"}, {"backend": "market"}]},
    }
    gm = _gm(tmp_path, _TOWN, components={"update": update})
    assert gm.set_component_params({"max_posts": 3}, backend="market") == set()
    assert gm.set_component_params({"max_posts": 3}, backend="feed") == {"max_posts"}
    assert gm.update_component.parts[0].max_posts == 3
    with pytest.raises(ValueError, match="it has one backend"):
        _single_backend_gm(tmp_path / "solo").set_component_params({"x": 1}, backend="feed")


def _single_backend_gm(root: Path) -> Any:
    agents = _agents()
    return ComponentGameMaster(
        name="solo",
        backend_config={"backend_type": "twitter_like", "output_dir": str(root)},
        components={},
        agents=agents,
        output_dir=str(root),
    )


def test_the_default_observation_shows_both_feeds_by_name(tmp_path: Path) -> None:
    gm = _gm(tmp_path, _TWIN_FEEDS)
    _act(gm, "Zed", "south__create_tweet", status="hello south")
    observation = gm.make_observation("Alice")
    assert observation.startswith("[south]\n")  # an empty north says nothing
    assert "hello south" in observation


def test_a_custom_component_addresses_a_backend_by_name(tmp_path: Path) -> None:
    gm = _gm(tmp_path, _TOWN, components={"observe": {"class_path": f"{_HERE}._ReadsTheFeed"}})
    _act(gm, "Zed", "feed__create_tweet", status="one")
    assert gm.make_observation("Alice") == "feed has 1 post(s)"
    # The same component on a game master without a feed fails at build.
    with pytest.raises(
        TypeError, match=r"backends\['feed'\], but its backends are \['north', 'south'\]"
    ):
        _gm(
            tmp_path / "b",
            _TWIN_FEEDS,
            components={"observe": {"class_path": f"{_HERE}._ReadsTheFeed"}},
        )


# ------------------------------------------------------------------ lifecycle designs


def test_each_backend_initialized_its_own_way(tmp_path: Path) -> None:
    """initialize: the feed's configurable social setup, the market's own hook."""
    gm = _gm(
        tmp_path,
        _TOWN,
        agents=_agents("Alice", "Bob", "Zed"),
        components={
            "initialize": _compose(
                {
                    "backend": "feed",
                    "built_in": "social_media",
                    "params": {
                        "graph": {"network_type": "random", "base_followership_probability": 1.0}
                    },
                },
                {"backend": "market"},
            )
        },
    )
    feed = gm.backend.backends["feed"]
    assert feed.count_committed_events(labels={"initialize"}) == 1
    assert _act(gm, "Zed", "feed__create_tweet", status="hi all").committed == 1  # has an account
    assert "Market opened for 3 agents." in gm.make_observation("Alice")


def test_nested_compose_bundles_a_backends_dynamics(tmp_path: Path) -> None:
    """update: the feed's own bundle (recommender + probe), then the market, then a rule."""
    agents = _agents("Alice", "Zed", "Idle")
    gm = _gm(
        tmp_path,
        _TOWN,
        agents=agents,
        components={
            "update": _compose(
                {
                    "backend": "feed",
                    "built_in": "compose",
                    "params": {
                        "parts": [
                            {"built_in": "social_recommendation"},
                            {"class_path": f"{_HERE}._Probe", "params": {"label": "feed"}},
                        ]
                    },
                },
                {"backend": "market", "class_path": f"{_HERE}._Probe", "params": {"label": "m"}},
                {"class_path": f"{_HERE}._Probe", "params": {"label": "all", "full": True}},
            )
        },
    )
    _Probe.seen.clear()
    gm.update(step=1, agents=agents[:1])

    feed, market = gm.backend.backends["feed"], gm.backend.backends["market"]
    assert _Probe.seen == [
        ("feed", feed, ["Alice"]),
        ("m", market, ["Alice"]),
        ("all", gm.backend, ["Alice", "Zed", "Idle"]),
    ]


def test_a_compose_differs_by_flow(tmp_path: Path) -> None:
    """Moderators watch the feed only; residents see the whole town."""
    agents = _agents("Alice", "Mod")
    gm = _gm(
        tmp_path,
        _TOWN,
        agents=agents,
        cls=MultiFlowGameMaster,
        agent_flow_tags={"Mod": "moderator"},
        components={
            "observe": {
                "built_in": "app_observation",
                "instances": {
                    "feed_only": _compose(
                        {"backend": "feed", "built_in": "timeline_every_turn"},
                        {"backend": "market", "built_in": "none"},  # left out on purpose
                    )
                },
                "flow_map": {"moderator": "feed_only"},
            }
        },
    )
    assert "[market]" in gm.make_observation("Alice")
    moderator = gm.make_observation("Mod")
    assert moderator.startswith("[feed]\nSTARTING SOCIAL MEDIA SESSION")
    assert "[market]" not in moderator


def test_hot_swapping_in_a_compose_is_checked_like_a_build(tmp_path: Path) -> None:
    gm = _gm(tmp_path, _TOWN)
    gm.rebuild_component(
        "observe",
        _compose({"backend": "feed", "built_in": "timeline_every_turn"}, {"backend": "market"}),
    )
    assert gm.make_observation("Alice").startswith("[feed]\nSTARTING SOCIAL MEDIA SESSION")

    with pytest.raises(TypeError, match="ResourceMarketApp is not a SocialBackendApp"):
        gm.rebuild_component(
            "observe", _compose({"backend": "market", "built_in": "timeline_every_turn"})
        )
    assert type(gm.observe_component).__name__ == "ComposedObservation"  # unchanged


def test_a_compose_checkpoints_its_parts(tmp_path: Path) -> None:
    def build(root: Path) -> Any:
        return _gm(
            root,
            _TOWN,
            components={
                "update": _compose(
                    {"backend": "feed", "built_in": "social_recommendation"},
                    {"class_path": f"{_HERE}._Counting"},
                )
            },
        )

    gm = build(tmp_path / "a")
    gm.update(step=1, agents=_agents())
    gm.update(step=2, agents=_agents())
    _act(gm, "Zed", "market__PRODUCE_RESOURCE", resource="wood")
    assert gm.set_component_params({"label": "renamed"}) == {"label"}
    state = json.loads(json.dumps(gm.get_state()))
    recommender, counting = state["components"]["update"]["parts"]
    assert (recommender["backend"], counting["backend"]) == ("feed", "")
    assert counting["class"] == f"{_HERE}._Counting"
    assert counting["state"] == {"updates": 2}
    recommender_state = recommender["state"]
    assert recommender_state["step_count"] == 2

    fresh = build(tmp_path / "b")
    fresh.set_state(state)
    assert fresh.update_component.parts[1].updates == 2
    assert fresh.update_component.parts[0].get_state() == recommender_state
    assert fresh.make_observation("Zed") == gm.make_observation("Zed")

    # A checkpoint of a differently shaped compose does not silently half-apply.
    smaller = _gm(
        tmp_path / "c",
        _TOWN,
        components={"update": _compose({"class_path": f"{_HERE}._Counting"})},
    )
    with pytest.raises(ValueError, match="compose was saved made of .* but is now made of"):
        smaller.set_state(state)

    # Nor does one whose parts were reordered: each state belongs to its own part.
    reordered = _gm(
        tmp_path / "d",
        _TOWN,
        components={
            "update": _compose(
                {"class_path": f"{_HERE}._Counting"},
                {"backend": "feed", "built_in": "social_recommendation"},
            )
        },
    )
    with pytest.raises(ValueError, match="compose was saved made of"):
        reordered.set_state(state)


class _EveryOtherStep(ComposedUpdate):
    """A custom compose: runs its parts on even steps only."""

    requires_full_roster = True

    def update(self, *, step: int, agents: Sequence[Any], context: Any | None = None) -> None:
        if step % 2 == 0:
            super().update(step=step, agents=agents, context=context)


def test_a_custom_compose_runs_its_own_rule(tmp_path: Path) -> None:
    _Probe.seen.clear()
    everyone = _agents("Alice", "Bob", "Zed")
    gm = _gm(
        tmp_path,
        _TOWN,
        agents=everyone,
        components={
            "update": {
                "class_path": f"{_HERE}._EveryOtherStep",
                "params": {
                    "parts": [
                        {"backend": "market", "class_path": f"{_HERE}._Probe"},
                        {"backend": "feed", "built_in": "none"},
                    ]
                },
            }
        },
    )
    for step in range(4):
        gm.update(step=step, agents=everyone[:1])
    market = gm.backend.backends["market"]
    # Steps 0 and 2 only; the part gets the roster the compose declares (the full one).
    assert _Probe.seen == [("probe", market, ["Alice", "Bob", "Zed"])] * 2


@pytest.mark.parametrize("role", ["resolve", "action_prompt"])
def test_an_acting_component_must_handle_every_backend(tmp_path: Path, role: str) -> None:
    slot = {
        "resolve": {"built_in": "parsed_action"},
        "action_prompt": {"class_path": f"{_HERE}._FeedOnlyPrompt"},
    }[role]
    with pytest.raises(
        TypeError, match=rf"{role}: .* only fits backend 'feed'.*backends\['feed'\]"
    ):
        _gm(tmp_path, _TOWN, components={role: slot})


class _FeedOnlyPrompt(DefaultActionPromptComponent):
    """An action prompt written for a social backend alone."""

    def headline(self) -> Any:
        return self._backend.post_action  # type: ignore[union-attr]


# ------------------------------------------------------------------ refusals


@pytest.mark.parametrize(
    ("backends", "part", "message"),
    [
        (_TOWN, {"backend": "square"}, r"'square' is not one of .*\['feed', 'market'\]"),
        (
            _TOWN,
            {"backend": "market", "built_in": "timeline_every_turn"},
            "ResourceMarketApp is not a SocialBackendApp",
        ),
        (
            _TOWN,
            {"backend": "feed", "class_path": f"{_HERE}._ReadsTheFeed"},
            r"backends\['feed'\], but it is given one backend \(TwitterLikeApp\)",
        ),
    ],
)
def test_a_part_that_cannot_run_where_it_names_fails_the_build(
    tmp_path: Path, backends: dict[str, str], part: dict[str, Any], message: str
) -> None:
    with pytest.raises((TypeError, ValueError), match=message):
        _gm(tmp_path, backends, components={"observe": _compose(part)})


def test_a_single_backend_game_master_has_no_backend_to_name(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"'feed' is not one of .*\(it has one\)"):
        ComponentGameMaster(
            name="solo",
            backend_config={"backend_type": "twitter_like", "output_dir": str(tmp_path)},
            components={"observe": _compose({"backend": "feed"})},
        )


# ------------------------------------------------------------------ the code-reading check


def test_what_the_code_reads_decides_compatibility(tmp_path: Path) -> None:
    solo_feed = {"backend_type": "twitter_like", "output_dir": str(tmp_path / "solo")}

    def solo(observe: str) -> Any:
        return ComponentGameMaster(
            name="solo",
            backend_config={**solo_feed, "output_dir": str(tmp_path / observe)},
            components={"observe": {"class_path": f"{_HERE}.{observe}"}},
        )

    # A guarded capability is optional; a base class's use counts for its subclass.
    assert solo("_GuardedOptional").make_observation("x") == "trending available"
    assert "get_timeline" in backend_uses(_InheritsTheNeed).required
    solo("_InheritsTheNeed")
    town = _gm(
        tmp_path / "town",
        _TOWN,
        components={
            "observe": _compose({"class_path": f"{_HERE}._InheritsTheNeed"}, {"backend": "market"})
        },
    )
    assert town.observe_component.parts[0]._backend is town.backend.backends["feed"]
    # A declaration is enforced on top of what the code reads.
    with pytest.raises(TypeError, match="TwitterLikeApp is not a ResourceMarketApp"):
        solo("_DeclaresMarket")
    declared = _gm(
        tmp_path / "declared",
        _TOWN,
        components={
            "observe": _compose({"class_path": f"{_HERE}._DeclaresMarket"}, {"backend": "feed"})
        },
    )
    assert declared.observe_component.parts[0]._backend is declared.backend.backends["market"]
    # The source is read once per class.
    assert backend_uses(_InheritsTheNeed) is backend_uses(_InheritsTheNeed)


def test_a_class_without_readable_source_is_not_guessed_at(tmp_path: Path) -> None:
    dynamic = type("Dynamic", (ObservationComponent,), {"observe_agent": lambda *a: "ok"})
    assert backend_uses(dynamic).required >= set()  # its bases are still read
    assert not issubclass(dynamic, SocialBackendApp)


class _PlainBackend:
    """A backend stand-in with one method."""

    def current_episode(self) -> int:
        return 0


class _LoopsOverMembers(ObservationComponent):
    def observe_agent(self, agent_name: str, flow: str) -> str:
        for name, backend in self._backend.backends.items():
            backend.log_event(agent_name, "seen", {"backend": name})
        return ""


class _OthersBackend(ObservationComponent):
    def __init__(self, *, backend: Any | None = None) -> None:
        super().__init__(backend=backend)
        self.memory = SimpleNamespace(backend=SimpleNamespace(flush=lambda: "ok"))

    def observe_agent(self, agent_name: str, flow: str) -> str:
        return str(self.memory.backend.flush())


class _ReadsLazy(ObservationComponent):
    def observe_agent(self, agent_name: str, flow: str) -> str:
        return str(self._backend.cache)


class _ReadsServed(ObservationComponent):
    def observe_agent(self, agent_name: str, flow: str) -> str:
        return str(self._backend.served)


class _LazyBackend(_PlainBackend):
    """Creates ``cache`` only once started."""

    def start(self) -> None:
        self.cache: dict[str, Any] = {}


class _ServingBackend(_PlainBackend):
    """Serves ``served`` through ``__getattr__``."""

    def __getattr__(self, name: str) -> Any:
        if name == "served":
            return "yes"
        raise AttributeError(name)


class _ExtendsTheNeed(_BaseNeedsTimeline):
    """Overrides a method but runs its base's through ``super()``."""

    def observe_agent(self, agent_name: str, flow: str) -> str:
        return "> " + super().observe_agent(agent_name, flow)


class _Aliases(ObservationComponent):
    def observe_agent(self, agent_name: str, flow: str) -> str:
        world = self._backend
        return str(world.no_such_method())


class _GuardsOnceUsesTwice(ObservationComponent):
    def observe_agent(self, agent_name: str, flow: str) -> str:
        if hasattr(self._backend, "trending"):
            return str(self._backend.trending())
        return self.headline()

    def headline(self) -> str:
        return str(self._backend.trending()[0])


def test_a_loop_over_the_members_requires_nothing_of_the_backend() -> None:
    assert backend_uses(_LoopsOverMembers).required == frozenset()
    backend = _PlainBackend()
    assert backend_uses(_LoopsOverMembers).members == frozenset()
    assert _component_backend(_LoopsOverMembers, backend) is backend


def test_another_objects_backend_attribute_is_not_the_game_masters() -> None:
    assert "flush" not in backend_uses(_OthersBackend).required
    backend = _PlainBackend()
    assert _component_backend(_OthersBackend, backend) is backend


def test_what_the_backend_may_create_at_run_time_is_not_refused() -> None:
    lazy, serving = _LazyBackend(), _ServingBackend()
    assert _component_backend(_ReadsLazy, lazy) is lazy
    assert _component_backend(_ReadsServed, serving) is serving
    with pytest.raises(TypeError, match=r"lacks \['served'\]"):
        _component_backend(_ReadsServed, lazy)


def test_a_base_method_reached_through_super_still_counts() -> None:
    assert "get_timeline" in backend_uses(_ExtendsTheNeed).required


def test_a_local_alias_of_the_backend_is_checked() -> None:
    with pytest.raises(TypeError, match=r"lacks \['no_such_method'\]"):
        _component_backend(_Aliases, _PlainBackend())


def test_a_guard_in_one_method_does_not_excuse_another() -> None:
    assert "trending" in backend_uses(_GuardsOnceUsesTwice).required
    with pytest.raises(TypeError, match=r"lacks \['trending'\]"):
        _component_backend(_GuardsOnceUsesTwice, _PlainBackend())


def _component_backend(cls: type, backend: Any) -> Any:
    return component_backend(cls, backend, path="env.gm.components.observe")


# ------------------------------------------------------------------ agents and interventions


def test_a_harness_agent_sees_the_town_move_between_its_tool_calls(tmp_path: Path) -> None:
    """observe_before_act: always, with a composed observation, through the Tool Bridge."""
    from silisocs.simulation_engines.policies.turns import bind_tool_observation

    harness = FakeHarnessAgent(ScriptedLanguageModel(), name="Bob")
    gm = _gm(
        tmp_path,
        _TOWN,
        agents=[harness, _Agent("Zed")],
        components={
            "resolve": {"class_path": "scenarios.town.rules.AdvertiseBeforeListing"},
            "observe": _compose(
                {"backend": "feed", "built_in": "timeline_every_turn"},
                {"backend": "market"},
            ),
        },
    )
    spec = gm.action_prompt("Bob")
    engine = SimpleNamespace(
        observation=lambda game_master, name: game_master.make_observation(name)
    )
    bind_tool_observation("always", engine=engine, game_master=gm, agent=harness, action_spec=spec)
    surface = spec.extra_args[TOOL_SURFACE_KEY]

    listing = {"resource": "food", "quantity": 1, "price": 3}
    refused = surface.execute("market__LIST_RESOURCE", listing)
    assert not refused.ok and "advertise in the feed" in refused.result  # the town's rule
    _act(gm, "Zed", "feed__create_tweet", status="Zed sells ore")  # meanwhile, elsewhere
    posted = surface.execute("feed__create_tweet", {"status": "Bob sells food"})
    listed = surface.execute("market__LIST_RESOURCE", listing)

    assert posted.ok and listed.ok
    assert "[feed]" in posted.result and "Zed sells ore" in posted.result
    assert "[market]" in listed.result and "food" in listed.result


def test_an_injected_post_lands_in_the_named_backend_and_is_seen(tmp_path: Path) -> None:
    from silisocs.simulation_engines.interventions.base import InterventionContext
    from silisocs.simulation_engines.interventions.inject import _InjectPost

    gm = _gm(
        tmp_path,
        _TWIN_FEEDS,
        components={
            "observe": _compose(
                {"backend": "north", "built_in": "timeline_every_turn"},
                {"backend": "south", "built_in": "timeline_every_turn"},
            )
        },
    )
    ctx = InterventionContext(
        engine=None, game_masters=[gm], agents=_agents(), sim_roles={}, step=0
    )
    with pytest.raises(ValueError, match="2 backends that take posts"):
        _InjectPost().apply({"gm": "gm", "author": "Alice", "text": "Which feed?"}, ctx)
    _InjectPost().apply({"gm": "gm", "backend": "south", "author": "Zed", "text": "Breaking"}, ctx)

    observation = gm.make_observation("Alice")
    assert "Breaking" in observation.split("[south]")[1]
    assert gm.backend.backends["north"].count_committed_events(labels={"post"}) == 0


# ------------------------------------------------------------------ whole runs


def _town_run_config(output: Path, *, steps: int) -> Any:
    from silisocs import compose_config

    cfg = compose_config(
        overrides=[
            "env=resource_market",
            "num_agents=2",
            f"num_steps={steps}",
            "sim.llm.provider=scripted",
            "sim.checkpoint.every_n_steps=1",
        ]
    )
    OmegaConf.set_struct(cfg, False)
    script = [
        {"name": "feed__create_tweet", "arguments": {"status": "market day!"}},
        {"name": "market__PRODUCE_RESOURCE", "arguments": {"resource": "food"}},
    ]
    for persona in cfg.agents.persona_pipeline.classes.values():
        persona.class_path = "silisocs.agents.harness.fake.FakeHarnessAgent"
        persona.params = {**(persona.get("params") or {}), "script": script}
    cfg.env.gm = {
        "name": "town",
        "backend": None,
        "backends": {
            "feed": {"type": "twitter_like"},
            "market": {"type": "resource_market", "params": dict(cfg.env.gm.backend.params)},
        },
        "components": {
            "resolve": {"built_in": "tool_calling"},
            "observe": _compose(
                {"backend": "feed", "built_in": "timeline_every_turn"}, {"backend": "market"}
            ),
            "update": _compose(
                {"backend": "feed", "built_in": "social_recommendation"},
                {"built_in": "app_update"},
            ),
        },
    }
    cfg.sim.engine.step = {
        "built_in": "autonomous",
        "params": {"actions_per_agent": 2, "observe_before_act": "always"},
    }
    cfg.eval.probes.probes = {}
    OmegaConf.set_struct(cfg, True)
    return cfg


def test_a_composed_town_runs_checkpoints_and_resumes(tmp_path: Path) -> None:
    from silisocs import load_run, run_simulation

    run_dir = Path(run_simulation(_town_run_config(tmp_path, steps=2), output_dir=tmp_path / "run"))
    artifact = load_run(run_dir)
    assert artifact.status == "success"
    assert sorted(gm.name for gm in artifact.game_masters) == ["town.feed", "town.market"]
    assert {row.get("backend") for row in artifact.actions} >= {"feed", "market"}
    calls = [row for row in artifact.iter_harness_events() if row["kind"] == "tool_executed"]
    assert calls and all(row["ok"] for row in calls)
    checkpoint = json.loads((run_dir / "checkpoints" / "step_1_checkpoint.json").read_text())
    assert "parts" in json.dumps(checkpoint)  # the recommender's state, inside the compose

    resumed = Path(run_simulation(_town_run_config(tmp_path, steps=3), output_dir=run_dir))
    episodes = {row["episode"] for row in load_run(resumed).iter_harness_events()}
    assert episodes == {0, 1, 2}
