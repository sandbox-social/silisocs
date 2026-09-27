"""Language-model provider selection."""

import os
from collections.abc import Callable
from typing import Any

from silisocs.runtime.class_loading import instantiate_with_supported_kwargs, load_attr
from silisocs.runtime.language_models.base import LanguageModel, NoLanguageModel
from silisocs.runtime.language_models.catalog import (
    BUILT_IN_PROVIDERS,
    OPENAI_COMPATIBLE_PRESETS,
)
from silisocs.runtime.language_models.openai import OpenAILanguageModel
from silisocs.runtime.language_models.openai_compatible import OpenAICompatibleLanguageModel
from silisocs.runtime.language_models.registry import (
    available_llm_providers,
    get_llm_provider,
    instantiate_provider,
)
from silisocs.runtime.language_models.scripted import ScriptedLanguageModel


def select_large_language_model(
    model_name: str,
    log_file: str,
    debug_mode: bool,
    disable_language_model: bool = False,
    api_base: str | None = None,
    api_key: str | None = None,
    temperature: float = 0.5,
    provider: str | None = None,
    extra_kwargs: dict[str, Any] | None = None,
) -> LanguageModel:
    """Build the language model ``sim.llm`` selects.

    Resolution order: ``disable_language_model`` forces ``disabled``; the reserved
    core names (:data:`BUILT_IN_PROVIDERS`) come next; then registered providers
    and dotted class paths; then the OpenAI-compatible presets.
    """
    normalized_provider = (
        "disabled" if disable_language_model else str(provider or "").strip().lower()
    )
    if not normalized_provider:
        raise ValueError(
            "sim.llm.provider is required: openai | openai_compatible | scripted | disabled."
        )
    # The keyword contract every provider constructor receives (custom ones included).
    settings: dict[str, Any] = {
        "model_name": model_name,
        "log_file": log_file,
        "debug": debug_mode,
        "api_base": api_base,
        "api_key": api_key,
        "temperature": temperature,
        "extra_kwargs": extra_kwargs,
    }

    built_in = _BUILT_IN_BUILDERS.get(normalized_provider)
    if built_in is not None:
        return built_in(settings)
    # Registered providers and dotted class paths resolve *before* the preset table,
    # so a user registration whose name collides with a preset (e.g. 'ollama') wins.
    # Reserved core names above stay non-shadowable; presets apply otherwise.
    custom = _custom_provider_model(normalized_provider, provider, settings)
    if custom is not None:
        return custom
    if normalized_provider in OPENAI_COMPATIBLE_PRESETS:
        return _preset_model(normalized_provider, settings)

    known = ", ".join([*BUILT_IN_PROVIDERS, *OPENAI_COMPATIBLE_PRESETS, *available_llm_providers()])
    raise ValueError(
        f"Unknown sim.llm.provider '{provider}'. Available: {known}. "
        "Custom providers: register with @register_llm_provider or use a "
        "fully qualified class path."
    )


def _scripted_model(settings: dict[str, Any]) -> LanguageModel:
    """Build the offline deterministic (scripted) model.

    It has no request body, so its ``extra_kwargs`` are constructor params
    (text_response, tool_calls, behavior_class_path, ...): a typo there is a
    config error, not an ignored API field.
    """
    return instantiate_with_supported_kwargs(
        ScriptedLanguageModel,
        {
            "log_file": settings["log_file"],
            "debug": settings["debug"],
            **dict(settings["extra_kwargs"] or {}),
        },
        config_path="sim.llm.extra_kwargs (provider 'scripted')",
    )


def _openai_model(settings: dict[str, Any]) -> LanguageModel:
    """Build an OpenAI API model, keyed by ``sim.llm.api_key`` or ``OPENAI_API_KEY``."""
    effective_api_key = settings["api_key"] or os.getenv("OPENAI_API_KEY")
    if not effective_api_key:
        raise ValueError("OPENAI_API_KEY or sim.llm.api_key is required for provider=openai.")
    return OpenAILanguageModel(**{**settings, "api_key": effective_api_key})


def _openai_compatible_model(settings: dict[str, Any]) -> LanguageModel:
    """Build a model for the OpenAI-compatible HTTP API at ``sim.llm.api_base``."""
    return OpenAICompatibleLanguageModel(
        **{**settings, "api_base": str(settings["api_base"] or "")}
    )


# The reserved core provider names (BUILT_IN_PROVIDERS); nothing may shadow them.
_BUILT_IN_BUILDERS: dict[str, Callable[[dict[str, Any]], LanguageModel]] = {
    "disabled": lambda _settings: NoLanguageModel(),
    "scripted": _scripted_model,
    "openai": _openai_model,
    "openai_compatible": _openai_compatible_model,
}


def _custom_provider_model(
    normalized_provider: str, provider: str | None, settings: dict[str, Any]
) -> LanguageModel | None:
    """Build a registered provider or dotted class path; ``None`` when ``provider`` is neither."""
    custom_factory = get_llm_provider(normalized_provider)
    if custom_factory is None and "." in str(provider or ""):
        try:
            custom_factory = load_attr(str(provider).strip())
        except (ImportError, AttributeError) as exc:
            raise ValueError(
                f"sim.llm.provider '{provider}' looks like a class path but cannot "
                f"be imported: {exc}"
            ) from exc
    if custom_factory is None:
        return None
    built = instantiate_provider(
        custom_factory, settings, provider=str(provider or normalized_provider)
    )
    if not isinstance(built, LanguageModel):
        raise TypeError(
            f"Custom provider '{provider}' returned {type(built).__name__}, "
            "not a silisocs LanguageModel."
        )
    return built


def _preset_model(normalized_provider: str, settings: dict[str, Any]) -> LanguageModel:
    """Build an OpenAI-compatible preset with its default base URL and API-key env var."""
    preset_base, key_env = OPENAI_COMPATIBLE_PRESETS[normalized_provider]
    effective_api_key = settings["api_key"] or (os.getenv(key_env) if key_env else None)
    if key_env and not effective_api_key:
        raise ValueError(
            f"{key_env} or sim.llm.api_key is required for provider={normalized_provider}."
        )
    return OpenAICompatibleLanguageModel(
        **{
            **settings,
            "api_base": str(settings["api_base"] or "").strip() or preset_base,
            "api_key": effective_api_key,
        }
    )
