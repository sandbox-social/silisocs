"""Tests for the shared ``_retry_request`` core in the OpenAI language model.

The three sampling methods (``sample_text``, ``sample_tool_calls``,
``sample_structured``) previously duplicated their retry/backoff loops. They now
share ``_retry_request``; these tests pin the behaviour that must be preserved:
bounded retries that raise on exhaustion, recovery after transient failures, and
``sample_structured``'s BadRequestError → json_object fallback.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import httpx
import openai
import pytest

from silisocs.runtime.language_models import OpenAICompatibleLanguageModel
from silisocs.runtime.telemetry.collector import SimMetricsCollector


def _model(max_retries: int = 2) -> OpenAICompatibleLanguageModel:
    model = OpenAICompatibleLanguageModel(
        model_name="x",
        api_key="k",
        api_base="http://localhost:8000/v1",
        debug=False,
    )
    model._max_retries = max_retries
    model._backoff_base_seconds = 0.0
    model._backoff_max_seconds = 0.0
    return model


def _api_error() -> openai.APIError:
    return openai.APIError("boom", httpx.Request("POST", "http://x"), body=None)


def _text_response(content: str) -> MagicMock:
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("silisocs.runtime.language_models.base.time.sleep", lambda *_: None)


def test_sample_text_raises_after_bounded_retries(monkeypatch) -> None:
    model = _model(max_retries=2)
    create = MagicMock(side_effect=_api_error())
    model._client = MagicMock()
    model._client.chat.completions.create = create

    with pytest.raises(RuntimeError, match="bounded retries") as raised:
        model.sample_text("hello")
    assert isinstance(raised.value.__cause__, openai.APIError)

    assert create.call_count == model._max_retries + 1  # one attempt per retry budget
    assert model.get_retry_counters(phase="all")["failed_calls_total"] >= 1


def test_sample_text_recovers_after_transient_errors(monkeypatch) -> None:
    model = _model(max_retries=5)
    create = MagicMock(side_effect=[_api_error(), _api_error(), _text_response("the answer")])
    model._client = MagicMock()
    model._client.chat.completions.create = create

    assert model.sample_text("hi") == "the answer"
    assert create.call_count == 3
    assert model.get_retry_counters(phase="all")["calls_total"] >= 1


def test_sample_structured_falls_back_to_json_object_on_bad_request(monkeypatch) -> None:
    model = _model(max_retries=3)
    bad = openai.BadRequestError(
        "response_format of type json_schema is not supported",
        response=httpx.Response(400, request=httpx.Request("POST", "http://x")),
        body=None,
    )
    # First call (json_schema mode) raises BadRequestError; the fallback json_object
    # call then returns a valid object.
    create = MagicMock(side_effect=[bad, _text_response(json.dumps({"k": 1}))])
    model._client = MagicMock()
    model._client.chat.completions.create = create

    collector = SimMetricsCollector.get()
    before = collector.counter("structured_output_downgrades")
    out = model.sample_structured("prompt", {"title": "t", "type": "object"})
    assert out == {"k": 1}
    assert create.call_count == 2  # schema attempt + fallback attempt, no extra retries
    assert collector.counter("structured_output_downgrades") == before + 1
    # The downgrade sticks: the next call goes straight to json_object mode.
    create.side_effect = [_text_response(json.dumps({"k": 2}))]
    assert model.sample_structured("prompt", {"title": "t", "type": "object"}) == {"k": 2}
    assert create.call_args.kwargs["response_format"] == {"type": "json_object"}
    assert collector.counter("structured_output_downgrades") == before + 1


def _status_error(cls: type[openai.APIStatusError], status: int) -> openai.APIStatusError:
    request = httpx.Request("POST", "http://x")
    return cls("err", response=httpx.Response(status, request=request), body=None)


@pytest.mark.parametrize(
    "error",
    [
        _status_error(openai.AuthenticationError, 401),
        _status_error(openai.NotFoundError, 404),
        _status_error(openai.BadRequestError, 400),
    ],
    ids=["bad-key", "unknown-model", "bad-request"],
)
def test_permanent_api_errors_raise_at_once_even_for_catch_all_calls(error) -> None:
    model = _model(max_retries=5)
    create = MagicMock(side_effect=error)
    model._client = MagicMock()
    model._client.chat.completions.create = create

    with pytest.raises(type(error)):
        model.sample_text("hi")
    with pytest.raises(type(error)):
        model.sample_tool_calls("hi", [{"type": "function", "function": {"name": "f"}}])

    assert create.call_count == 2  # one attempt each, no backoff loop
    assert model.get_retry_counters(phase="all")["failed_calls_total"] == 2


def test_structured_output_does_not_fall_back_on_an_unrelated_bad_request() -> None:
    model = _model(max_retries=3)
    overflow = openai.BadRequestError(
        "maximum context length exceeded",
        response=httpx.Response(400, request=httpx.Request("POST", "http://x")),
        body=None,
    )
    create = MagicMock(side_effect=overflow)
    model._client = MagicMock()
    model._client.chat.completions.create = create

    with pytest.raises(openai.BadRequestError):
        model.sample_structured("prompt", {"title": "t", "type": "object"})
    assert create.call_count == 1


def test_response_validation_errors_are_not_retried() -> None:
    model = _model(max_retries=3)
    error = openai.APIResponseValidationError(
        response=httpx.Response(200, request=httpx.Request("POST", "http://x")), body=None
    )
    create = MagicMock(side_effect=error)
    model._client = MagicMock()
    model._client.chat.completions.create = create

    with pytest.raises(openai.APIResponseValidationError):
        model.sample_text("hi")
    assert create.call_count == 1


def test_rate_limits_and_server_errors_are_retried() -> None:
    model = _model(max_retries=5)
    create = MagicMock(
        side_effect=[
            _status_error(openai.RateLimitError, 429),
            _status_error(openai.InternalServerError, 503),
            _text_response("ok"),
        ]
    )
    model._client = MagicMock()
    model._client.chat.completions.create = create

    assert model.sample_text("hi") == "ok"
    assert create.call_count == 3


def test_sdk_clients_do_not_retry_underneath_the_bounded_loop() -> None:
    assert _model()._client.max_retries == 0


def _tool_response(name: str | None) -> MagicMock:
    resp = _text_response("")
    call = MagicMock()
    call.function.name = name
    call.function.arguments = "{}"
    resp.choices[0].message.tool_calls = [call] if name else []
    resp.usage = MagicMock(prompt_tokens=10, completion_tokens=2, total_tokens=12)
    return resp


def test_a_retried_tool_call_counts_one_call_and_every_billed_token() -> None:
    model = _model(max_retries=3)
    model._temperature = 0.2
    create = MagicMock(side_effect=[_tool_response(None), _tool_response("f")])
    model._client = MagicMock()
    model._client.chat.completions.create = create

    calls = model.sample_tool_calls("hi", [{"type": "function", "function": {"name": "f"}}])

    assert [call.name for call in calls] == ["f"]
    assert model.get_retry_counters(phase="all") == {
        "calls_total": 1,
        "failed_calls_total": 0,
        "retries_total": 1,
    }
    assert model.get_usage_counters()["prompt_tokens"] == 20  # both billed attempts
    assert create.call_args.kwargs["temperature"] == 0.2  # sim.llm.temperature, not 0.5


def test_structured_output_meters_a_billed_reply_it_cannot_parse() -> None:
    model = _model(max_retries=1)
    bad, good = _text_response("not json"), _text_response(json.dumps({"k": 1}))
    for resp in (bad, good):
        resp.usage = MagicMock(prompt_tokens=7, completion_tokens=1, total_tokens=8)
    model._client = MagicMock()
    model._client.chat.completions.create = MagicMock(side_effect=[bad, good])

    assert model.sample_structured("p", {"title": "t", "type": "object"}) == {"k": 1}
    assert model.get_usage_counters()["prompt_tokens"] == 14


def test_usage_lands_in_the_calling_turn_phase_not_the_model_wide_one() -> None:
    model = _model()
    resp = _text_response("ok")
    resp.usage = MagicMock(prompt_tokens=5, completion_tokens=1, total_tokens=6)
    model._client = MagicMock()
    model._client.chat.completions.create = MagicMock(return_value=resp)
    model.set_retry_phase("probe")  # a concurrent sweep's model-wide bracket

    model.set_runtime_context(agent_name="a", phase="action")
    model.sample_text("hi")
    model.clear_runtime_context()

    assert model.get_usage_counters("action")["prompt_tokens"] == 5
    assert model.get_usage_counters("probe")["prompt_tokens"] == 0


def test_empty_choice_reply_is_an_unmatched_attempt_not_a_crash() -> None:
    from silisocs.runtime.language_models.base import extract_choice_response

    assert extract_choice_response("  \n ") == ""


def test_openai_compatible_never_sends_the_openai_key(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-secret")
    model = OpenAICompatibleLanguageModel(model_name="x", api_base="http://third.party/v1")
    assert model._client.api_key != "sk-openai-secret"


def test_openai_provider_honors_api_base(monkeypatch) -> None:
    from silisocs.runtime.language_models import select_large_language_model

    model = select_large_language_model(
        "gpt-4o-mini",
        "log.jsonl",
        False,
        provider="openai",
        api_key="k",
        api_base="http://proxy.local/v1",
    )
    assert str(model._client.base_url).startswith("http://proxy.local/v1")


def _raw_tool_call(name: str | None, arguments: str) -> MagicMock:
    call = MagicMock()
    call.function.name = name
    call.function.arguments = arguments
    return call


@pytest.mark.parametrize(
    ("name", "arguments", "match"),
    [
        ("post", "{not json", "malformed JSON"),
        ("", '{"a": 1}', "without a name"),
        ("post", "[1,2]", "must be a JSON object"),
    ],
    ids=["malformed-json", "blank-name", "non-object"],
)
def test_parse_tool_call_rejects_a_malformed_call(name: str, arguments: str, match: str) -> None:
    from silisocs.runtime.language_models.openai import _parse_tool_call

    with pytest.raises(ValueError, match=match):
        _parse_tool_call(_raw_tool_call(name, arguments))


def test_parse_tool_call_returns_a_typed_call() -> None:
    from silisocs.runtime.language_models.openai import _parse_tool_call
    from silisocs.runtime.types import ToolCall

    assert _parse_tool_call(_raw_tool_call("name", '{"a": 1}')) == ToolCall("name", {"a": 1})


def test_a_malformed_tool_call_is_re_asked_but_a_type_error_is_not() -> None:
    """``catch_all`` covers the reply we could not use, never a programming error."""
    model = _model(max_retries=3)
    bad, good = _tool_response("f"), _tool_response("f")
    bad.choices[0].message.tool_calls = [_raw_tool_call("f", "{not json")]
    create = MagicMock(side_effect=[bad, good])
    model._client = MagicMock()
    model._client.chat.completions.create = create

    calls = model.sample_tool_calls("hi", [{"type": "function", "function": {"name": "f"}}])
    assert [call.name for call in calls] == ["f"]
    assert create.call_count == 2

    create = MagicMock(side_effect=TypeError("unexpected keyword argument"))
    model._client.chat.completions.create = create
    with pytest.raises(TypeError):
        model.sample_tool_calls("hi", [{"type": "function", "function": {"name": "f"}}])
    assert create.call_count == 1
