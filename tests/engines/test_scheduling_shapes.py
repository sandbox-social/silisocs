"""Characterization of the three ``SchedulingMixin`` execution shapes.

Pins what the per-traversal tests leave open: how a resolved branch's per-GM groups
drain (one at a time on the serial path, together elsewhere), that a failing chain
stops only itself, which error wins when several chains fail, the staged path's
router order, the peak ``requested_workers`` with a prefix and a branch, and the
direct-call edge cases of the public methods — under both executors.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from silisocs.runtime.types import ActionOutput, ActionSpec, OutputType
from silisocs.simulation_engines.base_engines import RuntimeEngine
from silisocs.simulation_engines.policies.routers import BranchSpec
from silisocs.simulation_engines.policies.steps import (
    MultiGMSerialStepStrategy,
    MultiGMStagedStepStrategy,
    MultiGMStepStrategy,
)
from silisocs.simulation_engines.runtime_base import BranchHop, StepBatch

_EXECUTORS = ["threads", "asyncio"]
_GROUPED = [MultiGMStepStrategy, MultiGMStagedStepStrategy]


class _Agent:
    def __init__(self, name: str, *, delay: float = 0.0, barrier: Any = None) -> None:
        self.name = name
        self._delay = delay
        self._barrier = barrier

    def observe(self, observation: str) -> None:
        del observation

    def act(self, action_spec: ActionSpec) -> ActionOutput:
        if self._barrier is not None:
            self._barrier.wait()
        time.sleep(self._delay)
        return ActionOutput.from_text(action_spec.prompt)


class _GM:
    def __init__(self, name: str, log: list[str], tags: dict[str, str] | None = None) -> None:
        self.name = name
        self.agent_flow_tags = tags or {}
        self._log = log

    def update(self, *, step: int, agents: list[Any], context: Any = None) -> None:
        del step, agents, context

    def acting_agents(self, candidates: list[Any]) -> list[str]:
        return [agent.name for agent in candidates]

    def action_prompt(self, agent_name: str) -> ActionSpec:
        return ActionSpec(prompt=agent_name, output_type=OutputType.TEXT)

    def make_observation(self, agent_name: str) -> str:
        return ""

    def resolve_action(self, agent_name: str, action: ActionOutput) -> str:
        del action
        self._log.append(f"{self.name}:{agent_name}")
        return "ok"


def _split(agents: Any, gms: Any, ctx: Any) -> dict[str, str]:
    """Route the first half of the candidates to ``g1``, the rest to ``g2``."""
    half = len(agents) // 2
    return {agent.name: ("g1" if i < half else "g2") for i, agent in enumerate(agents)}


def _run(strategy: Any, executor: str, gms: list[_GM], agents: list[_Agent]) -> Any:
    engine = RuntimeEngine(step_strategy=strategy, executor=executor, worker_cap=8)
    try:
        return engine.run_step(step_index=0, game_masters=gms, agents=agents, verbose=False)
    finally:
        engine.close()


def _branch_gms(log: list[str], tags: dict[str, str]) -> list[_GM]:
    return [_GM("primary", log, tags), _GM("g1", log), _GM("g2", log), _GM("g3", log)]


@pytest.mark.parametrize("executor", _EXECUTORS)
def test_serial_branch_drains_its_chosen_gms_one_at_a_time(executor: str) -> None:
    # g1's turns are slow; a together-drain would let g2's fast turns resolve first.
    log: list[str] = []
    tags = dict.fromkeys(("a", "b", "c", "d"), "f")
    strategy = MultiGMSerialStepStrategy(
        flow_chains={"f": [BranchSpec(choices=("g1", "g2"), router=_split)]}
    )
    agents = [_Agent("a", delay=0.1), _Agent("b", delay=0.1), _Agent("c"), _Agent("d")]
    result = _run(strategy, executor, _branch_gms(log, tags), agents)
    assert sorted(log[:2]) == ["g1:a", "g1:b"]
    assert sorted(log[2:]) == ["g2:c", "g2:d"]
    assert result.requested_workers == 4  # a branch's width is its candidate count


@pytest.mark.parametrize("executor", _EXECUTORS)
@pytest.mark.parametrize("strategy_cls", _GROUPED)
def test_grouped_branch_drains_its_chosen_gms_together(strategy_cls: Any, executor: str) -> None:
    # Released only if the g1 turn and the g2 turn run at once.
    log: list[str] = []
    barrier = threading.Barrier(2, timeout=10)
    strategy = strategy_cls(flow_chains={"f": [BranchSpec(choices=("g1", "g2"), router=_split)]})
    agents = [_Agent("a", barrier=barrier), _Agent("b", barrier=barrier)]
    result = _run(strategy, executor, _branch_gms(log, {"a": "f", "b": "f"}), agents)
    assert result.failed_turns == ()
    assert sorted(log) == ["g1:a", "g2:b"]


@pytest.mark.parametrize("executor", _EXECUTORS)
@pytest.mark.parametrize("strategy_cls", _GROUPED)
def test_failing_chain_stops_only_itself(strategy_cls: Any, executor: str) -> None:
    def broken(agents: Any, gms: Any, ctx: Any) -> dict[str, str]:
        raise RuntimeError("router exploded")

    log: list[str] = []
    chains = {"fa": [BranchSpec(choices=("g1",), router=broken), "g3"], "fb": ["g1", "g2", "g3"]}
    with pytest.raises(RuntimeError, match="router exploded"):
        _run(
            strategy_cls(flow_chains=chains),
            executor,
            _branch_gms(log, {"a": "fa", "b": "fb"}),
            [_Agent("a"), _Agent("b")],
        )
    assert sorted(log) == ["g1:b", "g2:b", "g3:b"]  # fa never reached g3


@pytest.mark.parametrize("executor", _EXECUTORS)
def test_serial_router_failure_aborts_the_rest_of_the_step(executor: str) -> None:
    def broken(agents: Any, gms: Any, ctx: Any) -> dict[str, str]:
        raise RuntimeError("router exploded")

    log: list[str] = []
    chains = {"fa": ["g1", BranchSpec(choices=("g1",), router=broken)], "fb": ["g2", "g3"]}
    with pytest.raises(RuntimeError, match="router exploded"):
        _run(
            MultiGMSerialStepStrategy(flow_chains=chains),
            executor,
            _branch_gms(log, {"a": "fa", "b": "fb"}),
            [_Agent("a"), _Agent("b")],
        )
    assert log == ["g1:a"]  # the later flow never ran


@pytest.mark.parametrize("executor", _EXECUTORS)
@pytest.mark.parametrize("strategy_cls", _GROUPED)
def test_first_flow_error_wins_when_several_chains_fail(strategy_cls: Any, executor: str) -> None:
    def broken(label: str) -> Any:
        def route(agents: Any, gms: Any, ctx: Any) -> dict[str, str]:
            if label == "first":
                time.sleep(0.1)  # finish last, yet still the error raised
            raise RuntimeError(label)

        return route

    chains = {
        "fa": [BranchSpec(choices=("g1",), router=broken("first"))],
        "fb": [BranchSpec(choices=("g1",), router=broken("second"))],
    }
    tags = {"a": "fa", "b": "fb"}
    with pytest.raises(RuntimeError, match=r"^first$"):
        _run(
            strategy_cls(flow_chains=chains),
            executor,
            _branch_gms([], tags),
            [
                _Agent("a"),
                _Agent("b"),
            ],
        )


def test_staged_resolves_a_columns_branches_in_flow_order() -> None:
    calls: list[str] = []

    def recording(flow: str) -> Any:
        def route(agents: Any, gms: Any, ctx: Any) -> dict[str, str]:
            calls.append(flow)
            return {agent.name: "g1" for agent in agents}

        return route

    chains = {
        "fa": ["g2", BranchSpec(choices=("g1",), router=recording("fa"))],
        "fb": ["g2", BranchSpec(choices=("g1",), router=recording("fb"))],
    }
    log: list[str] = []
    strategy = MultiGMStagedStepStrategy(flow_chains=chains)
    _run(strategy, "threads", _branch_gms(log, {"a": "fa", "b": "fb"}), [_Agent("a"), _Agent("b")])
    assert calls == ["fa", "fb"]
    assert sorted(log[:2]) == ["g2:a", "g2:b"]  # the column barrier precedes the routers


@pytest.mark.parametrize("strategy_cls", _GROUPED)
def test_grouped_peak_is_prefix_widest_vs_sum_of_flow_widest(strategy_cls: Any) -> None:
    # Prefix flow "pre" has 3 agents in one stage; flows fa/fb have 1 each -> peak 3.
    tags = {"p1": "pre", "p2": "pre", "p3": "pre", "a": "fa", "b": "fb"}
    agents = [_Agent(name) for name in tags]
    chains = {"pre": ["g1"], "fa": ["g1", "g2"], "fb": ["g2"]}
    result = _run(
        strategy_cls(flow_order=("pre",), flow_chains=chains),
        "threads",
        _branch_gms([], tags),
        agents,
    )
    assert result.requested_workers == 3
    # Without the prefix, the two flows' widest stages add up.
    tags = {"a": "fa", "b": "fa", "c": "fb"}
    result = _run(
        strategy_cls(flow_chains={"fa": ["g1"], "fb": ["g2"]}),
        "threads",
        _branch_gms([], tags),
        [_Agent(name) for name in tags],
    )
    assert result.requested_workers == 3


@pytest.mark.parametrize("method", ["execute_chain_groups", "execute_staged_groups"])
def test_grouped_prefix_rejects_a_branch(method: str) -> None:
    hop = BranchHop(
        router=_split,
        gms={"g1": _GM("g1", [])},
        candidates=(),
        flow_name="f",
        step_index=0,
        seed=0,
        turn_policy=None,
    )
    engine = RuntimeEngine()
    try:
        with pytest.raises(RuntimeError, match="prefix flow cannot contain a branch"):
            getattr(engine, method)(ordered_batches=[hop], rest_chains=[])
    finally:
        engine.close()


@pytest.mark.parametrize(
    "method", ["execute_batches", "execute_chain_groups", "execute_staged_groups"]
)
def test_no_batches_is_the_empty_result(method: str) -> None:
    engine = RuntimeEngine()
    try:
        if method == "execute_batches":
            result = engine.execute_batches(batches=[None])
        else:
            result = getattr(engine, method)(ordered_batches=[], rest_chains=[[None], []])
    finally:
        engine.close()
    assert result.skipped is True
    assert result.primary_game_master == ""
    assert result.requested_workers == 0  # the envelope never ran


@pytest.mark.parametrize("executor", _EXECUTORS)
def test_execute_batches_drains_batches_in_order(executor: str) -> None:
    log: list[str] = []
    gm = _GM("g1", log)
    slow, fast = _Agent("slow", delay=0.05), _Agent("fast")
    engine = RuntimeEngine(executor=executor)
    batches = [
        StepBatch(flow_name="x", game_master=gm, turns=[(slow, gm.action_prompt("slow"))]),
        None,
        StepBatch(flow_name="y", game_master=gm, turns=[(fast, gm.action_prompt("fast"))]),
    ]
    try:
        result = engine.execute_batches(batches=batches)
    finally:
        engine.close()
    assert log == ["g1:slow", "g1:fast"]
    assert result.requested_workers == 1
