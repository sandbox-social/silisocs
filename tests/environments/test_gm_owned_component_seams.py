"""The game master owns what every component shares (wave 4.5-4.7).

Custom action_prompt / resolve components subclassing only the public ABCs get the
harness Tool Bridge, the harness-turn short-circuit and per-flow action filters for
free; every built-in resolver reports ``ResolveReport.finished``; observe components
share one episode short-circuit; backends declare their observe params; retuning and
step-strategy swaps go through declared seams.
"""

from __future__ import annotations

from typing import Any

import pytest

from silisocs.agents.harness.bridge import ToolSurface
from silisocs.agents.harness.fake import FakeHarnessAgent
from silisocs.environments.backends.resource_market.app import ResourceMarketApp
from silisocs.environments.gm.components.base import (
    ActionPromptComponent,
    ObservationComponent,
    ResolveComponent,
)
from silisocs.environments.gm.components.factory import (
    ComponentWiring,
    build_component,
    build_role_components,
)
from silisocs.environments.gm.components.initialize import InitializationContext
from silisocs.environments.gm.components.observe import EpisodeObservation
from silisocs.environments.gm.components.resolve import execute_tool_calls
from silisocs.environments.gm.context import GameMasterContext
from silisocs.environments.gm.game_master import ComponentGameMaster, MultiFlowGameMaster
from silisocs.exceptions import ConfigurationError
from silisocs.runtime.language_models import ScriptedLanguageModel
from silisocs.runtime.types import (
    FINISH_TOKENS,
    HARNESS_TURN_KEY,
    ActionOutput,
    ActionSpec,
    OutputType,
    ResolveReport,
    ToolCall,
)
from silisocs.simulation_engines.policies.routers import BranchSpec
from silisocs.simulation_engines.policies.steps import FlowStepStrategy, MultiGMStepStrategy
from tests._game_master import recorded


class BarePrompt(ActionPromptComponent):
    """A custom action prompt knowing nothing about harnesses."""

    def action_prompt(self, agent_name: str) -> ActionSpec:
        return ActionSpec(prompt=f"act, {agent_name}", output_type=OutputType.TEXT)


class BareResolve(ResolveComponent):
    """A custom resolver knowing nothing about harnesses or flow filters."""

    calls: list[str] = []

    def resolve_action(self, agent_name: str, action: ActionOutput) -> str:
        type(self).calls.append(agent_name)
        return "custom resolved"


def _report(value: str) -> ResolveReport:
    assert isinstance(value, ResolveReport)
    return value


class _Native:
    def __init__(self, name: str) -> None:
        self.name = name


def _messaging_gm(tmp_path: Any, agents: list[Any], **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "name": "g",
        "backend_config": {"backend_type": "messaging", "output_dir": str(tmp_path)},
        "agents": agents,
        "components": {
            "initialize": {"built_in": "none"},
            "action_prompt": {"class_path": f"{__name__}.BarePrompt"},
            "resolve": {
                "class_path": f"{__name__}.BareResolve",
                "params": {"flow_action_filters": {"quiet": {"excluded_actions": ["BROADCAST"]}}},
            },
        },
        "agent_flow_tags": {"H": "quiet"},
        "action_mode": "generic",
    }
    kwargs.update(overrides)
    return ComponentGameMaster(**kwargs)


def test_custom_components_get_harness_surface_filter_and_short_circuit(tmp_path: Any) -> None:
    harness = FakeHarnessAgent(ScriptedLanguageModel(), name="H")
    gm = _messaging_gm(tmp_path, [harness, _Native("N")])

    spec = gm.action_prompt("H")
    surface = spec.extra_args["tool_surface"]
    assert isinstance(surface, ToolSurface)
    assert spec.prompt == "act, H"
    # The custom resolve never declared flow_action_filters; the GM bound it anyway.
    assert "BROADCAST" not in surface.tool_names()
    assert not gm.resolve_component.action_allowed("H", "BROADCAST")
    assert gm.resolve_component.action_allowed("N", "BROADCAST")
    assert "tool_surface" not in gm.action_prompt("N").extra_args

    BareResolve.calls = []
    output = harness.act(spec)
    assert _report(gm.resolve_action("H", output)).finished is True
    assert BareResolve.calls == []  # short-circuited before the custom resolver
    assert gm.resolve_action("N", ActionOutput.from_text("hi")) == "custom resolved"
    assert BareResolve.calls == ["N"]


def _multiflow_gm(tmp_path: Any, agents: list[Any]) -> MultiFlowGameMaster:
    return MultiFlowGameMaster(
        name="g",
        backend_config={"backend_type": "messaging", "output_dir": str(tmp_path)},
        agents=agents,
        components={"initialize": {"built_in": "none"}},
        action_mode="generic",
    )


