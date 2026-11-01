# mypy: disable-error-code="arg-type"
"""The shared agent primitives: the model-call planner, history helpers, the bounded
memory base, the typed text parser, HarnessAgent's inherited persona params and probe
validation, the SurfaceRegistry helpers, and construction asking a class for its compat.
"""

from __future__ import annotations

from typing import Any, ClassVar

import pytest

from silisocs.agents.base_agent import Agent, ObservationWindow, plan_model_call
from silisocs.agents.harness.adapter import HarnessProbeRequest, HarnessTurnRequest
from silisocs.agents.harness.base import HarnessAgent
from silisocs.agents.harness.bridge import (
    HARNESS_TOOL_FAILURES_COUNTER,
    SurfaceRegistry,
    ToolSurface,
)
from silisocs.agents.harness.fake import FakeHarnessAgent
from silisocs.agents.harness.hermes import HermesAgent
from silisocs.agents.harness.mcp_server import McpTools
from silisocs.agents.memory import BoundedMemory
from silisocs.agents.native import NativeAgent
from silisocs.runtime.class_loading import instantiate_with_supported_kwargs, supported_kwargs
from silisocs.runtime.construction.assembly import RuntimeObjects, add_agent
from silisocs.runtime.construction.specs import AgentConfig
from silisocs.runtime.language_models import NoLanguageModel, ScriptedLanguageModel
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from silisocs.runtime.text import typed_output_from_text
from silisocs.runtime.types import ActionOutput, ActionSpec, OutputType
from tests._game_master import bridge_over


@pytest.fixture(autouse=True)
def _reset_metrics() -> Any:
    SimMetricsCollector.reset()
    yield
    SimMetricsCollector.reset()


def _failures() -> int:
    return SimMetricsCollector.get().counter(HARNESS_TOOL_FAILURES_COUNTER)


class _Backend:
    """The slice of a backend a ToolSurface reads: the catalog of one ``post(text)`` action."""

    def generate_tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "post",
                    "parameters": {"properties": {"text": {}}, "required": ["text"]},
                },
            }
        ]

    def action_accepts_param(self, name: str, param: str) -> bool:
        return False


def _surface(**kwargs: Any) -> ToolSurface:
    """A Tool Bridge over ``_Backend`` whose dispatch (the game master's seam) commits."""
    return ToolSurface(
        backend=_Backend(),
        agent_name="A",
        dispatch=lambda name, arguments: (True, f"posted {arguments['text']}"),
        **kwargs,
    )


class _Log:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def log(self, row: dict[str, Any]) -> None:
        self.rows.append(row)


# --------------------------------------------------------------------------- #
# Model-call planner, history and memory primitives
# --------------------------------------------------------------------------- #


def test_plan_model_call_is_one_public_planner() -> None:
    assert plan_model_call("ctx", ActionSpec(output_type=OutputType.SKIP)) == ActionOutput.skip()
    plan = plan_model_call(
        "ctx", ActionSpec(prompt="go", extra_args={"model_kwargs": {"max_tokens": 5}})
    )
    assert not isinstance(plan, ActionOutput)
    assert (plan.method, plan.args, plan.kwargs) == (
        "sample_text",
        ("ctx\n\ngo",),
        {"max_tokens": 5},
    )
    assert plan.run(ScriptedLanguageModel(text_response="hi")).text == "hi"
    with pytest.raises(NotImplementedError, match="does not support sample_text"):
        plan.run(object())


def test_native_agent_has_no_unread_last_log() -> None:
    assert not hasattr(NativeAgent, "get_last_log")


def test_observation_window_evicts_oldest_to_its_callback() -> None:
    evicted: list[str] = []
    window = ObservationWindow(2, on_evict=evicted.append)
    for text in ("one", " ", "two", "three"):
        window.add(text)
    assert (window.items, evicted, window.latest) == (["two", "three"], ["one"], "three")
    assert window.drain() == "two\nthree" and len(window) == 0
    window.restore(["a", "b", "c"])  # trims to the window without evicting
    assert (window.items, evicted) == (["b", "c"], ["one"])


