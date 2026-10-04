"""The LanguageModel base owns telemetry, retries, identity and roster for every provider.

A custom provider (``register_llm_provider`` / ``class_path``) that implements only
``sample_text`` must get ``model_name``, usage/retry counters, the bounded retry loop
and the roster hook for free, and the run-level readers must read that PUBLIC surface
(never ``_model_name`` / ``_retry_history`` / ``_max_retries``).
"""

from __future__ import annotations

import logging
import random
from types import SimpleNamespace
from typing import Any

import pytest

from silisocs.runtime.execution.session import _share_agent_names
from silisocs.runtime.language_models import (
    ChatEndpoint,
    LanguageModel,
    ModelTelemetry,
    NoLanguageModel,
    OpenAILanguageModel,
    ScriptedLanguageModel,
)
from silisocs.runtime.language_models.base import model_turn_context
from silisocs.runtime.telemetry.model_metrics import (
    capture_retry_counters,
    collect_retry_telemetry,
    collect_usage_summary,
)


class _CustomModel(LanguageModel):
    """What an extension author writes: ``sample_text`` over some client, nothing else."""

    def __init__(self, *, model_name: str = "my-llm", failures: list[Exception] | None = None):
        self.model_name = model_name  # assignable: authors write this naturally
        self._failures = list(failures or [])
        self.attempts = 0

    def sample_text(self, prompt: str, **kwargs: Any) -> str:
        del kwargs

        def _attempt(attempt: int) -> str:
            del attempt
            self.attempts += 1
            if self._failures:
                raise self._failures.pop(0)
            self._record_token_usage(10, 3)
            return f"echo {prompt}"

        return self._retry_request(_attempt, label="custom call")


@pytest.fixture(autouse=True)
def _fast_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIM_LLM_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("SIM_LLM_BACKOFF_MAX_SECONDS", "0")
    monkeypatch.setattr("silisocs.runtime.language_models.base.time.sleep", lambda *_: None)


def test_model_name_defaults_to_class_and_is_assignable() -> None:
    assert NoLanguageModel().model_name == "NoLanguageModel"
    assert _CustomModel(model_name="llama-3").model_name == "llama-3"
    openai_model = OpenAILanguageModel("gpt-4o-mini", api_key="k")
    assert openai_model.model_name == "gpt-4o-mini"


def test_every_provider_has_zeroed_counters_before_any_call() -> None:
    for model in (NoLanguageModel(), ScriptedLanguageModel(), _CustomModel()):
        assert model.get_retry_counters() == {
            "calls_total": 0,
            "failed_calls_total": 0,
            "retries_total": 0,
        }
        assert model.get_usage_counters("probe")["total_tokens"] == 0
        assert model.retry_history() == []
        assert model.max_retries is None  # never ran the retry loop


def test_custom_provider_inherits_retries_and_telemetry() -> None:
    model = _CustomModel(failures=[ConnectionError("reset"), TimeoutError("slow")])
    model.set_runtime_context(agent_name="Alice", phase="action")
    assert model.sample_text("hi") == "echo hi"
    model.clear_runtime_context()

    assert model.attempts == 3
    assert model.get_retry_counters("action") == {
        "calls_total": 1,
        "failed_calls_total": 0,
        "retries_total": 2,
    }
    assert model.get_usage_counters("action")["prompt_tokens"] == 10
    assert model.get_usage_counters("probe")["prompt_tokens"] == 0
    assert model.retry_history() == [2]
    assert model.max_retries == 50  # the SIM_LLM_MAX_RETRIES default, resolved on use


def test_base_does_not_retry_a_programming_error() -> None:
    model = _CustomModel(failures=[KeyError("bug")])
    with pytest.raises(KeyError):
        model.sample_text("hi")
    assert model.attempts == 1
    assert model.get_retry_counters()["failed_calls_total"] == 1