def test_harness_payload_short_circuits_on_multiflow_gm(tmp_path: Any) -> None:
    gm = _multiflow_gm(tmp_path, [FakeHarnessAgent(ScriptedLanguageModel(), name="H")])
    payload = {HARNESS_TURN_KEY: {"tool_calls": 3, "failures": 1}}
    report = _report(
        gm.resolve_action("H", ActionOutput(output_type=OutputType.TEXT, structured=payload))
    )
    assert (report.finished, report.committed, report.attempted) == (True, 2, 3)


def test_a_native_agent_cannot_forge_a_harness_turn(tmp_path: Any) -> None:
    """Only an agent that declared ``wants_tool_surface`` has a Tool Bridge to report on;
    the same payload from a native agent is ordinary structured output for its resolver.
    """
    gm = _multiflow_gm(tmp_path, [_Native("N")])
    payload = {HARNESS_TURN_KEY: {"tool_calls": 3, "failures": 0}}
    report = _report(
        gm.resolve_action("N", ActionOutput(output_type=OutputType.TEXT, structured=payload))
    )
    assert report.committed in (None, 0)
    assert gm.backend.count_committed_events() == 0


def test_a_harness_finish_call_is_not_a_committed_action(tmp_path: Any) -> None:
    gm = _multiflow_gm(tmp_path, [FakeHarnessAgent(ScriptedLanguageModel(), name="H")])
    executed = [
        {"name": "BROADCAST", "ok": True},
        {"name": "SEND", "ok": False},
        {"name": "FINISHED", "ok": True},
    ]
    payload = {HARNESS_TURN_KEY: {"executed": executed, "tool_calls": 3, "failures": 1}}
    report = _report(
        gm.resolve_action("H", ActionOutput(output_type=OutputType.TEXT, structured=payload))
    )
    assert (report.finished, report.committed, report.attempted) == (True, 1, 2)


# ------------------------------------------------------------ ResolveReport.finished


def _context(backend: Any, names: tuple[str, ...] = ("Alice",)) -> GameMasterContext:
    agents = tuple(_Native(name) for name in names)
    return GameMasterContext(
        gm_name="g",
        backend=backend,
        agents=agents,
        agent_names=names,
        agent_flow_tags={},
    )


@pytest.fixture
def market() -> Any:
    app = recorded(ResourceMarketApp(resources=["grain"]))
    app.initialize(["Alice"])
    return app


@pytest.mark.parametrize(
    ("text", "finished"),
    [
        ("ACTION: FINISHED", True),
        ("FINISHED", True),
        ("ACTION: INSPECT_MARKET", False),
        ("", False),
    ],
)
def test_generic_resolve_reports_finished(market: Any, text: str, finished: bool) -> None:
    resolve = build_component(
        "resolve", {"built_in": "generic_action"}, ComponentWiring(_context(market))
    )
    assert (
        _report(resolve.resolve_action("Alice", ActionOutput.from_text(text))).finished is finished
    )


def test_tool_calling_resolve_reports_finished_among_other_calls(market: Any) -> None:
    resolve = build_component(
        "resolve", {"built_in": "tool_calling"}, ComponentWiring(_context(market))
    )
    calls = [ToolCall("FINISHED", {})]
    assert (
        _report(resolve.resolve_action("Alice", ActionOutput.from_tool_calls(calls))).finished
        is True
    )
    mixed = [ToolCall("INSPECT_MARKET", {}), ToolCall("FINISHED", {})]
    assert (
        _report(resolve.resolve_action("Alice", ActionOutput.from_tool_calls(mixed))).finished
        is True
    )
    only = [ToolCall("INSPECT_MARKET", {})]
    assert (
        _report(resolve.resolve_action("Alice", ActionOutput.from_tool_calls(only))).finished
        is False
    )


def test_finish_tokens_are_the_backend_control_action() -> None:
    assert "FINISHED" in FINISH_TOKENS


def test_flow_filter_rejection_is_not_finished(market: Any) -> None:
    resolve = build_component(
        "resolve",
        {
            "built_in": "generic_action",
            "params": {
                "flow_action_filters": {"default": {"excluded_actions": ["PRODUCE_RESOURCE"]}}
            },
        },
        ComponentWiring(_context(market)),
    )
    report = _report(
        resolve.resolve_action("Alice", ActionOutput.from_text("ACTION: PRODUCE_RESOURCE"))
    )
    assert "not permitted" in report and report.finished is False
    # Finish is never filtered, so a restricted flow can always end its turn.
    assert resolve.action_allowed("Alice", "FINISHED")


# ------------------------------------------------------------ observe base + params


