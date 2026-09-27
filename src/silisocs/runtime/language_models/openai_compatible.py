"""OpenAI-compatible language-model provider."""

from typing import Any

from silisocs.runtime.language_models.openai import OpenAILanguageModel

# Sent when an endpoint needs no key: never fall back to OPENAI_API_KEY, which
# would hand the user's OpenAI credential to an arbitrary third-party endpoint.
PLACEHOLDER_API_KEY = "openai-compatible-api-key"


class OpenAICompatibleLanguageModel(OpenAILanguageModel):
    """Language model for OpenAI-compatible endpoints such as vLLM or Ollama."""

    def __init__(
        self,
        model_name: str,
        *,
        api_base: str,
        api_key: str | None = None,
        temperature: float = 0.5,
        log_file: str = "prompts_and_outputs.jsonl",
        debug: bool | None = True,
        extra_kwargs: dict[str, Any] | None = None,
    ) -> None:
        if not str(api_base or "").strip():
            raise ValueError("OpenAICompatibleLanguageModel requires api_base.")
        super().__init__(
            model_name=model_name,
            api_key=api_key or PLACEHOLDER_API_KEY,
            api_base=api_base,
            temperature=temperature,
            log_file=log_file,
            debug=debug,
            extra_kwargs=extra_kwargs,
        )