def test_bounded_memory_subclass_only_renders() -> None:
    class _Newest(BoundedMemory):
        def render(self, *, query: str | None = None) -> str:
            return self._memories[-1] if self._memories else ""

    memory = _Newest(memory_history=2)
    for text in ("a", "b", "c"):
        memory.record(text)
    assert memory.all_memories() == ["b", "c"] and memory.render() == "c"
    restored = _Newest(memory_history=2)
    restored.set_state(memory.get_state())
    assert restored.all_memories() == ["b", "c"]


# --------------------------------------------------------------------------- #
# Typed text parser
# --------------------------------------------------------------------------- #


def test_typed_output_from_text_reads_each_type_and_fails_loudly() -> None:
    choice = ActionSpec(output_type=OutputType.CHOICE, options=("Alice", "Bob"))
    assert typed_output_from_text(choice, "I pick Bob").choice == "Bob"
    assert typed_output_from_text(ActionSpec(output_type=OutputType.FLOAT), "7/10").number == 7.0
    structured = ActionSpec(output_type=OutputType.STRUCTURED)
    assert typed_output_from_text(structured, 'Here: {"a": 1}').structured == {"a": 1}
    assert typed_output_from_text(ActionSpec(), "free").text == "free"
    for spec, answer in (
        (choice, "neither"),
        (ActionSpec(output_type=OutputType.FLOAT), "none"),
        (structured, "[1, 2]"),
        (ActionSpec(output_type=OutputType.TOOL_CALLS), "post"),
    ):
        with pytest.raises(ValueError):
            typed_output_from_text(spec, answer)


# --------------------------------------------------------------------------- #
# HarnessAgent params and probe validation
# --------------------------------------------------------------------------- #


def test_harness_subclasses_publish_the_inherited_persona_params() -> None:
    for cls in (FakeHarnessAgent, HermesAgent):
        accepted = supported_kwargs(cls)
        assert accepted is not None  # **harness does not turn off strict params
        assert {"context", "persona_context", "probe_mode", "observation_history"} <= accepted
        assert "adapter" not in accepted and "sim_role" not in accepted


def test_harness_params_stay_strict_through_the_builder_seam() -> None:
    kwargs = {
        "model": NoLanguageModel(),
        "name": "A",
        "persona_context": "Curious.",
        "seed_post": "",
    }
    agent = instantiate_with_supported_kwargs(FakeHarnessAgent, kwargs, strict_keys={"name"})
    assert "Curious." in agent.persona  # persona_context is reachable now
    with pytest.raises(ValueError, match="contxt"):
        instantiate_with_supported_kwargs(FakeHarnessAgent, {**kwargs, "contxt": "typo"})
    with pytest.raises(TypeError):
        FakeHarnessAgent(NoLanguageModel(), name="A", contxt="typo")


def test_harness_persona_reaches_the_adapter() -> None:
    agent = HermesAgent(NoLanguageModel(), name="A", aiagent_factory=object, bio="Teacher.")
    assert agent.adapter._persona == agent.persona == "Teacher."


def test_probe_mode_harness_requires_an_adapter_probe() -> None:
    class _TurnOnly:
        def run_turn(self, request: Any) -> str:
            return ""

    with pytest.raises(ValueError, match="run_probe"):
        HarnessAgent(NoLanguageModel(), name="A", adapter=_TurnOnly(), probe_mode="harness")
    HarnessAgent(NoLanguageModel(), name="A", adapter=_TurnOnly())  # model probes: fine


def test_request_helpers_compose_turn_message_and_probe_instruction() -> None:
    surface = _surface()
    turn = HarnessTurnRequest(agent_name="A", prompt=" Act. ", surface=surface, observations="Feed")
    assert turn.message == "Feed\n\nAct."
    assert HarnessProbeRequest(agent_name="A", prompt="Q").instruction == "Q"
    probe = HarnessProbeRequest(agent_name="A", prompt="Q", options=("yes", "no"))
    assert probe.instruction == "Q\nAnswer with exactly one of: yes, no"


# --------------------------------------------------------------------------- #
# SurfaceRegistry
# --------------------------------------------------------------------------- #