def test_observe_default_short_circuits_no_flow(market: Any) -> None:
    context = GameMasterContext(
        gm_name="g",
        backend=market,
        agents=(_Native("Alice"),),
        agent_names=("Alice",),
        agent_flow_tags={"Alice": "fixed_pre"},
    )
    # No injected fixed_pre default: only configured flows see "EPISODE: <n>".
    assert (
        not build_component("observe", None, ComponentWiring(context))
        .make_observation("Alice")
        .startswith("EPISODE")
    )
    configured = build_component(
        "observe",
        {"params": {"episode_observation_flows": ["fixed_pre"]}},
        ComponentWiring(context),
    )
    assert configured.make_observation("Alice") == "EPISODE: 0"


class _EpisodeFollower(_Native):
    wants_episode_observation = True


class _CountingObserve(ObservationComponent):
    calls: list[str] = []

    def make_observation(self, agent_name: str) -> str:
        type(self).calls.append(agent_name)
        return f"custom view for {agent_name}"


def test_agents_declaring_episode_observation_get_it_from_any_observe(tmp_path: Any) -> None:
    """A declared capability, not a flow name: FixedAgent observes ``EPISODE: <n>``."""
    from silisocs.agents.base_agent import Agent
    from silisocs.agents.fixed import FixedAgent

    assert Agent.wants_episode_observation is False
    assert FixedAgent.wants_episode_observation is True
    _CountingObserve.calls = []
    gm = _messaging_gm(
        tmp_path,
        [_EpisodeFollower("F"), _Native("N")],
        components={
            "initialize": {"built_in": "none"},
            "observe": {"class_path": f"{__name__}._CountingObserve"},
        },
        agent_flow_tags={"F": "default", "N": "default"},
    )
    gm.recorder.set_episode(3)
    assert gm.make_observation("F") == "EPISODE: 3"
    assert gm.make_observation("N") == "custom view for N"
    assert _CountingObserve.calls == ["N"]
    # The fixed timeline default on a social backend serves it too (was the silent drift).
    social = ComponentGameMaster(
        name="s",
        backend_config={"backend_type": "twitter_like", "output_dir": str(tmp_path / "s")},
        agents=[FixedAgent(name="Wire", fixed_action_plan={0: []})],
        components={"initialize": {"built_in": "none"}},
        agent_flow_tags={"Wire": "fixed_pre"},
    )
    assert social.make_observation("Wire") == "EPISODE: 0"
    assert social.observation_is_lock_free("Wire")
    social.backend.shutdown()


def test_episode_only_serves_the_listed_flows(market: Any) -> None:
    component = EpisodeObservation(
        backend=market, agent_flow_tags={"A": "pre"}, episode_observation_flows=["pre"]
    )
    assert component.make_observation("A") == "EPISODE: 0"
    assert component.make_observation("B") == ""
    assert EpisodeObservation(backend=market).make_observation("B") == "EPISODE: 0"
    with pytest.raises(TypeError, match="episode_observation_flow"):
        EpisodeObservation(backend=market, episode_observation_flow="pre")  # type: ignore[call-arg]


def test_app_observation_params_are_checked_against_backend_observe(market: Any) -> None:
    component = build_component(
        "observe",
        {"built_in": "app_observation", "params": {"limit": 2}},
        ComponentWiring(_context(market)),
    )
    assert "Alice" in component.make_observation("Alice")
    with pytest.raises(ConfigurationError, match="limt"):
        build_component(
            "observe",
            {"built_in": "app_observation", "params": {"limt": 2}},
            ComponentWiring(_context(market)),
        )


def test_custom_observe_subclass_inherits_the_short_circuit(market: Any) -> None:
    from silisocs.environments.gm.components.observe import (
        ObservationComponent as NativeObservation,
    )

    class _Custom(NativeObservation):
        def observe_agent(self, agent_name: str, flow: str) -> str:
            return f"{agent_name}@{flow}"

    component = _Custom(
        backend=market, agent_flow_tags={"A": "pre"}, episode_observation_flows=["pre"]
    )
    assert isinstance(component, ObservationComponent)
    assert (component.make_observation("A"), component.make_observation("B")) == (
        "EPISODE: 0",
        "B@default",
    )


# ------------------------------------------------------------ factory table


def test_unknown_built_in_names_the_config_path(tmp_path: Any) -> None:
    with pytest.raises(ConfigurationError, match=r"env\.gm\.components\.observe\.built_in"):
        _messaging_gm(
            tmp_path,
            [],
            components={"initialize": {"built_in": "none"}, "observe": {"built_in": "nope"}},
        )


def test_instance_errors_name_the_instance_path(market: Any) -> None:
    with pytest.raises(ConfigurationError, match=r"observe\.instances\.bad\.built_in"):
        build_role_components(
            "observe",
            {"instances": {"bad": {"built_in": "nope"}}},
            ComponentWiring(_context(market)),
        )


