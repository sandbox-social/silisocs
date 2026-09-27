"""Harness upstreams come from the model's public hooks, never its concrete class.

A custom OpenAI-compatible provider that does NOT subclass ``OpenAILanguageModel`` can
serve harness agents by implementing ``chat_endpoint()``; an ``offline`` model gets a
scripted upstream; the proxy's usage accumulator is the shared telemetry primitive.
"""

from __future__ import annotations

from typing import Any, ClassVar

import pytest

from silisocs.agents.harness.proxy import UsageAccumulator
from silisocs.agents.harness.runtime import _upstream_from_model
from silisocs.runtime.language_models import ChatEndpoint, LanguageModel, ModelTelemetry


class _GatewayModel(LanguageModel):
    """A custom provider speaking OpenAI-compatible HTTP through its own client."""

    def __init__(self) -> None:
        self.model_name = "gateway-model"

    def sample_text(self, prompt: str, **kwargs: Any) -> str:
        del prompt, kwargs
        return ""

    def chat_endpoint(self) -> ChatEndpoint:
        return ChatEndpoint("https://gateway.example/v1", "gw-key", "served-name")


class _OfflineModel(LanguageModel):
    offline: ClassVar[bool] = True

    def sample_text(self, prompt: str, **kwargs: Any) -> str:
        del prompt, kwargs
        return ""


class _NoEndpointModel(LanguageModel):
    def sample_text(self, prompt: str, **kwargs: Any) -> str:
        del prompt, kwargs
        return ""


def test_custom_provider_with_chat_endpoint_forwards() -> None:
    assert _upstream_from_model(_GatewayModel()) == {
        "kind": "http",
        "base_url": "https://gateway.example/v1",
        "api_key": "gw-key",
        "model_label": "served-name",
    }


def test_offline_custom_provider_is_scripted() -> None:
    assert _upstream_from_model(_OfflineModel()) == {
        "kind": "scripted",
        "model_label": "_OfflineModel",
    }


def test_provider_without_an_endpoint_still_fails_loudly() -> None:
    with pytest.raises(TypeError, match="chat_endpoint"):
        _upstream_from_model(_NoEndpointModel())


def test_usage_accumulator_is_the_model_telemetry_primitive() -> None:
    acc = UsageAccumulator("harness-model")
    assert isinstance(acc, ModelTelemetry)
    assert acc.model_name == "harness-model"
    acc.record_retry(0, success=True, phase="action")
    assert acc.retry_history() == [0]
    assert acc.max_retries is None
