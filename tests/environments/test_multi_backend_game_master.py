"""A game master with several backends.

Every component gets all the backends: one catalog whose actions are named
``<backend>__<action>``, executed on that backend, and the neutral hooks run on each.
A component written for one backend gets that backend; the game master records it all.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest
from omegaconf import OmegaConf

from silisocs.agents.harness.fake import FakeHarnessAgent
from silisocs.environments.gm.backend_set import BackendSet
from silisocs.environments.gm.components.base import UpdateComponent
from silisocs.environments.gm.components.initialize import InitializationContext
from silisocs.environments.gm.game_master import ComponentGameMaster, MultiFlowGameMaster
from silisocs.runtime.io import flush_jsonl_writers
from silisocs.runtime.language_models import ScriptedLanguageModel
from silisocs.runtime.types import TOOL_SURFACE_KEY, TOOLS_KEY, ActionOutput, ResolveReport

_HERE = "tests.environments.test_multi_backend_game_master"


class _Native:
    def __init__(self, name: str) -> None:
        self.name = name


def _pair() -> list[Any]:
    # The feed's social initializer builds a follow graph, which needs two agents.
    return [_Native("Alice"), _Native("Zed")]


def _backends(tmp_path: Path) -> dict[str, Any]:
    return {
        "feed": {"backend_type": "twitter_like", "output_dir": str(tmp_path / "feed")},
        "market": {"backend_type": "resource_market", "output_dir": str(tmp_path / "market")},
    }


def _town(
    tmp_path: Path, agents: list[Any], *, cls: type = ComponentGameMaster, **overrides: Any
) -> Any:
    kwargs: dict[str, Any] = {
        "name": "town",
        "backends": _backends(tmp_path),
        "components": {"resolve": {"built_in": "tool_calling"}},
        "tool_calling_mode": "single",
        "agents": agents,
        "output_dir": str(tmp_path),
    }
    kwargs.update(overrides)
    gm = cls(**kwargs)
    gm.initialize(agents=agents, context=InitializationContext())
    gm.recorder.set_episode(0)
    return gm


class _Rostered(UpdateComponent):
    """Records the roster each update got (and counts updates, as checkpointed state)."""

    runtime_tunable: ClassVar[frozenset[str]] = frozenset({"label"})
    rosters: ClassVar[dict[str, list[str]]] = {}

    def __init__(self, *, label: str = "part", full: bool = False) -> None:
        super().__init__()
        self.label = label
        self.requires_full_roster = full
        self.updates = 0

    def update(self, *, step: int, agents: Sequence[Any], context: Any | None = None) -> None:
        self.updates += 1
        _Rostered.rosters[self.label] = [agent.name for agent in agents]

    def get_state(self) -> dict[str, Any]:
        return {"updates": self.updates} if self.updates else {}

    def set_state(self, state: Any) -> None:
        self.updates = int(dict(state or {}).get("updates", 0))


def _report(gm: ComponentGameMaster, agent: str, action: ActionOutput) -> ResolveReport:
    report = gm.resolve_action(agent, action)
    assert isinstance(report, ResolveReport)
    return report


def _tool_names(gm: ComponentGameMaster, agent: str) -> list[str]:
    return [tool["function"]["name"] for tool in gm.action_prompt(agent).extra_args[TOOLS_KEY]]


def test_one_prefixed_catalog_with_one_finish(tmp_path: Path) -> None:
    gm = _town(tmp_path, _pair())
    names = _tool_names(gm, "Alice")

    assert "feed__create_tweet" in names
    assert "market__PRODUCE_RESOURCE" in names
    assert names.count("FINISHED") == 1
    assert not any(name.endswith("__FINISHED") for name in names)
    assert isinstance(gm.backend, BackendSet)
    assert gm.backend_type == "backend_set"


def test_an_empty_observe_shows_each_backends_own_under_its_name(tmp_path: Path) -> None:
    gm = _town(tmp_path, _pair())
    assert gm.make_observation("Alice").startswith("[market]\n")  # an empty feed says nothing
    gm.resolve_action(
        "Zed", ActionOutput.from_tool_calls([("feed__create_tweet", {"status": "hi"})])
    )
    observation = gm.make_observation("Alice")

    assert observation.startswith("[feed]\n")
    assert "Content: hi" in observation
    assert "\n\n[market]\nRESOURCE MARKET STATE" in observation
    assert gm.observation_is_lock_free("Alice")


def test_one_turn_acts_in_several_backends(tmp_path: Path) -> None:
    gm = _town(tmp_path, _pair())
    report = _report(
        gm,
        "Alice",
        ActionOutput.from_tool_calls(
            [
                ("feed__create_tweet", {"status": "hello town"}),
                ("market__PRODUCE_RESOURCE", {"resource": "wood"}),
            ]
        ),
    )

    assert (report.committed, report.attempted) == (2, 2)
    feed, market = gm.backend.backends["feed"], gm.backend.backends["market"]
    assert feed.count_committed_events(labels={"post"}) == 1
    assert market.count_committed_events(agent="Alice", since_episode=0) == 1
    # The game master keeps one log; each row names the backend that committed it.
    flush_jsonl_writers()
    rows = [
        json.loads(line) for line in (tmp_path / "action_events.jsonl").read_text().splitlines()
    ]
    agent_rows = [row for row in rows if row["label"] in {"post", "produce_resource"}]
    assert [(row["backend"], row["backend_type"]) for row in agent_rows] == [
        ("feed", "twitter_like"),
        ("market", "resource_market"),
    ]
    assert {row["gm_name"] for row in rows} == {"town"}


def test_an_unknown_action_lists_the_prefixed_names(tmp_path: Path) -> None:
    gm = _town(tmp_path, _pair())
    report = _report(
        gm, "Alice", ActionOutput.from_tool_calls([("feed__create_post", {"status": "x"})])
    )

    assert report.committed == 0
    assert "Unknown action 'feed__create_post'" in report
    assert "feed__create_tweet" in report


def test_a_harness_agent_acts_across_backends_through_the_bridge(tmp_path: Path) -> None:
    harness = FakeHarnessAgent(ScriptedLanguageModel(), name="Bob")
    gm = _town(tmp_path, [harness, _Native("Zed")])
    surface = gm.action_prompt("Bob").extra_args[TOOL_SURFACE_KEY]

    posted = surface.execute("feed__create_tweet", {"status": "bob here"})
    produced = surface.execute("market__PRODUCE_RESOURCE", {"resource": "ore"})
    finished = surface.execute("FINISHED", {})

    assert (posted.ok, produced.ok, finished.ok) == (True, True, True)
    assert "feed__get_own_timeline" in surface.read_actions()
    flush_jsonl_writers()
    rows = [
        json.loads(line) for line in (tmp_path / "harness_events.jsonl").read_text().splitlines()
    ]
    assert [row["action"] for row in rows] == [
        "feed__create_tweet",
        "market__PRODUCE_RESOURCE",
        "FINISHED",
    ]
    assert {row["gm_name"] for row in rows} == {"town"}


def test_a_flow_filter_names_prefixed_actions(tmp_path: Path) -> None:
    gm = _town(
        tmp_path,
        [_Native("Alice"), _Native("Mod")],
        components={
            "resolve": {
                "built_in": "tool_calling",
                "params": {
                    "flow_action_filters": {"moderator": {"enabled_actions": ["feed__report_post"]}}
                },
            }
        },
        agent_flow_tags={"Mod": "moderator"},
    )

    assert gm.resolve_component.action_allowed("Mod", "feed__report_post")
    assert not gm.resolve_component.action_allowed("Mod", "market__PRODUCE_RESOURCE")
    assert gm.resolve_component.action_allowed("Alice", "market__PRODUCE_RESOURCE")


def test_a_filter_naming_an_unprefixed_action_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="report_post"):
        _town(
            tmp_path,
            _pair(),
            components={
                "resolve": {
                    "built_in": "tool_calling",
                    "params": {
                        "flow_action_filters": {"default": {"enabled_actions": ["report_post"]}}
                    },
                }
            },
        )


def test_empty_slots_run_every_backends_own_hooks(tmp_path: Path) -> None:
    gm = _town(tmp_path, _pair())
    gm.update(step=3, agents=_pair())
    gm.recorder.set_episode(3)

    assert {name: backend.current_episode() for name, backend in gm.backend.backends.items()} == {
        "feed": 3,
        "market": 3,
    }
    # The neutral defaults, given the whole set, which runs each backend's own hook.
    for component, name in [
        (gm.initialize_component, "AppInitializeGameMasterInitializer"),
        (gm.observe_component, "AppObservationComponent"),
        (gm.update_component, "AppUpdateComponent"),
    ]:
        assert type(component).__name__ == name
    assert gm.update_component._backend is gm.backend
    # The feed's own initialize created everyone's account.
    assert gm.backend.backends["feed"].count_committed_events(labels={"initialize"}) == 1


class _Nowhere(UpdateComponent):
    def __init__(self, *, backend: Any) -> None:
        super().__init__()
        self._backend = backend

    def update(self, *, step: int, agents: Sequence[Any], context: Any | None = None) -> None:
        self._backend.no_such_hook()


class _Optional(_Nowhere):
    def update(self, *, step: int, agents: Sequence[Any], context: Any | None = None) -> None:
        hook = getattr(self._backend, "no_such_hook", None)
        if hook is not None:
            hook()


class _Square(_Nowhere):
    def update(self, *, step: int, agents: Sequence[Any], context: Any | None = None) -> None:
        self._backend.backends["square"].update(step=step, agent_names=[])


def test_a_component_written_for_one_backend_gets_that_backend(tmp_path: Path) -> None:
    # A compose part naming no backend gets the one backend that has what it uses.
    gm = _town(
        tmp_path,
        _pair(),
        components={
            "resolve": {"built_in": "tool_calling"},
            "initialize": _parts({"built_in": "social_media"}, {"backend": "market"}),
            "observe": _parts(
                {"built_in": "timeline_every_turn"}, {"backend": "market", "built_in": "none"}
            ),
            "update": _parts({"built_in": "social_recommendation"}, {"backend": "market"}),
        },
    )
    feed = gm.backend.backends["feed"]
    assert gm.observe_component.parts[0]._backend is feed
    assert gm.update_component.parts[0].backend is feed
    assert gm.make_observation("Alice").startswith("STARTING SOCIAL MEDIA SESSION")
    flush_jsonl_writers()
    exposures = (tmp_path / "exposure_events.jsonl").read_text().splitlines()
    assert {json.loads(row)["backend"] for row in exposures} == {"feed"}


def test_every_backend_must_get_each_lifecycle_component(tmp_path: Path) -> None:
    # Alone in its slot, a feed-only initializer would leave the market unset-up.
    with pytest.raises(
        ValueError,
        match=r"initialize: SocialMediaGameMasterInitializer runs on backend\(s\) \['feed'\] "
        r"only, so this game master's backend\(s\) \['market'\] would get no initialize\. "
        r".*parts: \[\{backend: feed, <this slot>\}, \{backend: market\}\]",
    ):
        _town(tmp_path, _pair(), components={"initialize": {"built_in": "social_media"}})
    leaves_market = _parts({"backend": "feed", "built_in": "timeline_every_turn"})
    with pytest.raises(
        ValueError, match=r"no observe\. .*add a part for each: \{backend: market\}"
    ):
        _town(tmp_path, _pair(), components={"observe": leaves_market})
    # Hot-swapping one in is refused alike.
    gm = _town(tmp_path / "swap", _pair())
    with pytest.raises(ValueError, match="would get no observe"):
        gm.rebuild_component("observe", {"built_in": "timeline_every_turn"})


def test_a_backend_lacking_what_a_component_uses_fails_the_build(tmp_path: Path) -> None:
    nowhere = {"class_path": f"{_HERE}._Nowhere"}
    with pytest.raises(TypeError, match=r"_Nowhere cannot run .*'feed' \(TwitterLikeApp\) lacks"):
        _town(tmp_path, _pair(), components={"update": nowhere})
    with pytest.raises(TypeError, match=r"ResourceMarketApp lacks \['no_such_hook'\]"):
        ComponentGameMaster(
            name="solo",
            backend_config={"backend_type": "resource_market", "output_dir": str(tmp_path)},
            components={"update": nowhere},
        )
    with pytest.raises(TypeError, match=r"backends\['square'\], but its backends are"):
        _town(tmp_path, _pair(), components={"update": {"class_path": f"{_HERE}._Square"}})
    # A name read through getattr(backend, "x", default) or hasattr is optional.
    _town(tmp_path / "b", _pair(), components={"update": {"class_path": f"{_HERE}._Optional"}})


def test_a_component_two_backends_fit_is_ambiguous(tmp_path: Path) -> None:
    backends = {
        "feed": {"backend_type": "twitter_like", "output_dir": str(tmp_path / "feed")},
        "square": {"backend_type": "twitter_like", "output_dir": str(tmp_path / "square")},
    }
    with pytest.raises(TypeError, match=r"could run on backends \['feed', 'square'\]"):
        _town(
            tmp_path,
            _pair(),
            backends=backends,
            components={"observe": {"built_in": "timeline_every_turn"}},
        )


def test_the_set_names_its_backends_for_what_it_lacks(tmp_path: Path) -> None:
    gm = _town(tmp_path, _pair())
    with pytest.raises(AttributeError, match=r"several backends \(feed, market\).*get_timeline"):
        gm.backend.get_timeline("Alice")


def _parts(*parts: dict[str, Any]) -> dict[str, Any]:
    return {"built_in": "compose", "params": {"parts": list(parts)}}


def test_compose_parts_run_in_order_each_with_its_declared_roster(tmp_path: Path) -> None:
    agents = [*_pair(), _Native("Idle")]
    gm = _town(
        tmp_path,
        agents,
        components={
            "resolve": {"built_in": "tool_calling"},
            "update": _parts(
                {"class_path": f"{_HERE}._Rostered", "params": {"label": "active"}},
                {"class_path": f"{_HERE}._Rostered", "params": {"label": "all", "full": True}},
            ),
        },
    )
    _Rostered.rosters.clear()
    gm.update(step=1, agents=agents[:1])

    # The active roster for the first part, the full one for the part declaring it.
    assert _Rostered.rosters == {"active": ["Alice"], "all": ["Alice", "Zed", "Idle"]}


def test_compose_parts_each_get_the_backend_they_run_on(tmp_path: Path) -> None:
    gm = _town(
        tmp_path,
        _pair(),
        components={
            "resolve": {"built_in": "tool_calling"},
            "observe": _parts({"built_in": "timeline_every_turn"}, {"built_in": "app_observation"}),
        },
    )
    timeline, everything = gm.observe_component.parts
    assert timeline._backend is gm.backend.backends["feed"]
    assert everything._backend is gm.backend
    observation = gm.make_observation("Alice")
    assert observation.startswith("STARTING SOCIAL MEDIA SESSION")
    assert "[market]" in observation


def test_compose_differs_by_flow_like_any_component(tmp_path: Path) -> None:
    agents = [_Native("Alice"), _Native("Mod")]
    gm = _town(
        tmp_path,
        agents,
        cls=MultiFlowGameMaster,
        agent_flow_tags={"Mod": "moderator"},
        components={
            "resolve": {"built_in": "tool_calling"},
            "observe": {
                "built_in": "app_observation",
                "instances": {
                    "timeline": _parts(
                        {"built_in": "timeline_every_turn"},
                        {"backend": "market", "built_in": "none"},
                    )
                },
                "flow_map": {"moderator": "timeline"},
            },
        },
    )
    assert "[market]" in gm.make_observation("Alice")
    assert "[market]" not in gm.make_observation("Mod")


def test_compose_runs_listed_parts_on_a_single_backend(tmp_path: Path) -> None:
    agents = _pair()
    gm = ComponentGameMaster(
        name="solo",
        backend_config={"backend_type": "resource_market", "output_dir": str(tmp_path)},
        components={
            "update": _parts({}, {"class_path": f"{_HERE}._Rostered", "params": {"label": "extra"}})
        },
        agents=agents,
    )
    _Rostered.rosters.clear()
    gm.update(step=1, agents=agents)
    assert [type(part).__name__ for part in cast(Any, gm.update_component).parts] == [
        "AppUpdateComponent",
        "_Rostered",
    ]
    assert _Rostered.rosters == {"extra": ["Alice", "Zed"]}
    with pytest.raises(TypeError, match="must list the component slots it runs"):
        ComponentGameMaster(
            name="solo",
            backend_config={"backend_type": "resource_market", "output_dir": str(tmp_path)},
            components={"update": {"built_in": "compose"}},
            agents=agents,
        )


def test_compose_retunes_and_checkpoints_its_parts(tmp_path: Path) -> None:
    def build(root: Path) -> Any:
        return _town(
            root,
            _pair(),
            components={
                "resolve": {"built_in": "tool_calling"},
                "update": _parts({}, {"class_path": f"{_HERE}._Rostered"}),
            },
        )

    gm = build(tmp_path / "a")
    gm.update(step=1, agents=_pair())
    assert gm.set_component_params({"label": "renamed"}, role="update") == {"label"}
    state = json.loads(json.dumps(gm.get_state()))
    assert [part["state"] for part in state["components"]["update"]["parts"]] == [
        {},
        {"updates": 1},
    ]

    fresh = build(tmp_path / "b")
    fresh.set_state(state)
    assert fresh.update_component.parts[1].updates == 1
    assert gm.update_component.parts[1].label == "renamed"


@pytest.mark.parametrize("name", ["Feed", "feed_", "my__feed", "2feed"])
def test_backend_names_must_split_cleanly(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError, match="lowercase words"):
        _town(
            tmp_path,
            _pair(),
            backends={
                name: {"backend_type": "messaging", "output_dir": str(tmp_path / "a")},
                "market": {"backend_type": "resource_market", "output_dir": str(tmp_path / "m")},
            },
        )


def test_several_backends_round_trip_through_the_checkpoint(tmp_path: Path) -> None:
    gm = _town(tmp_path / "a", _pair())
    gm.resolve_action(
        "Alice", ActionOutput.from_tool_calls([("market__PRODUCE_RESOURCE", {"resource": "wood"})])
    )
    state = json.loads(json.dumps(gm.get_state()))

    fresh = _town(tmp_path / "b", _pair())
    fresh.set_state(state)

    assert fresh.recorder.state() == state["committed_events"]
    assert sorted(state["backends"]) == ["feed", "market"]
    assert fresh.make_observation("Alice") == gm.make_observation("Alice")


def test_a_checkpoint_must_hold_the_same_backends(tmp_path: Path) -> None:
    state = _town(tmp_path / "a", _pair()).get_state()
    del state["backends"]["feed"]
    with pytest.raises(ValueError, match="holds backends"):
        _town(tmp_path / "b", _pair()).set_state(state)


# ------------------------------------------------------------------ the whole run


def _town_config(tmp_path: Path) -> Any:
    from silisocs import compose_config

    cfg = compose_config(
        overrides=[
            "env=resource_market",
            "num_agents=2",
            "num_steps=2",
            "sim.llm.provider=scripted",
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
        "components": {"resolve": {"built_in": "tool_calling"}},
    }
    cfg.eval.probes.probes = {}
    OmegaConf.set_struct(cfg, True)
    return cfg


def test_several_backends_run_end_to_end(tmp_path: Path) -> None:
    from silisocs import load_run, run_simulation

    run_dir = Path(run_simulation(_town_config(tmp_path), output_dir=tmp_path / "run"))

    artifact = load_run(run_dir)
    assert {row.get("backend") for row in artifact.actions} >= {"feed", "market"}
    assert sorted(gm.name for gm in artifact.game_masters) == ["town.feed", "town.market"]
    harness_rows = list(artifact.iter_harness_events())
    assert {row["kind"] for row in harness_rows} >= {"tool_executed", "turn_completed"}
    assert all(row["ok"] for row in harness_rows if row["kind"] == "tool_executed")


def test_an_autonomous_budget_spans_the_backends(tmp_path: Path) -> None:
    from collections import Counter

    from silisocs import load_run, run_simulation

    cfg = _town_config(tmp_path)
    OmegaConf.set_struct(cfg, False)
    cfg.sim.engine.step = {"built_in": "autonomous", "params": {"actions_per_agent": 3}}
    OmegaConf.set_struct(cfg, True)
    run_dir = run_simulation(cfg, output_dir=tmp_path / "run")

    committed = Counter(
        (row["agent_name"], row["episode"])
        for row in load_run(run_dir).iter_harness_events()
        if row["kind"] == "tool_executed" and row["ok"]
    )
    # Each turn posts in the feed and produces in the market; one budget of three
    # committed actions per agent per episode covers both backends.
    assert set(committed.values()) == {3}
    assert len(committed) == 4  # two agents x two episodes


def test_a_game_master_takes_backend_or_backends(tmp_path: Path) -> None:
    from silisocs.runtime.construction.game_masters import build_game_masters

    cfg = _town_config(tmp_path)
    OmegaConf.set_struct(cfg, False)
    cfg.env.gm.backend = {"type": "messaging"}
    with pytest.raises(ValueError, match="both backend and backends"):
        build_game_masters(cfg)
    cfg.env.gm.backend = None
    cfg.env.gm.backends.feed.db = "x.db"
    with pytest.raises(ValueError, match=r"env\.gm\.backends\.feed: \['db'\]"):
        build_game_masters(cfg)
    del cfg.env.gm.backends.feed["db"]
    cfg.env.gm.backends.feed.components = {}
    with pytest.raises(ValueError, match=r"env\.gm\.backends\.feed: \['components'\]"):
        build_game_masters(cfg)


def test_a_post_goes_to_the_named_or_only_posting_backend(tmp_path: Path) -> None:
    from silisocs.environments.gm.backend_set import posting_backend
    from silisocs.runtime.types import ToolCall

    gm = _town(tmp_path, _pair())
    backend, qualify = posting_backend(gm)
    assert backend is gm.backend.backends["feed"]
    assert qualify(ToolCall("create_tweet", {"status": "x"})).name == "feed__create_tweet"
    with pytest.raises(ValueError, match="no backend 'square'"):
        posting_backend(gm, "square")


def test_inject_post_reaches_a_named_backend(tmp_path: Path) -> None:
    from silisocs.simulation_engines.interventions.base import InterventionContext
    from silisocs.simulation_engines.interventions.inject import _InjectPost

    gm = _town(tmp_path, _pair())
    ctx = InterventionContext(engine=None, game_masters=[gm], agents=_pair(), sim_roles={}, step=0)
    _InjectPost().apply({"gm": "town", "backend": "feed", "author": "Alice", "text": "News!"}, ctx)

    assert gm.backend.backends["feed"].count_committed_events(labels={"post"}, agent="Alice") == 1


def test_a_backend_belongs_to_one_game_master(tmp_path: Path) -> None:
    from silisocs.environments.backends.event_log import EventRecorder

    gm = _town(tmp_path, _pair())
    with pytest.raises(ValueError, match="belongs to one game master"):
        EventRecorder().attach(gm.backend.backends["market"])


def test_unresumable_checkpoints_are_warned_about_at_startup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from types import SimpleNamespace

    from silisocs.runtime.checkpointing import warn_unresumable

    snapshot = SimpleNamespace(provides_checkpoint_state=True)
    live = SimpleNamespace(provides_checkpoint_state=False)
    town = SimpleNamespace(
        name="town", backend=SimpleNamespace(backends={"feed": snapshot, "live": live})
    )
    whole = SimpleNamespace(name="whole", backend=SimpleNamespace(backends={"feed": snapshot}))

    def cfg(**checkpoint: Any) -> Any:
        restore = {"built_in": "social_action_event_replay"}
        return OmegaConf.create({"sim": {"checkpoint": {**checkpoint, "restore": restore}}})

    warn_unresumable(cfg(every_n_steps=None), [town])  # saves nothing: nothing to warn about
    warn_unresumable(cfg(every_n_steps=1), [whole])  # every backend has a snapshot
    assert not caplog.records
    warn_unresumable(cfg(explicit_steps=[3]), [town, whole])
    (record,) = caplog.records
    assert "cannot be resumed" in record.getMessage()
    assert "'town' combines several backends" in record.getMessage()
    assert "backend(s) ['live'] provide none" in record.getMessage()


def test_run_end_shuts_down_every_backend() -> None:
    from types import SimpleNamespace

    from silisocs.runtime.execution.session import _shutdown_backends

    stopped: list[str] = []
    members = {
        name: SimpleNamespace(shutdown=lambda name=name: stopped.append(name))
        for name in ("feed", "market")
    }
    town = SimpleNamespace(name="town", backend=SimpleNamespace(backends=members))
    solo = SimpleNamespace(
        name="solo",
        backend_type="twitter_like",
        backend=SimpleNamespace(shutdown=lambda: stopped.append("solo")),
    )
    _shutdown_backends([town, solo])
    assert stopped == ["feed", "market", "solo"]


class _SeedText:
    asked: ClassVar[list[str]] = []

    def get_seed_posts(self, *, agents: Sequence[Any], context: Any) -> dict[str, str]:
        _SeedText.asked = [agent.name for agent in agents]
        return {agent.name: f"hello from {agent.name}" for agent in agents}


def test_seed_posts_go_to_the_named_backend_and_skip_who_may_not_post(tmp_path: Path) -> None:
    from silisocs.initialization.simulation.runtime import SeedPostsSimulationInitializer

    backends = {
        "feed": {"backend_type": "twitter_like", "output_dir": str(tmp_path / "feed")},
        "forum": {"backend_type": "reddit_like", "output_dir": str(tmp_path / "forum")},
    }
    filters = {"moderator": {"enabled_actions": ["feed__report_post"]}}
    agents = [_Native("Alice"), _Native("Zed"), _Native("Mod")]
    gm = _town(
        tmp_path,
        agents,
        backends=backends,
        agent_flow_tags={"Mod": "moderator"},
        components={
            "resolve": {"built_in": "tool_calling", "params": {"flow_action_filters": filters}},
            "initialize": _parts(
                {"backend": "feed", "built_in": "social_media"},
                {"backend": "forum", "built_in": "social_media"},
            ),
        },
    )

    def seed(**params: Any) -> None:
        provider = cast(Any, _SeedText())
        SeedPostsSimulationInitializer(seed_post_provider=provider, **params).initialize(
            agents=cast(Any, agents),
            game_masters=[gm],
            model=cast(Any, None),
            context=InitializationContext(),
        )

    with pytest.raises(ValueError, match=r"2 backends that take posts \(\['feed', 'forum'\]\)"):
        seed()
    seed(backend="forum")
    # The moderator's flow may not post, so it is neither asked nor posted for.
    assert _SeedText.asked == ["Alice", "Zed"]
    assert gm.backend.backends["forum"].count_committed_events(labels={"post"}) == 2
    assert gm.backend.backends["feed"].count_committed_events(labels={"post"}) == 0