def test_registry_bound_clears_even_when_the_turn_raises() -> None:
    registry = SurfaceRegistry()
    surface = _surface()
    seen: list[Any] = []

    def _turn() -> None:
        with registry.bound("A", surface):
            seen.append(registry.get("A"))
            raise RuntimeError("turn failed")

    with pytest.raises(RuntimeError):
        _turn()
    assert seen == [surface]
    assert registry.get("A") is None


def test_registry_execute_parses_json_and_counts_and_logs_each_refusal_once() -> None:
    registry = SurfaceRegistry()
    log = _Log()
    surface = _surface(harness_logger=log)
    with registry.bound("A", surface):
        assert registry.execute("A", "post", '{"text": "hi"}').ok
        bad = registry.execute("A", "post", "{not json")
    assert (bad.ok, bad.error, _failures()) == (False, "bad-arguments", 1)
    assert [row["kind"] for row in log.rows] == ["tool_executed", "tool_failed"]
    assert [call.name for call in surface.executed] == ["post", "post"]

    outside = registry.execute("A", "post", {"text": "late"})  # no turn in flight
    assert (outside.ok, outside.error, _failures()) == (False, "no-surface", 2)


def test_mcp_refusal_without_a_surface_is_counted() -> None:
    text, is_error = McpTools(SurfaceRegistry()).call_tool("Ghost", "post", {})
    assert is_error and "No active tool surface" in text
    assert _failures() == 1


# --------------------------------------------------------------------------- #
# Construction asks the class for its compat bridge
# --------------------------------------------------------------------------- #


class _DeclaresCompat:
    silisocs_compat: ClassVar[str] = "concordia"


def test_a_class_declaring_compat_is_refused_without_it() -> None:
    spec = AgentConfig(class_path=f"{__name__}._DeclaresCompat", params={"name": "A"})
    with pytest.raises(TypeError, match="Set `compat: concordia`"):
        add_agent(
            runtime=RuntimeObjects(),
            spec=spec,
            models={"default": NoLanguageModel()},
            object_to_model={"A": "default"},
        )


class _UnrelatedCompatAttribute(Agent):
    """A native agent that happens to carry a class attribute named ``compat``."""

    compat: ClassVar[str] = "v2"

    def __init__(self, model: Any = None, *, name: str = "A") -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    def observe(self, observation: str) -> None:
        del observation

    def act(self, action_spec: Any) -> ActionOutput:
        return ActionOutput.from_text("")


def test_an_unrelated_compat_attribute_is_not_a_bridge_declaration() -> None:
    # Regression: construction keyed on ANY class attribute named ``compat``.
    spec = AgentConfig(class_path=f"{__name__}._UnrelatedCompatAttribute", params={"name": "A"})
    runtime = RuntimeObjects()
    add_agent(
        runtime=runtime,
        spec=spec,
        models={"default": NoLanguageModel()},
        object_to_model={"A": "default"},
    )
    assert any(isinstance(agent, _UnrelatedCompatAttribute) for agent in runtime.agents)


def test_the_fake_harness_follows_declared_reads_not_action_names() -> None:
    """No social name list: the read comes from the backend's ``reads`` role, the
    write is the first offered tool the scripted text completes.
    """
    from silisocs.agents.harness.fake import FakeHarnessAdapter
    from silisocs.environments.backends.base import BackendApp, app_action

    class Ledger(BackendApp):
        event_semantics: ClassVar[dict[str, Any]] = {"roles": {"reads": ["inspect_ledger"]}}

        def name(self) -> str:
            return "Ledger"

        def description(self) -> str:
            return "a ledger"

        @app_action
        def inspect_ledger(self, agent_name: str) -> str:
            """Look at the ledger."""
            return "empty"

        @app_action
        def record_entry(self, agent_name: str, note: str) -> str:
            """Write a note.

            Args:
                note: What to record.
            """
            return f"recorded {note}"

    surface = bridge_over(Ledger(), "A")
    assert surface.read_actions() == ["inspect_ledger"]
    calls = FakeHarnessAdapter(post_content="hi")._planned_calls(surface)
    assert calls == [("inspect_ledger", {}), ("record_entry", {"note": "hi"})]