def test_params_may_not_shadow_runtime_kwargs(market: Any) -> None:
    with pytest.raises(ConfigurationError, match="supplied by the runtime"):
        build_component(
            "observe",
            {"built_in": "app_observation", "params": {"backend": None}},
            ComponentWiring(_context(market)),
        )


def test_fixed_order_sequence_is_a_plain_param(market: Any) -> None:
    component = build_component(
        "next_acting",
        {"built_in": "fixed_order", "params": {"sequence": ["B", "A"]}},
        ComponentWiring(_context(market, ("A", "B"))),
    )
    assert component.select_acting(["A", "B"], step=0) == ["B"]


# ------------------------------------------------------------ retuning + step seams


def test_set_component_params_honours_runtime_tunable_and_role(tmp_path: Any) -> None:
    gm = ComponentGameMaster(
        name="g",
        backend_config={"backend_type": "twitter_like", "output_dir": str(tmp_path)},
        components={
            "initialize": {"built_in": "none"},
            "observe": {"built_in": "timeline_every_turn"},
        },
    )
    assert gm.set_component_params({"timeline_mode": "pure_recsys"}, role="update") == set()
    assert gm.set_component_params({"timeline_mode": "pure_recsys"}, role="observe") == {
        "timeline_mode"
    }
    assert getattr(gm.observe_component, "_timeline_mode") == "pure_recsys"  # noqa: B009
    assert gm.set_component_params({"not_declared": 1}) == set()
    gm.backend.shutdown()


def test_step_strategy_setters_replace_rather_than_mutate() -> None:
    shared: dict[str, Any] = {}
    flow = FlowStepStrategy(flow_turn_policies=shared)
    policy = object()
    flow.set_flow_turn_policy("burst", policy)  # type: ignore[arg-type]
    assert flow.flow_turn_policies == {"burst": policy} and shared == {}

    branch = BranchSpec(choices=("a", "b"), router_slot={}, router=lambda *a: {})
    chains = {"pick": ["pre", branch]}
    multi = MultiGMStepStrategy(flow_chains=chains)

    def router(*args: Any) -> dict[str, str]:
        return {}

    multi.set_branch_router("pick", router)
    assert multi.flow_chains["pick"][1].router is router
    assert chains["pick"][1] is branch
    with pytest.raises(ValueError, match="no branch chain"):
        multi.set_branch_router("ghost", router)


def test_a_component_without_its_own_init_refuses_any_param(tmp_path: Any) -> None:
    """BaseComponent takes no params, so a typo on a bare custom class fails at build."""
    with pytest.raises(ConfigurationError, match="tpyo"):
        _messaging_gm(
            tmp_path,
            [],
            components={
                "initialize": {"built_in": "none"},
                "resolve": {"class_path": f"{__name__}.BareResolve", "params": {"tpyo": 1}},
            },
        )
    with pytest.raises(TypeError):
        BareResolve(backend=None)  # type: ignore[call-arg]


# ------------------------------------------------------------ harness calls go through resolve


class OneBroadcastEach(ResolveComponent):
    """A stateful rule: each agent may broadcast once. Records whether it ran locked."""

    consumes_tool_calls = True
    gm: Any = None
    ran_locked: list[bool] = []

    def __init__(self, *, backend: Any = None) -> None:
        super().__init__()
        self._backend = backend
        self._spoken: set[str] = set()

    def resolve_action(self, agent_name: str, action: ActionOutput) -> str:
        type(self).ran_locked.append(type(self).gm.turn_lock.locked())
        if agent_name in self._spoken:
            return ResolveReport("You already spoke this episode.", committed=0, attempted=1)
        self._spoken.add(agent_name)
        return execute_tool_calls(self, self._backend, agent_name, action)


def test_a_resolver_rule_binds_a_harness_agent_mid_turn(tmp_path: Any) -> None:
    harness = FakeHarnessAgent(ScriptedLanguageModel(), name="H")
    gm = _messaging_gm(
        tmp_path,
        [harness],
        components={
            "initialize": {"built_in": "app_initialize"},
            "resolve": {"class_path": f"{__name__}.OneBroadcastEach"},
        },
        tool_calling_mode="single",
    )
    gm.initialize(agents=[harness], context=InitializationContext())
    OneBroadcastEach.gm, OneBroadcastEach.ran_locked = gm, []

    surface = gm.action_prompt("H").extra_args["tool_surface"]
    first = surface.execute("BROADCAST", {"text": "one"})
    second = surface.execute("BROADCAST", {"text": "two"})

    assert (first.ok, second.ok) == (True, False)
    assert second.result == "You already spoke this episode."
    assert OneBroadcastEach.ran_locked == [True, True]
    assert gm.backend.count_committed_events() == 1
    assert not gm.turn_lock.locked()
