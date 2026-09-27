"""Shared engine primitives: turn telemetry bracket, finish verdict, control file, slots."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from silisocs.agents.memory import build_memory_policy
from silisocs.runtime.execution.run_events import RUN_EVENTS_FILENAME, RunEventLog
from silisocs.runtime.language_models import NoLanguageModel, model_turn_context
from silisocs.runtime.types import ActionOutput
from silisocs.simulation_engines.control import (
    ControlFileController,
    StepGate,
    build_run_control,
    write_control_file,
)
from silisocs.simulation_engines.policies import routers
from silisocs.simulation_engines.policies.factory import (
    build_participation_policy,
    build_turn_policy,
    turn_policy_class,
)
from silisocs.simulation_engines.policies.loops import await_step_permission
from silisocs.simulation_engines.policies.turns import _is_finished_event


class _Agent:
    name = "alice"

    def __init__(self, model: Any = None) -> None:
        self.model = model


# -- model_turn_context ------------------------------------------------------


def test_model_turn_context_stamps_then_clears_the_models_turn_context() -> None:
    model = NoLanguageModel()
    agent = _Agent(model)
    with model_turn_context(agent, phase="routing", episode_idx=3, action_tag="routing"):
        assert model.runtime_context() == {
            "agent_name": "alice",
            "episode_idx": 3,
            "phase": "routing",
            "tag": "routing",
        }
    assert model.runtime_context() == {}


def test_model_turn_context_clears_on_error_and_tolerates_model_less_agents() -> None:
    model = NoLanguageModel()
    with pytest.raises(RuntimeError), model_turn_context(_Agent(model), phase="action"):
        raise RuntimeError("boom")
    assert model.runtime_context() == {}
    with model_turn_context(_Agent(None), phase="action"):
        pass  # no model: a no-op bracket


def test_routers_re_export_the_one_turn_context_bracket() -> None:
    assert routers.model_turn_context is model_turn_context


# -- ResolveReport.finished --------------------------------------------------


class _Report(str):
    """A resolve result carrying a finish verdict (the ResolveReport.finished shape)."""

    finished: bool | None

    def __new__(cls, value: str, *, finished: bool | None) -> _Report:
        report = super().__new__(cls, value)
        report.finished = finished
        return report


def test_resolve_finish_verdict_wins_over_the_text_scan() -> None:
    # A resolve that says "not finished" is believed even if its text looks final...
    assert not _is_finished_event(
        raw_action=ActionOutput.from_text("ACTION TYPE: post"),
        resolved_result=_Report("FINISHED: nope", finished=False),
        finished_signal="FINISHED",
    )
    # ...and one that says "finished" is believed with no finish text at all.
    assert _is_finished_event(
        raw_action=ActionOutput.from_text("anything"),
        resolved_result=_Report("done", finished=True),
        finished_signal="FINISHED",
    )


def test_configured_finish_signal_still_ends_the_turn_under_a_reporting_resolve() -> None:
    assert _is_finished_event(
        raw_action=ActionOutput.from_text("ACTION TYPE: DONE"),
        resolved_result=_Report("unknown action", finished=False),
        finished_signal="DONE",
    )


def test_plain_string_resolve_falls_back_to_the_text_scan() -> None:
    assert _is_finished_event(
        raw_action=ActionOutput.from_text("ACTION TYPE: post"),
        resolved_result="FINISHED: agent ended its turn",
        finished_signal="FINISHED",
    )
    assert not _is_finished_event(
        raw_action=ActionOutput.from_text("ACTION TYPE: post"),
        resolved_result="posted",
        finished_signal="FINISHED",
    )


# -- control file writer + held event ----------------------------------------


def test_write_control_file_round_trips_through_the_controller(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "run.control"
    gate = StepGate(target=0)
    controller = ControlFileController(gate, path)

    assert write_control_file(path, target=3) == {"target": 3}
    controller._apply(controller._read())
    assert gate.snapshot()["target"] == 3

    assert write_control_file(path) == {"target": None}
    controller._apply(controller._read())
    assert gate.snapshot()["target"] is None

    assert write_control_file(path, target=5, stopped=True) == {"stopped": True}
    assert json.loads(path.read_text(encoding="utf-8")) == {"stopped": True}
    assert controller._apply(controller._read()) is True
    assert gate.snapshot()["stopped"] is True


@pytest.mark.parametrize("bad", [True, 1.5, "2"])
def test_write_control_file_rejects_a_non_integer_target(tmp_path: Path, bad: Any) -> None:
    with pytest.raises(ValueError, match="integer or None"):
        write_control_file(tmp_path / "run.control", target=bad)


class _GatedEngine:
    def __init__(self, gate: StepGate, output_dir: Path) -> None:
        self.step_gate = gate
        self.run_event_log = RunEventLog(output_dir)


def _events(output_dir: Path) -> list[dict[str, Any]]:
    path = output_dir / RUN_EVENTS_FILENAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_a_blocking_gate_emits_one_held_event(tmp_path: Path) -> None:
    gate = StepGate(target=1)
    engine = _GatedEngine(gate, tmp_path)

    assert await_step_permission(engine, 0) is True  # permitted: no event
    assert _events(tmp_path) == []

    result: list[bool] = []
    thread = threading.Thread(target=lambda: result.append(await_step_permission(engine, 1)))
    thread.start()
    for _ in range(200):
        if _events(tmp_path):
            break
        thread.join(timeout=0.01)
    gate.set_target(None)
    thread.join(timeout=2.0)

    assert result == [True]
    assert [(row["kind"], row["step"]) for row in _events(tmp_path)] == [("held", 1)]


# -- slot consolidation ------------------------------------------------------


def test_policy_slot_errors_name_their_config_path() -> None:
    with pytest.raises(ValueError, match=r"Unknown sim\.engine\.turn_policy\.built_in 'nope'"):
        build_turn_policy({"built_in": "nope"})
    with pytest.raises(ValueError, match=r"sim\.engine\.turn_policy\.class_path"):
        turn_policy_class({"class_path": "no_such_module.Policy"})
    with pytest.raises(ValueError, match=r"sim\.engine\.turn_policy\.params"):
        build_turn_policy({"built_in": "fixed_count", "params": {"cuont": 2}})


def test_runtime_kwargs_cannot_be_shadowed_by_params() -> None:
    with pytest.raises(ValueError, match="supplied by the runtime"):
        build_participation_policy(
            {"built_in": "activity_probability", "params": {"sim_roles": {"a": "b"}}},
            sim_roles={"a": "user"},
        )
    factory = build_memory_policy({"built_in": "window", "params": {"memory_history": 5}})
    with pytest.raises(ValueError, match="supplied by the runtime"):
        factory(model=None, memory_history=10)


def test_control_slot_names_its_config_path_and_refuses_runtime_param_clash(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match=r"Unknown sim\.engine\.control\.built_in 'telnet'"):
        build_run_control({"built_in": "telnet"}, output_dir=tmp_path)
    with pytest.raises(ValueError, match="supplied by the runtime"):
        build_run_control(
            {"built_in": "control_file", "params": {"path": "x"}}, output_dir=tmp_path
        )
    _, controller = build_run_control(
        {"built_in": "control_file", "control_file": str(tmp_path / "c.json")},
        output_dir=tmp_path,
    )
    assert isinstance(controller, ControlFileController)
    assert controller._path == tmp_path / "c.json"


# -- optional ``verbose`` on custom policies / strategies --------------------


class _NoVerbosePolicy:
    name = "no_verbose"

    def run(self, *, engine: Any, game_master: Any, agent: Any, action_spec: Any) -> str:
        return f"ran {agent}"


class _VerbosePolicy:
    name = "verbose"

    def run(self, *, engine: Any, game_master: Any, agent: Any, action_spec: Any, verbose: bool):
        return f"verbose={verbose}"


class _AsyncNoVerbosePolicy(_NoVerbosePolicy):
    async def run_async(self, *, engine: Any, game_master: Any, agent: Any, action_spec: Any):
        return f"async {agent}"


@pytest.mark.parametrize("executor_name", ["threads", "asyncio"])
def test_turn_policies_may_omit_verbose_under_either_executor(executor_name: str) -> None:
    """The Protocol lists ``verbose`` but a custom ``run`` omitting it must not fail."""
    from silisocs.simulation_engines.executors import AsyncioTurnExecutor, ThreadTurnExecutor

    executor = ThreadTurnExecutor() if executor_name == "threads" else AsyncioTurnExecutor()
    kwargs = {"engine": None, "game_master": None, "agent": "a", "action_spec": None}
    expected = {
        "threads": ["ran a", "verbose=False", "ran a"],
        "asyncio": ["ran a", "verbose=False", "async a"],
    }[executor_name]
    try:
        with executor.phase(2):
            futures = [
                executor.submit(executor.turn(policy, **kwargs, verbose=False))
                for policy in (_NoVerbosePolicy(), _VerbosePolicy(), _AsyncNoVerbosePolicy())
            ]
            assert [future.result(timeout=10) for future in futures] == expected
    finally:
        executor.close()


def test_drop_undeclared_optional_keeps_required_keys_loud() -> None:
    from silisocs.runtime.class_loading import drop_undeclared_optional

    def narrow(*, a: int) -> None: ...

    def wide(**kwargs: Any) -> None: ...

    assert drop_undeclared_optional(narrow, {"a": 1, "verbose": True}, {"verbose"}) == {"a": 1}
    # Non-optional extras are kept, so a genuinely wrong call still raises.
    assert drop_undeclared_optional(narrow, {"a": 1, "b": 2}, {"verbose"}) == {"a": 1, "b": 2}
    assert drop_undeclared_optional(wide, {"verbose": True}, {"verbose"}) == {"verbose": True}


def test_step_strategies_may_omit_verbose() -> None:
    from omegaconf import OmegaConf

    from silisocs.runtime.construction.engines import build_engine

    engine = build_engine(
        OmegaConf.create(
            {
                "seed": 1,
                "sim": {
                    "engine": {
                        "turn_policy": {"built_in": "single_action"},
                        "step": {"class_path": f"{__name__}._NoVerboseStep", "params": {}},
                    }
                },
            }
        )
    )
    assert engine.run_step(step_index=0, game_masters=[], agents=[], verbose=True) == "stepped"


class _NoVerboseStep:
    name = "no_verbose_step"

    def run(self, *, engine: Any, step_index: int, game_masters: list, agents: list) -> Any:
        return "stepped"
