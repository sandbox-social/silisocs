"""Tests for the built-in typed probe system."""

from __future__ import annotations

from typing import Any

import pytest

from silisocs.evaluations.probes.types import (
    BinaryProbe,
    ChoiceProbe,
    FreeTextProbe,
    NumericRatingProbe,
    StructuredProbe,
)
from silisocs.runtime.types import SCHEMA_KEY, ActionOutput, ActionSpec, OutputType


class _FakeAgent:
    def __init__(self, name: str):
        self._agent_name = name
        self.name = name


def test_numeric_rating_probe_parses_in_range() -> None:
    probe = NumericRatingProbe({"name": "Fav", "lo": 1, "hi": 10})
    assert probe.parse_answer("I'd say about 7 out of 10") == "7"
    assert probe.parse_answer("definitely a 10") == "10"
    assert probe.parse_answer("0 stars") is None  # out of range
    assert probe.parse_answer("nothing here") is None


def test_binary_probe_parses_yes_no() -> None:
    probe = BinaryProbe({"name": "Intent"})
    assert probe.parse_answer("Yes, I will vote") == "Yes"
    assert probe.parse_answer("No way") == "No"
    assert probe.parse_answer("maybe") is None


def test_choice_probe_matches_full_name_and_tokens() -> None:
    probe = ChoiceProbe(
        {
            "name": "Vote",
            "choices": ["Bill Fredrickson", "Bradley Carter"],
        }
    )
    assert probe.parse_answer("I vote for Bill") == "Bill Fredrickson"
    assert probe.parse_answer("Bradley Carter is my pick") == "Bradley Carter"
    assert probe.parse_answer("Fredrickson all the way") == "Bill Fredrickson"
    assert probe.parse_answer("nobody") is None


def test_free_text_probe_returns_stripped_text() -> None:
    probe = FreeTextProbe({"name": "Thoughts"})
    assert (
        probe.parse_answer("  I think the election is interesting.  ")
        == "I think the election is interesting."
    )
    assert probe.parse_answer("") is None
    assert probe.parse_answer("   ") is None


def test_probe_form_question_substitutes_agent_name() -> None:
    probe = NumericRatingProbe(
        {
            "name": "Fav",
            "question": "Rate candidate from {lo} to {hi}.",
            "context": "{agentname} is rating the candidate.",
            "lo": 1,
            "hi": 10,
        }
    )
    agent = _FakeAgent("Alice Smith")
    question = probe.form_question_for_agent(agent)
    assert "Alice Smith" in question
    assert "1" in question
    assert "10" in question


def test_probe_submit_with_raw_response() -> None:
    probe = BinaryProbe({"name": "VoteIntent"})
    result = probe.submit_with_raw_response("Yes I will definitely vote")
    assert result["probe_type"] == "VoteIntent"
    assert result["probe_return"] == "Yes"
    assert result["raw_response"] == "Yes I will definitely vote"


def test_probe_prompt_does_not_inject_identity_frame() -> None:
    probe = BinaryProbe({"name": "VoteIntent", "question": "Will you vote?"})
    prompt = probe.form_probe_for_agent(_FakeAgent("Alice Smith"))

    assert "Will you vote?" in prompt
    assert "Answer the question above directly and concisely." in prompt
    assert "Alice Smith" not in prompt
    assert "You are answering as" not in prompt


class _StructuredAgent(_FakeAgent):
    """Answers a STRUCTURED spec with a typed object, anything else with text."""

    def __init__(self, name: str, payload: dict[str, Any] | None) -> None:
        super().__init__(name)
        self.payload = payload
        self.specs: list[ActionSpec] = []

    def act(self, action_spec: ActionSpec) -> ActionOutput:
        self.specs.append(action_spec)
        if self.payload is not None and action_spec.output_type == OutputType.STRUCTURED:
            return ActionOutput.structured_response(self.payload)
        return ActionOutput.from_text("just some words")


def test_structured_probe_returns_the_agents_structured_object() -> None:
    probe = StructuredProbe({"name": "Mood", "schema": {"type": "object"}})
    agent = _StructuredAgent("Alice", {"mood": "ok"})
    result = probe.submit(agent)
    assert result["probe_return"] == {"mood": "ok"}
    assert result["probe_type"] == "Mood"
    (spec,) = agent.specs
    assert spec.output_type == OutputType.STRUCTURED
    assert spec.extra_args[SCHEMA_KEY] == {"type": "object"}
    assert StructuredProbe.batchable is False  # never folded into the text questionnaire


def test_structured_probe_rejects_a_plain_text_answer() -> None:
    probe = StructuredProbe({"name": "Mood"})
    with pytest.raises(TypeError, match="no structured object"):
        probe.ask(_StructuredAgent("Alice", None))