def test_retry_budget_exhaustion_names_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIM_LLM_MAX_RETRIES", "1")
    model = _CustomModel(model_name="flaky", failures=[ConnectionError()] * 5)
    with pytest.raises(RuntimeError, match="model=flaky") as raised:
        model.sample_text("hi")
    assert isinstance(raised.value.__cause__, ConnectionError)
    assert model.attempts == 2


def test_openai_backoff_and_retry_settings_are_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIM_LLM_MAX_RETRIES", "7")
    monkeypatch.setenv("SIM_LLM_BACKOFF_BASE_SECONDS", "5")
    monkeypatch.setenv("SIM_LLM_BACKOFF_MAX_SECONDS", "30")
    model = OpenAILanguageModel("m", api_key="k")
    assert model.max_retries == 7  # read at construction, as before
    for attempt, floor in ((0, 5.0), (1, 10.0), (2, 20.0), (5, 30.0)):
        delay = model._retry_delay(attempt)
        assert floor <= delay <= floor + 5.0


def test_run_summaries_read_the_public_surface() -> None:
    model = _CustomModel(model_name="my-llm", failures=[ConnectionError()])
    model.sample_text("hi")

    telemetry = collect_retry_telemetry([model], requested_workers=4)
    row = telemetry["per_model"][0]
    assert row["model"] == "my-llm"
    assert row["max_retries"] == 50
    assert row["retry_samples"] == 1
    assert row["retries_total"] == 1
    assert row["prompt_tokens"] == 10
    assert capture_retry_counters([model])[str(id(model))]["model"] == "my-llm"
    assert collect_usage_summary([model])["per_model"][0]["model"] == "my-llm"


def test_run_summaries_tolerate_an_object_without_the_surface() -> None:
    telemetry = collect_retry_telemetry([SimpleNamespace()], requested_workers=1)
    assert telemetry["calls_total"] == 0
    assert telemetry["per_model"][0]["model"] == "SimpleNamespace"
    assert telemetry["per_model"][0]["max_retries"] is None


def test_share_agent_names_uses_the_roster_hook() -> None:
    openai_model = OpenAILanguageModel("m", api_key="k")
    scripted = ScriptedLanguageModel()
    received: list[list[str]] = []

    class _RosterModel(_CustomModel):
        def set_agent_roster(self, names: Any) -> None:
            received.append(list(names))

    stray = SimpleNamespace(agent_names=["untouched"])
    _share_agent_names(
        {"a": openai_model, "b": scripted, "c": _RosterModel(), "d": NoLanguageModel(), "e": stray},
        ["Alice", "Bob"],
    )
    assert openai_model.agent_names == ["Alice", "Bob"]
    assert openai_model._agent_name_index["Alice"] == "Alice"  # log attribution index
    assert scripted.agent_names == ["Alice", "Bob"]
    assert received == [["Alice", "Bob"]]
    assert stray.agent_names == ["untouched"]  # not a LanguageModel: not duck-typed into


def test_chat_endpoint_hook_and_offline_flag() -> None:
    assert _CustomModel().chat_endpoint() is None
    assert not _CustomModel.offline
    assert ScriptedLanguageModel.offline
    assert NoLanguageModel.offline
    endpoint = OpenAILanguageModel("gpt-4o-mini", api_key="sk-secret").chat_endpoint()
    assert endpoint == ChatEndpoint("https://api.openai.com/v1", "sk-secret", "gpt-4o-mini")
    assert "sk-secret" not in repr(endpoint)


def test_model_telemetry_is_one_primitive() -> None:
    telemetry = ModelTelemetry("label")
    telemetry.record_usage(4, 2, phase="Probe")
    telemetry.record_call_without_usage(phase="routing")  # unbucketed -> other
    telemetry.record_retry(3, success=False, phase="action")
    assert telemetry.get_usage_counters("probe")["total_tokens"] == 6
    assert telemetry.get_usage_counters("other")["calls_without_usage"] == 1
    assert telemetry.get_usage_counters("all")["calls_with_usage"] == 1
    assert telemetry.get_retry_counters("action")["failed_calls_total"] == 1
    assert telemetry.get_retry_counters("unknown-phase")["retries_total"] == 3
    assert telemetry.retry_history() == [3]


