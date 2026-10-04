"""Regression tests for the engine layer: executors, scheduling, turns, routers.

Covers: the asyncio executor's helper-thread capacity, duplicate acting names,
empty-output turn termination, peak ``requested_workers`` telemetry, branch
telemetry counting only resolved turns, staged-vs-concurrent router-failure parity,
intervention target validation, router weight validation, and strict engine
construction.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any

import pytest
from omegaconf import OmegaConf

from silisocs.runtime.concurrency import EventLoopThread
from silisocs.runtime.construction.engines import build_engine
from silisocs.runtime.telemetry import SimMetricsCollector
from silisocs.runtime.types import ActionOutput, ActionSpec, OutputType
from silisocs.simulation_engines.base_engines import RuntimeEngine
from silisocs.simulation_engines.interventions import InterventionSchedule
from silisocs.simulation_engines.policies.routers import RandomChoiceRouter, RouteInfo
from silisocs.simulation_engines.policies.steps import (
    MultiGMStagedStepStrategy,
    MultiGMStepStrategy,
)
from silisocs.simulation_engines.policies.turns import FixedCountTurnPolicy, OpenEndedTurnPolicy


class _Agent:
    def __init__(self, name: str, outputs: list[str] | None = None) -> None:
        self.name = name
        self.outputs = list(outputs or ["post"])
        self.acted = 0

    def observe(self, observation: str) -> None:
        del observation

    def act(self, action_spec: ActionSpec) -> ActionOutput:
        del action_spec
        text = self.outputs[min(self.acted, len(self.outputs) - 1)]
        self.acted += 1
        return ActionOutput.from_text(text)


class _GM:
    def __init__(
        self, name: str, selected: list[str] | None = None, tags: dict[str, str] | None = None
    ) -> None:
        self.name = name
        self.selected = selected
        self.agent_flow_tags = tags or {}
        self.resolved: list[str] = []

    def update(self, *, step: int, agents: list[Any], context: Any = None) -> None:
        del step, agents, context

    def acting_agents(self, candidates: list[Any]) -> list[str]:
        names = [agent.name for agent in candidates]
        return names if self.selected is None else [n for n in self.selected if n in names]

    def action_prompt(self, agent_name: str) -> ActionSpec:
        return ActionSpec(prompt=agent_name, output_type=OutputType.TEXT)

    def make_observation(self, agent_name: str) -> str:
        return ""

    def resolve_action(self, agent_name: str, action: ActionOutput) -> str:
        self.resolved.append(agent_name)
        return f"ok:{agent_name}"


def _step(engine: RuntimeEngine, gms: list[_GM], agents: list[_Agent]) -> Any:
    try:
        return engine.run_step(step_index=0, game_masters=gms, agents=agents, verbose=False)
    finally:
        engine.close()


# ------------------------------------------------------------------ executors


def test_event_loop_helper_threads_grow_to_requested_capacity() -> None:
    # 40 blocking to_thread calls that all wait on each other only finish if the
    # loop's helper pool holds 40 threads (asyncio's default caps at 32).
    runner = EventLoopThread()
    workers = 40
    barrier = threading.Barrier(workers, timeout=10)
    try:
        runner.ensure_thread_capacity(workers)

        async def all_at_once() -> None:
            await asyncio.gather(*(asyncio.to_thread(barrier.wait) for _ in range(workers)))

        runner.submit(all_at_once()).result(timeout=20)
    finally:
        runner.shutdown()
    assert not runner.alive


def test_asyncio_turn_that_cancels_itself_is_isolated() -> None:
    class _CancellingPolicy:
        name = "cancelling"

        async def run_async(self, **kwargs: Any) -> str:
            raise asyncio.CancelledError

    SimMetricsCollector.reset()
    engine = RuntimeEngine(executor="asyncio", turn_policy=_CancellingPolicy())  # type: ignore[arg-type]
    result = _step(engine, [_GM("gm")], [_Agent("a"), _Agent("b")])
    assert result.failed_turns == ("gm::a", "gm::b")
    assert SimMetricsCollector.get().counter("agent_turn_failures") == 2


def test_threads_turn_raising_cancelled_error_is_isolated() -> None:
    # A thread-pool future re-raises asyncio.CancelledError (a BaseException)
    # verbatim; it must be a counted turn failure there too, not abort the step.
    class _CancellingPolicy:
        name = "cancelling"

        def run(self, **kwargs: Any) -> str:
            if kwargs["agent"].name == "a":
                raise asyncio.CancelledError
            return "ok"

    SimMetricsCollector.reset()
    engine = RuntimeEngine(turn_policy=_CancellingPolicy())  # type: ignore[arg-type]
    result = _step(engine, [_GM("gm")], [_Agent("a"), _Agent("b")])
    assert result.failed_turns == ("gm::a",)
    assert SimMetricsCollector.get().counter("agent_turn_failures") == 1


def test_threads_executor_reuses_its_pool_across_steps() -> None:
    engine = RuntimeEngine()
    gm, agents = _GM("gm"), [_Agent("a"), _Agent("b")]
    try:
        engine.run_step(step_index=0, game_masters=[gm], agents=agents, verbose=False)
        first = engine._executor._pool  # type: ignore[union-attr]
        engine.run_step(step_index=1, game_masters=[gm], agents=agents, verbose=False)
        assert engine._executor._pool is first  # type: ignore[union-attr]
    finally:
        engine.close()
    assert sorted(gm.resolved) == ["a", "a", "b", "b"]


# ------------------------------------------------------------------ scheduling


def test_duplicate_acting_agent_raises() -> None:
    gm = _GM("gm", selected=["a", "a"])
    candidates: list[Any] = [_Agent("a")]
    with pytest.raises(ValueError, match="selected agent 'a' more than once"):
        RuntimeEngine().selected_turns(game_master=gm, candidate_agents=candidates)


def test_requested_workers_is_the_peak_on_every_path() -> None:
    agents = [_Agent("a"), _Agent("b"), _Agent("c")]
    serial = _step(RuntimeEngine(), [_GM("gm")], agents)
    assert serial.requested_workers == 3  # one batch of three concurrent turns

    tags = {"a": "fa", "b": "fb", "c": "fb"}
    strategy = MultiGMStepStrategy(flow_order=(), flow_chains={"fa": ["g1"], "fb": ["g1", "g2"]})
    concurrent = _step(
        RuntimeEngine(step_strategy=strategy),
        [_GM("g1", tags=tags), _GM("g2")],
        agents,
    )
    # fa's widest stage (1) + fb's widest stage (2) can overlap.
    assert concurrent.requested_workers == 3


def _branch_engine(strategy_cls: type[MultiGMStepStrategy], router: Any) -> RuntimeEngine:
    from silisocs.simulation_engines.policies.routers import BranchSpec

    chains = {
        "fa": [BranchSpec(choices=("g1", "g2"), router=router)],
        "fb": ["g1", "g2"],
    }
    return RuntimeEngine(step_strategy=strategy_cls(flow_order=(), flow_chains=chains))


def test_branch_counts_only_turns_the_chosen_gm_selects() -> None:
    def to_g2(agents: Any, gms: Any, ctx: Any) -> dict[str, str]:
        return {agent.name: "g2" for agent in agents}

    tags = {"a": "fa", "b": "fb"}
    # g2 never selects "a", so the branch resolves to no turn for it.
    gms = [_GM("g1", tags=tags), _GM("g2", selected=["b"])]
    result = _step(_branch_engine(MultiGMStepStrategy, to_g2), gms, [_Agent("a"), _Agent("b")])
    assert result.active_agent_names == ("b",)


@pytest.mark.parametrize("strategy_cls", [MultiGMStepStrategy, MultiGMStagedStepStrategy])
def test_broken_router_fails_the_step_after_other_flows_finish(
    strategy_cls: type[MultiGMStepStrategy],
) -> None:
    def broken(agents: Any, gms: Any, ctx: Any) -> dict[str, str]:
        raise RuntimeError("router exploded")

    tags = {"a": "fa", "b": "fb"}
    g1, g2 = _GM("g1", tags=tags), _GM("g2")
    with pytest.raises(RuntimeError, match="router exploded"):
        _step(_branch_engine(strategy_cls, broken), [g1, g2], [_Agent("a"), _Agent("b")])
    # The healthy flow ran its whole chain on both traversals.
    assert g1.resolved == ["b"] and g2.resolved == ["b"]


def test_routing_calls_share_one_bound_across_concurrent_flows() -> None:
    from silisocs.simulation_engines.scheduling import _bounded_calls

    run_calls = _bounded_calls(2)
    lock, active, peak = threading.Lock(), [0], [0]

    def call() -> int:
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.02)
        with lock:
            active[0] -= 1
        return 1

    # Two flows routing at once, four agents each: at most two calls in flight overall.
    flows = [
        threading.Thread(target=run_calls, args=({str(i): call for i in range(4)},))
        for _ in range(2)
    ]
    for flow in flows:
        flow.start()
    for flow in flows:
        flow.join()
    assert peak[0] == 2


def test_engine_hands_routers_the_phase_bounded_runner() -> None:
    seen: list[Any] = []

    def to_g1(agents: Any, gms: Any, ctx: Any) -> dict[str, str]:
        seen.append(ctx.run_calls({agent.name: (lambda: "g1") for agent in agents}))
        return {agent.name: "g1" for agent in agents}

    tags = {"a": "fa", "b": "fb"}
    gms = [_GM("g1", tags=tags), _GM("g2")]
    _step(_branch_engine(MultiGMStepStrategy, to_g1), gms, [_Agent("a"), _Agent("b")])
    assert seen == [{"a": "g1"}]


# ------------------------------------------------------------------ turn policies


@pytest.mark.parametrize(
    "policy", [FixedCountTurnPolicy(count=3), OpenEndedTurnPolicy(max_actions=3)]
)
def test_empty_output_ends_the_turn(policy: Any) -> None:
    agent = _Agent("a", outputs=["post", ""])
    result = _step(RuntimeEngine(turn_policy=policy), [_GM("gm")], [agent])
    assert agent.acted == 2  # not re-prompted after the empty output
    assert not result.degraded


def test_structured_output_counts_as_an_action() -> None:
    class _Structured(_Agent):
        def act(self, action_spec: ActionSpec) -> ActionOutput:
            self.acted += 1
            return ActionOutput.structured_response({"move": "cooperate"})

    agent = _Structured("a")
    _step(RuntimeEngine(turn_policy=FixedCountTurnPolicy(count=3)), [_GM("gm")], [agent])
    assert agent.acted == 3


# ------------------------------------------------------------------ interventions


def _schedule(actions: list[dict[str, Any]], at_step: int = 1) -> InterventionSchedule:
    return InterventionSchedule.parse({"interventions": [{"at_step": at_step, "actions": actions}]})


def test_intervention_naming_an_unknown_agent_fails_before_the_run() -> None:
    schedule = _schedule([{"kind": "ban_agents", "agents": ["alice", "bobb"]}])
    with pytest.raises(ValueError, match=r"unknown agent\(s\) \['bobb'\]"):
        schedule.validate_targets(agent_names=["alice", "bob"], max_steps=5)
    schedule.validate_targets(agent_names=["alice", "bobb"], max_steps=5)


class _LoopIgnoringInterventions:
    """A custom LoopStrategy that never calls the intervention helpers."""

    name = "custom_loop"

    def run(self, **kwargs: Any) -> None:
        del kwargs


def test_a_loop_that_never_drives_the_schedule_fails_the_run() -> None:
    engine = RuntimeEngine(
        loop_strategy=_LoopIgnoringInterventions(),  # type: ignore[arg-type]
        interventions=_schedule([{"kind": "broadcast_observation", "text": "hi"}]),
    )
    with pytest.raises(RuntimeError, match="custom_loop"):
        engine.run_loop(
            game_masters=[],
            agents=[],
            max_steps=3,
            start_step=0,
            verbose=False,
            checkpoint_callback=None,
        )


def test_a_loop_without_a_schedule_is_not_checked() -> None:
    engine = RuntimeEngine(loop_strategy=_LoopIgnoringInterventions())  # type: ignore[arg-type]
    engine.run_loop(
        game_masters=[],
        agents=[],
        max_steps=3,
        start_step=0,
        verbose=False,
        checkpoint_callback=None,
    )


def test_intervention_past_the_horizon_warns(caplog: pytest.LogCaptureFixture) -> None:
    schedule = _schedule([{"kind": "broadcast_observation", "text": "hi"}], at_step=9)
    with caplog.at_level(logging.WARNING):
        schedule.validate_targets(agent_names=[], max_steps=5)
    assert "never fires" in caplog.text


def test_random_router_rejects_weights_for_non_choices() -> None:
    router = RandomChoiceRouter(weights={"gm_a": 2.0, "gm_typo": 1.0})
    agents: list[Any] = [_Agent("a")]
    with pytest.raises(ValueError, match="gm_typo"):
        router(agents, {"gm_a": object(), "gm_b": object()}, RouteInfo("f", 0, 0))


def test_agent_choice_router_keeps_candidate_order() -> None:
    from silisocs.simulation_engines.policies.routers import AgentChoiceRouter

    class _Chooser(_Agent):
        def act(self, action_spec: ActionSpec) -> ActionOutput:
            return ActionOutput.from_text("gm_b" if self.name.endswith("b") else "gm_a")

    agents: list[Any] = [_Chooser(name) for name in ("x_a", "y_b", "z_a")]
    route = AgentChoiceRouter()(agents, {"gm_a": None, "gm_b": None}, RouteInfo("f", 0, 0))
    assert list(route.items()) == [("x_a", "gm_a"), ("y_b", "gm_b"), ("z_a", "gm_a")]


# ------------------------------------------------------------------ construction


def _engine_cfg(**engine: Any) -> Any:
    return OmegaConf.create({"sim": {"engine": engine}})


class _CustomEngine(RuntimeEngine):
    def __init__(self, *, tick: int, seed: int = 0) -> None:
        super().__init__(seed=seed)
        self.tick = tick


def test_custom_engine_receives_strict_params() -> None:
    path = f"{__name__}._CustomEngine"
    engine = build_engine(_engine_cfg(class_path=path, params={"tick": 3}))
    assert engine.tick == 3
    with pytest.raises(ValueError, match="tok"):
        build_engine(_engine_cfg(class_path=path, params={"tick": 3, "tok": 1}))


def test_builtin_engine_rejects_params() -> None:
    with pytest.raises(ValueError, match="only for a custom engine"):
        build_engine(_engine_cfg(params={"tick": 3}))


@pytest.mark.parametrize("built_in", ["base", "sequential"])
def test_flow_turn_policies_without_flow_grouping_fail_at_build(built_in: str) -> None:
    cfg = _engine_cfg(
        step={
            "built_in": built_in,
            "params": {"flow_turn_policies": {"x": {"built_in": "open_ended"}}},
        }
    )
    with pytest.raises(ValueError, match="would be ignored"):
        build_engine(cfg)


# ------------------------------------------------------------------ finalize hook


class _FinalizingBackend:
    def __init__(self) -> None:
        self.finalized = 0

    def finalize(self) -> None:
        self.finalized += 1


class _RaisingLoop:
    name = "raising_loop"

    def run(self, **kwargs: Any) -> None:
        del kwargs
        raise RuntimeError("mid-loop failure")


def test_run_loop_finalizes_every_backend_once_after_the_loop() -> None:
    backend = _FinalizingBackend()
    with_hook = _GM("game")
    with_hook.backend = backend  # type: ignore[attr-defined]
    without_hook = _GM("plain")
    without_hook.backend = object()  # type: ignore[attr-defined]
    no_backend = _GM("bare")  # a duck-typed GM with no backend at all

    RuntimeEngine(loop_strategy=_LoopIgnoringInterventions()).run_loop(  # type: ignore[arg-type]
        game_masters=[with_hook, without_hook, no_backend],
        agents=[],
        max_steps=2,
        start_step=0,
        verbose=False,
        checkpoint_callback=None,
    )
    assert backend.finalized == 1


def test_run_loop_does_not_finalize_when_the_loop_fails() -> None:
    backend = _FinalizingBackend()
    gm = _GM("game")
    gm.backend = backend  # type: ignore[attr-defined]
    with pytest.raises(RuntimeError, match="mid-loop failure"):
        RuntimeEngine(loop_strategy=_RaisingLoop()).run_loop(  # type: ignore[arg-type]
            game_masters=[gm],
            agents=[],
            max_steps=2,
            start_step=0,
            verbose=False,
            checkpoint_callback=None,
        )
    assert backend.finalized == 0
