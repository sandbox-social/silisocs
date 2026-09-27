"""Regression tests for the Concordia compat fixes (skipped without the extra)."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("concordia")

from silisocs.adapters.concordia import (
    ConcordiaAgentAdapter,
    ListMemoryBank,
    _native_to_concordia_spec,
)
from silisocs.runtime.language_models import NoLanguageModel
from silisocs.runtime.types import ActionOutput, ActionSpec, OutputType


def test_list_memory_bank_dedups_after_resume() -> None:
    bank = ListMemoryBank()
    bank.add("seen before")
    restored = ListMemoryBank()
    restored.set_state(bank.get_state())
    restored.add("seen before")
    assert restored.get_all_memories_as_text() == ["seen before"]


def test_skip_spec_never_reaches_the_concordia_target() -> None:
    class _Target:
        name = "A"

        def act(self, spec: Any) -> str:
            raise AssertionError("SKIP must short-circuit before the target acts")

    out = ConcordiaAgentAdapter(_Target(), model=NoLanguageModel()).act(
        ActionSpec(prompt="x", output_type=OutputType.SKIP)
    )
    assert out == ActionOutput.skip()


def _prefab_agent(model: Any) -> tuple[ConcordiaAgentAdapter, ListMemoryBank]:
    from silisocs.adapters.concordia.prefab import ConcordiaAgent

    bank = ListMemoryBank()
    built = ConcordiaAgent(params={"name": "Alice"}).build(model=model, memory_bank=bank)
    return ConcordiaAgentAdapter(built, model=model), bank


def test_initialize_seeds_memories_into_the_concordia_memory_bank() -> None:
    from silisocs.initialization.context import AgentInitializationContext

    agent, bank = _prefab_agent(NoLanguageModel())
    agent.initialize(AgentInitializationContext(agent_name="Alice", memories=("seeded memory",)))
    assert "seeded memory" in bank.get_all_memories_as_text()


def test_tool_calls_spec_reaches_the_social_act_component() -> None:
    from silisocs.runtime.types import ToolCall

    class _Model(NoLanguageModel):
        def sample_tool_calls(self, prompt: str, tools: Any, **kwargs: Any) -> list[ToolCall]:
            return [ToolCall("create_tweet", {"status": "hi"})]

    agent, _ = _prefab_agent(_Model())
    tools = [{"type": "function", "function": {"name": "create_tweet", "parameters": {}}}]
    out = agent.act(
        ActionSpec(prompt="Act.", output_type=OutputType.TOOL_CALLS, extra_args={"tools": tools})
    )
    assert out.tool_calls[0].name == "create_tweet"


def test_prompt_braces_survive_concordia_formatting() -> None:
    spec = _native_to_concordia_spec(
        ActionSpec(prompt='{name}, reply as {"action": "post"}', output_type=OutputType.TEXT)
    )
    assert spec.call_to_action.format(name="Alice") == 'Alice, reply as {"action": "post"}'


def test_original_prefab_class_path_still_resolves_to_the_moved_prefab() -> None:
    from silisocs.adapters.concordia.prefab import ConcordiaAgent
    from silisocs.runtime.class_loading import load_attr

    assert load_attr("silisocs.agents.concordia.ConcordiaAgent") is ConcordiaAgent
    assert ConcordiaAgent.silisocs_compat == "concordia"  # the capability assembly reads


def test_social_act_component_forwards_model_kwargs() -> None:
    """The act component executes the base planner's plan, so model_kwargs arrive."""
    seen: dict[str, Any] = {}

    class _Model(NoLanguageModel):
        def sample_structured(self, prompt: str, schema: Any, **kwargs: Any) -> dict[str, Any]:
            seen.update(kwargs)
            return {"ok": True}

    agent, _ = _prefab_agent(_Model())
    out = agent.act(
        ActionSpec(
            prompt="Act.",
            output_type=OutputType.STRUCTURED,
            extra_args={"schema": {"type": "object"}, "model_kwargs": {"temperature": 0.1}},
        )
    )
    assert out.structured == {"ok": True}
    assert seen == {"temperature": 0.1}


def test_legacy_result_is_parsed_by_the_shared_typed_parser() -> None:
    class _Target:
        name = "A"

        def __init__(self, answer: str) -> None:
            self.answer = answer

        def act(self, spec: Any) -> str:
            return self.answer

    def _act(answer: str, spec: ActionSpec) -> ActionOutput:
        return ConcordiaAgentAdapter(_Target(answer), model=NoLanguageModel()).act(spec)

    choice = ActionSpec(prompt="Pick", output_type=OutputType.CHOICE, options=("yes", "no"))
    assert _act("yes", choice).choice == "yes"
    number = ActionSpec(prompt="How much?", output_type=OutputType.FLOAT)
    assert _act("about 7.5", number).number == 7.5
    # Fail loudly: an invalid choice or a missing number no longer degrades to text.
    with pytest.raises(ValueError, match="none or several"):
        _act("maybe", choice)
    with pytest.raises(ValueError, match="no number"):
        _act("lots", number)


def test_extract_structured_response_unwraps_the_legacy_envelope() -> None:
    from silisocs.adapters.concordia import extract_structured_response

    assert extract_structured_response('x {"structured_response": {"a": 1}} y') == {"a": 1}
    assert extract_structured_response('{"a": 1}') == {"a": 1}
    assert extract_structured_response("no json") is None
