"""Static language-model provider metadata with no SDK imports."""

from __future__ import annotations

from silisocs.runtime.language_models.registry import get_llm_provider

BUILT_IN_PROVIDERS = ("openai", "openai_compatible", "scripted", "disabled")

# provider -> (OpenAI-compatible base URL, API-key environment variable)
OPENAI_COMPATIBLE_PRESETS: dict[str, tuple[str, str | None]] = {
    "anthropic": ("https://api.anthropic.com/v1/", "ANTHROPIC_API_KEY"),
    "gemini": (
        "https://generativelanguage.googleapis.com/v1beta/openai/",
        "GEMINI_API_KEY",
    ),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "together": ("https://api.together.xyz/v1", "TOGETHER_API_KEY"),
    "deepseek": ("https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    "mistral": ("https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    "fireworks": ("https://api.fireworks.ai/inference/v1", "FIREWORKS_API_KEY"),
    "xai": ("https://api.x.ai/v1", "XAI_API_KEY"),
    "ollama": ("http://localhost:11434/v1", None),
}


def provider_api_key_env(provider: str) -> str | None:
    """The environment variable ``provider`` reads its API key from, if it has one.

    ``openai`` and the presets answer from this module; a registered custom
    provider answers with its factory's optional ``api_key_env`` attribute. Used
    by tools that check a key is present before launching (Studio's preflight).
    """
    name = str(provider).strip().lower()
    if name == "openai":
        return "OPENAI_API_KEY"
    if name in OPENAI_COMPATIBLE_PRESETS:
        return OPENAI_COMPATIBLE_PRESETS[name][1]
    env = getattr(get_llm_provider(name), "api_key_env", None)
    return env if isinstance(env, str) and env else None