def test_run_summaries_tolerate_counter_methods_without_a_phase() -> None:
    """Regression: a provider whose counter methods take no ``phase`` must not raise."""

    class _NoPhaseModel(_CustomModel):
        def get_retry_counters(self) -> dict[str, int]:  # type: ignore[override]
            return {"calls_total": 2, "failed_calls_total": 0, "retries_total": 1}

        def get_usage_counters(self) -> dict[str, int]:  # type: ignore[override]
            return {"prompt_tokens": 5}

    model = _NoPhaseModel()
    telemetry = collect_retry_telemetry([model], requested_workers=1)
    assert telemetry["per_model"][0]["retries_total"] == 1
    assert capture_retry_counters([model])[str(id(model))]["calls_total"] == 2
    assert collect_usage_summary([model])["per_model"][0]["prompt_tokens"] == 5


# --------------------------------------------------------------- retry policy


def _retry(model: LanguageModel, failures: list[Exception], *, catch_all: bool) -> int:
    """Run the bounded retry loop over ``failures`` then a success; return the attempts."""
    attempts = 0

    def _attempt(attempt: int) -> str:
        nonlocal attempts
        del attempt
        attempts += 1
        if failures:
            raise failures.pop(0)
        return "ok"

    assert model._retry_request(_attempt, label="call", catch_all=catch_all) == "ok"
    return attempts


def test_catch_all_retries_a_bad_reply_but_not_a_programming_error() -> None:
    model = _CustomModel()
    assert _retry(model, [ValueError("unparsable reply")], catch_all=True) == 2

    attempts = 0

    def _attempt(attempt: int) -> str:
        nonlocal attempts
        del attempt
        attempts += 1
        raise TypeError("bad argument")

    with pytest.raises(TypeError):
        model._retry_request(_attempt, label="call", catch_all=True)
    assert attempts == 1


def test_connection_errors_are_retried_without_catch_all() -> None:
    model = _CustomModel()
    assert _retry(model, [ConnectionError("reset")], catch_all=False) == 2
    with pytest.raises(ValueError):  # a bad reply is only re-asked for parsed calls
        _retry(model, [ValueError("nope")], catch_all=False)


def test_backoff_jitter_does_not_advance_the_seeded_global_random() -> None:
    """The global ``random`` is simulation state; network flakiness must not move it."""
    model = _CustomModel()
    model._backoff_base_seconds = 0.001  # a real draw from the jitter generator
    model._backoff_max_seconds = 0.01
    random.seed(1)
    state = random.getstate()

    assert _retry(model, [ConnectionError(), ConnectionError()], catch_all=False) == 3

    assert random.getstate() == state


def test_retry_warning_goes_to_the_base_module_logger(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    model = _CustomModel(model_name="flaky")
    with caplog.at_level(logging.WARNING, logger="silisocs.runtime.language_models.base"):
        _retry(model, [ConnectionError("reset")], catch_all=False)

    records = [r for r in caplog.records if r.name == "silisocs.runtime.language_models.base"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "model=flaky" in records[0].getMessage()
    assert "reset" in records[0].getMessage()
    assert capsys.readouterr().out == ""  # logged, never printed


# -------------------------------------------------------- model_turn_context


def test_nested_model_turn_context_restores_the_outer_context() -> None:
    model = ScriptedLanguageModel()
    agent = SimpleNamespace(name="Alice", model=model)

    with model_turn_context(agent, phase="action", episode_idx=3):
        assert model.runtime_context() == {
            "agent_name": "Alice",
            "episode_idx": 3,
            "phase": "action",
        }
        with model_turn_context(agent, phase="routing"):
            assert model.runtime_context()["phase"] == "routing"
        inner_done = model.runtime_context()
        assert inner_done["phase"] == "action"
        assert inner_done["episode_idx"] == 3
        assert inner_done["agent_name"] == "Alice"
    assert model.runtime_context() == {}
