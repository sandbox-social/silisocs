import logging
from typing import Any

import pytest

from silisocs.environments.backends.twitter_like.app import TwitterLikeApp
from silisocs.environments.gm.components.resolve import PARSE_FAILURE_COUNTER
from silisocs.environments.gm.components.social_media.resolve import (
    ParsedActionResolveComponent,
    find_and_parse_action_data,
)
from silisocs.runtime.telemetry.collector import SimMetricsCollector


def _needs_target(verb: str) -> bool:
    return verb in {"reply", "like"}


def test_parse_post_with_empty_target_id() -> None:
    raw = """FINAL DECISION:
ACTION TYPE: POST
TARGET ID:
CONTENT: Hello world
REASONING: New post should not require target id.
"""
    parsed = find_and_parse_action_data(raw, _needs_target)
    assert parsed is not None
    assert parsed["action_type"] == "POST"
    assert parsed["target_id"] == ""
    assert parsed["content"] == "Hello world"


def test_parse_post_with_na_target_id() -> None:
    raw = """FINAL DECISION:
ACTION TYPE: POST
TARGET ID: N/A
CONTENT: Another standalone post.
REASONING: Posting does not reference an existing item.
"""
    parsed = find_and_parse_action_data(raw, _needs_target)
    assert parsed is not None
    assert parsed["action_type"] == "POST"
    assert parsed["target_id"] == ""


def test_parse_reply_extracts_numeric_target_id() -> None:
    raw = """FINAL DECISION:
ACTION TYPE: REPLY
TARGET ID: Tweet ID: 4650
CONTENT: Reply text
REASONING: Replying to a specific tweet.
"""
    parsed = find_and_parse_action_data(raw, _needs_target)
    assert parsed is not None
    assert parsed["action_type"] == "REPLY"
    assert parsed["target_id"] == "4650"
    assert parsed["content"] == "Reply text"


def test_target_normalization_asks_the_backend_which_verbs_take_a_target() -> None:
    """No verb list lives in the parser: the backend's verb_needs_target decides."""
    raw = "ACTION TYPE: ZAP\nTARGET ID: Item 77\nCONTENT: x\n"
    assert find_and_parse_action_data(raw, lambda verb: verb == "zap")["target_id"] == "77"  # type: ignore[index]
    assert find_and_parse_action_data(raw, lambda verb: False)["target_id"] == "Item 77"  # type: ignore[index]


class _RecordingBackend:
    """Minimal backend stub recording parse_and_resolve_action calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def verb_needs_target(self, verb: str) -> bool:
        return _needs_target(verb)

    def parse_and_resolve_action(self, user_name: str, action_data: dict) -> str:
        self.calls.append((user_name, action_data))
        return "ok"


def test_unparseable_action_is_counted_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    SimMetricsCollector.reset()
    backend = _RecordingBackend()
    component = ParsedActionResolveComponent(backend=backend)
    with caplog.at_level(logging.WARNING):
        result = component.resolve(active_agent="Alice", action="I like turtles")
    assert result == ""
    assert backend.calls == []
    assert SimMetricsCollector.get().counter(PARSE_FAILURE_COUNTER) == 1
    assert any("Dropped action" in record.message for record in caplog.records)


def test_finished_signal_is_not_counted_as_parse_failure(caplog: pytest.LogCaptureFixture) -> None:
    SimMetricsCollector.reset()
    component = ParsedActionResolveComponent(backend=_RecordingBackend())
    with caplog.at_level(logging.WARNING):
        result = component.resolve(active_agent="Alice", action="Finished action episode.")
    assert result == ""
    assert SimMetricsCollector.get().counter(PARSE_FAILURE_COUNTER) == 0
    assert not caplog.records


def test_target_required_action_with_non_numeric_target_is_rejected(tmp_path: Any) -> None:
    """The backend's declared verb rejects the bad target: counted, nothing committed."""
    app = TwitterLikeApp(db_path=str(tmp_path / "tw.db"))
    try:
        app.setup_social_state(agent_names=["Bob"], following_graph={})
        SimMetricsCollector.reset()
        component = ParsedActionResolveComponent(backend=app)
        raw = "ACTION TYPE: REPLY\nTARGET ID: @alice\nCONTENT: hello\nREASONING: replying\n"
        result = component.resolve(active_agent="Bob", action=raw)
        assert "not a valid numeric id" in result
        assert SimMetricsCollector.get().counter("action_invalid_targets") == 1
        assert app.count_committed_events(labels=["reply"]) == 0
    finally:
        app.shutdown()


def test_moved_parsed_resolve_names_its_new_home() -> None:
    """A stale import/class_path of the old location fails with the replacement."""
    from silisocs.environments.gm.components import resolve

    with pytest.raises(
        AttributeError, match=r"social_media\.resolve\.ParsedActionResolveComponent"
    ):
        resolve.ParsedActionResolveComponent  # noqa: B018
