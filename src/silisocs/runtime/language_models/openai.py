"""OpenAI chat-completions language-model provider."""

import asyncio
import json
import logging
import os
import threading
from collections.abc import Collection, Sequence
from typing import Any, cast

import httpx
import openai

from silisocs.runtime.io import write_jsonl_item
from silisocs.runtime.language_models.base import (
    DEFAULT_MAX_TOKENS,
    DEFAULT_TERMINATORS,
    DEFAULT_TIMEOUT_SECONDS,
    ChatEndpoint,
    InvalidResponseError,
    LanguageModel,
    extract_choice_response,
)
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from silisocs.runtime.types import ToolCall

_MAX_MULTIPLE_CHOICE_ATTEMPTS = 20
_DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
_STRUCTURED_TIMEOUT_SECONDS = 120.0
# HTTP statuses worth retrying: request timeout, conflict, rate limit (5xx too).
# Every other 4xx (bad request, auth, unknown model, context overflow) fails the
# same way on every attempt, so it raises at once instead of backing off.
_RETRYABLE_STATUSES = frozenset({408, 409, 429})


def _is_retryable(exc: Exception, *, catch_all: bool) -> bool:
    """Whether a failed request attempt is worth retrying."""
    if isinstance(exc, openai.APIStatusError):
        return exc.status_code in _RETRYABLE_STATUSES or exc.status_code >= 500
    if isinstance(exc, openai.APIResponseValidationError):  # same reply on every attempt
        return False
    if isinstance(exc, openai.APIError):  # connection/timeout, or an error body without status
        return True
    # A reply we could not use (no tool calls, malformed arguments, non-object JSON)
    # is re-asked; a programming or configuration error is not.
    return catch_all and isinstance(exc, (ValueError, InvalidResponseError))


_LOGGER = logging.getLogger(__name__)


def _rejects_schema(exc: openai.BadRequestError) -> bool:
    """Whether a 400 is the provider refusing ``response_format``/``json_schema``."""
    text = str(exc).lower()
    return any(marker in text for marker in ("response_format", "json_schema", "schema"))


def _rejects_schema_mode(exc: openai.BadRequestError) -> bool:
    """Whether a 400 refuses json_schema mode itself (sticky), not one schema's content."""
    text = str(exc).lower()
    return "response_format" in text or "json_schema" in text


def dynamically_adjust_temperature(attempt: int, max_attempts: int) -> float:
    if max_attempts <= 1:
        return 0.0
    return min(1.5, 0.1 + (attempt / max_attempts))


class OpenAILanguageModel(LanguageModel):
    """Language model backed by the official OpenAI chat-completions API."""

    # Set once the provider rejects json_schema structured output; later calls go
    # straight to json_object mode instead of paying for a rejected request each time.
    _json_schema_rejected: bool = False

    def __init__(
        self,
        model_name: str,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        temperature: float = 0.5,
        log_file: str = "prompts_and_outputs.jsonl",
        debug: bool | None = True,
        debug_log_max_chars: int = 20_000,
        extra_kwargs: dict[str, Any] | None = None,
    ):
        if api_key is None:
            api_key = os.environ["OPENAI_API_KEY"]
        self._api_key = api_key
        self._api_base = api_base
        self._model_name = model_name
        self._temperature = temperature
        self._extra_kwargs = dict(extra_kwargs or {})
        # max_retries=0: the bounded retry loop below owns retries; the SDK's own
        # (default 2) would nest inside it and multiply every attempt.
        client_kwargs = {
            "api_key": self._api_key,
            "max_retries": 0,
            "http_client": httpx.Client(
                limits=httpx.Limits(max_connections=1024, max_keepalive_connections=256),
                timeout=httpx.Timeout(timeout=180.0, connect=30.0),
            ),
        }
        if api_base:
            client_kwargs["base_url"] = api_base
        self._client = cast(Any, openai.OpenAI)(**client_kwargs)
        # Async twin of the client, created lazily on first *_async call so
        # sync-only runs never build it. httpx.AsyncClient binds its pool to the
        # loop of first use, and the engine tears its event loop down at the end
        # of each run (creating a fresh one next run), so the client is keyed by
        # the loop it was built on and rebuilt whenever the running loop changes
        # — otherwise a model reused across runs would call on a closed loop.
        self._async_client: Any | None = None
        self._async_client_loop: Any | None = None
        self._async_client_guard = threading.Lock()
        self._log_file = log_file
        self.debug = debug
        # Per-record cap on logged prompt/output text. Debug logging writes the
        # FULL prompt of every LLM call to one JSONL; as histories grow this
        # becomes GBs per episode and the async writer back-pressures the turn
        # workers. <= 0 disables truncation.
        self.debug_log_max_chars = int(debug_log_max_chars)
        self.agent_names: list[str] = []
        self._agent_name_index: dict[str, str] = {}
        self._configure_retries()  # SIM_LLM_MAX_RETRIES / SIM_LLM_BACKOFF_* at build time

    def chat_endpoint(self) -> ChatEndpoint:
        return ChatEndpoint(
            base_url=str(self._api_base or _DEFAULT_OPENAI_BASE_URL),
            api_key=str(self._api_key or ""),
            model=self.model_name,
        )

    def set_agent_roster(self, names: Sequence[str]) -> None:
        """Index the roster so a log row outside a turn can still name its agent."""
        super().set_agent_roster(names)
        self._rebuild_agent_name_index()

    def _request_kwargs(self, **kwargs: Any) -> dict[str, Any]:
        merged = dict(kwargs)
        merged.update(self._extra_kwargs)
        return merged

    def _get_async_client(self) -> Any:
        """Return the AsyncOpenAI client bound to the CURRENT running loop.

        Built lazily and rebuilt whenever the running event loop differs from the
        one the cached client was created on (the engine replaces its loop each
        run). Called only from ``*_async`` methods, which always run on the loop,
        so ``get_running_loop()`` is valid here.
        """
        running_loop = asyncio.get_running_loop()
        client = self._async_client
        if client is None or self._async_client_loop is not running_loop:
            with self._async_client_guard:
                client = self._async_client
                if client is None or self._async_client_loop is not running_loop:
                    client_kwargs: dict[str, Any] = {
                        "api_key": self._api_key,
                        "max_retries": 0,
                        "http_client": httpx.AsyncClient(
                            limits=httpx.Limits(
                                max_connections=1024, max_keepalive_connections=256
                            ),
                            timeout=httpx.Timeout(timeout=180.0, connect=30.0),
                        ),
                    }
                    if self._api_base:
                        client_kwargs["base_url"] = self._api_base
                    client = cast(Any, openai.AsyncOpenAI)(**client_kwargs)
                    # The previous client (if any) was bound to a now-replaced
                    # loop; drop the reference and let it be GC'd with that loop.
                    self._async_client = client
                    self._async_client_loop = running_loop
        return client

    def _truncate_for_log(self, text: str) -> str:
        limit = self.debug_log_max_chars
        if limit <= 0 or len(text) <= limit:
            return text
        head = limit * 3 // 4
        tail = limit - head
        return f"{text[:head]}\n...[log truncated {len(text) - limit} chars]...\n{text[-tail:]}"

    def _log(self, prompt: str, output: str, *, usage: tuple[int, int] | None = None):
        if not self.debug:
            return
        prompt = self._truncate_for_log(prompt)
        output = self._truncate_for_log(output)
        turn = self.runtime_context()
        agent_name = turn.get("agent_name")
        if not agent_name:
            prefix = prompt[:110]
            index = getattr(self, "_agent_name_index", {})
            for token_len in (30, 50, 80, 110):
                agent_name = index.get(prefix[:token_len])
                if agent_name:
                    break
            if not agent_name:
                agent_name = "not found"
        row: dict[str, Any] = {
            "prompt": prompt,
            "output": output,
            "episode_idx": _coerce_int(turn.get("episode_idx", -1)),
            "agent_name": str(agent_name),
            "phase": str(turn.get("phase") or ""),
            "tag": str(turn.get("tag") or ""),
        }
        if usage is not None:
            row["prompt_tokens"], row["completion_tokens"] = usage
        write_jsonl_item(row, self._log_file)

    def _rebuild_agent_name_index(self) -> None:
        index: dict[str, str] = {}
        for name in self.agent_names:
            for length in (30, 50, 80, 110):
                key = name[:length] if len(name) >= length else name
                index.setdefault(key, name)
        self._agent_name_index = index

    def _record_usage(self, response: Any) -> tuple[int, int] | None:
        """Accumulate token usage from a provider response; return (prompt, completion).

        Providers that omit ``usage`` (some OpenAI-compatible servers) are counted
        under ``calls_without_usage`` rather than guessed. Returns None when no
        usage was reported, so ``_log`` can record per-call tokens only when real.
        """
        usage = getattr(response, "usage", None)
        if usage is None:
            self._record_missing_usage()
            return None
        prompt_toks = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion_toks = int(getattr(usage, "completion_tokens", 0) or 0)
        total_toks = int(getattr(usage, "total_tokens", 0) or 0)
        self._record_token_usage(prompt_toks, completion_toks, total_tokens=total_toks)
        return prompt_toks, completion_toks

    def _text_request_kwargs(
        self,
        prompt: str,
        *,
        max_tokens: int,
        terminators: Collection[str] | None,
        temperature: float | None,
        timeout: float,
        media: Sequence[str] | None,
        seed: int | None,
    ) -> dict[str, Any]:
        """Build the chat.completions request for one ``sample_text`` call (shared
        by the sync and async paths).
        """
        if temperature is None:
            temperature = self._temperature
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": "You are a helpful, instruction-following assistant."}
        ]
        if media:
            content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
            content.extend({"type": "image_url", "image_url": {"url": url}} for url in media)
            messages.append({"role": "user", "content": content})
            stop_param = None
        else:
            messages.append({"role": "user", "content": prompt})
            stop_param = terminators
        kwargs = self._request_kwargs(
            model=self._model_name,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            seed=seed,
        )
        if stop_param is not None:
            kwargs["stop"] = stop_param
        return kwargs

    def _finish_sample_text(self, prompt: str, response: Any) -> str:
        """Extract, meter, and log one text completion (shared sync/async)."""
        answer = response.choices[0].message.content
        usage = self._record_usage(response)
        if answer is None:
            raise ValueError("Response content is None.")
        if self.debug:
            self._log(prompt, answer, usage=usage)
        return answer

    def sample_text(
        self,
        prompt: str,
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        terminators: Collection[str] | None = DEFAULT_TERMINATORS,
        temperature: float | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        media: Sequence[str] | None = None,
        seed: int | None = 0,
    ) -> str:
        request_kwargs = self._text_request_kwargs(
            prompt,
            max_tokens=max_tokens,
            terminators=terminators,
            temperature=temperature,
            timeout=timeout,
            media=media,
            seed=seed,
        )

        def _attempt(attempt: int) -> Any:
            del attempt
            return cast(Any, self._client.chat.completions.create)(**request_kwargs)

        response = self._retry_request(_attempt, label="LLM call")
        return self._finish_sample_text(prompt, response)

    async def sample_text_async(
        self,
        prompt: str,
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        terminators: Collection[str] | None = DEFAULT_TERMINATORS,
        temperature: float | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        media: Sequence[str] | None = None,
        seed: int | None = 0,
    ) -> str:
        """Loop-native ``sample_text``: awaits the AsyncOpenAI client instead of
        holding a thread per in-flight request.
        """
        request_kwargs = self._text_request_kwargs(
            prompt,
            max_tokens=max_tokens,
            terminators=terminators,
            temperature=temperature,
            timeout=timeout,
            media=media,
            seed=seed,
        )
        client = self._get_async_client()

        async def _attempt(attempt: int) -> Any:
            del attempt
            return await cast(Any, client.chat.completions.create)(**request_kwargs)

        response = await self._retry_request_async(_attempt, label="LLM call")
        return self._finish_sample_text(prompt, response)

    @staticmethod
    def _finish_choice_attempt(
        sample: str, responses: Sequence[str]
    ) -> tuple[int, str, dict[str, float]] | None:
        """Match one escalation attempt's sample against the allowed responses."""
        answer = extract_choice_response(sample)
        try:
            idx = responses.index(answer)
        except ValueError:
            return None
        return idx, responses[idx], {}

    def sample_choice(
        self,
        prompt: str,
        responses: Sequence[str],
        *,
        seed: int | None = None,
        **kwargs: Any,
    ) -> tuple[int, str, dict[str, float]]:
        del kwargs
        prompt = _choice_prompt(prompt, responses)
        sample = ""
        for attempts in range(_MAX_MULTIPLE_CHOICE_ATTEMPTS):
            temperature = dynamically_adjust_temperature(attempts, _MAX_MULTIPLE_CHOICE_ATTEMPTS)
            sample = self.sample_text(prompt, temperature=temperature, seed=seed)
            matched = self._finish_choice_attempt(sample, responses)
            if matched is not None:
                return matched
        raise InvalidResponseError(
            f"Too many multiple choice attempts.\nLast attempt: {sample}, "
            f"extracted: {extract_choice_response(sample)}"
        )

    async def sample_choice_async(
        self,
        prompt: str,
        responses: Sequence[str],
        *,
        seed: int | None = None,
        **kwargs: Any,
    ) -> tuple[int, str, dict[str, float]]:
        """Loop-native ``sample_choice``: the same temperature-escalation loop,
        awaiting ``sample_text_async`` per attempt (attempts stay sequential —
        each escalation depends on the previous failure).
        """
        del kwargs
        prompt = _choice_prompt(prompt, responses)
        sample = ""
        for attempts in range(_MAX_MULTIPLE_CHOICE_ATTEMPTS):
            temperature = dynamically_adjust_temperature(attempts, _MAX_MULTIPLE_CHOICE_ATTEMPTS)
            sample = await self.sample_text_async(prompt, temperature=temperature, seed=seed)
            matched = self._finish_choice_attempt(sample, responses)
            if matched is not None:
                return matched
        raise InvalidResponseError(
            f"Too many multiple choice attempts.\nLast attempt: {sample}, "
            f"extracted: {extract_choice_response(sample)}"
        )

    def _tool_request_kwargs(
        self, prompt: str, tools: list[dict[str, Any]], mode: str | None, **kwargs: Any
    ) -> tuple[dict[str, Any], bool]:
        """Build the tool-calling request and resolve the multi flag (shared sync/async)."""
        tool_mode = str(mode or "single").strip().lower()
        if tool_mode not in {"single", "multi"}:
            tool_mode = "single"
        multi = tool_mode == "multi"
        instruction = (
            "Call every function required to complete the user's request; "
            "you may call multiple functions."
            if multi
            else "Call the single most appropriate function to complete the user's request."
        )
        messages = [
            {"role": "system", "content": f"You are a helpful assistant. {instruction}"},
            {"role": "user", "content": prompt},
        ]
        request_kwargs = self._request_kwargs(
            model=self._model_name,
            messages=messages,
            tools=tools,
            tool_choice="required",
            # Single mode wants exactly one call; multi mode allows several.
            parallel_tool_calls=multi,
            **{"temperature": self._temperature, "timeout": DEFAULT_TIMEOUT_SECONDS, **kwargs},
        )
        return request_kwargs, multi

    def _finish_tool_calls(self, prompt: str, response: Any, multi: bool) -> list[ToolCall]:
        """Parse and log one tool-calls response; raises (so the retry loop
        re-attempts) when the model returned none.
        """
        msg = response.choices[0].message
        usage = self._record_usage(response)
        if not msg.tool_calls:
            raise ValueError("Model returned no tool calls.")
        parsed_calls = [_parse_tool_call(tc) for tc in msg.tool_calls]
        # Defensive: parallel_tool_calls=False should already yield one call,
        # but not every OpenAI-compatible provider honors it — enforce it here.
        if not multi:
            parsed_calls = parsed_calls[:1]
        self._log(
            prompt,
            "tool_calls:"
            + ", ".join(f"{call.name}({dict(call.arguments)})" for call in parsed_calls),
            usage=usage,
        )
        return parsed_calls

    def sample_tool_calls(
        self,
        prompt: str,
        tools: list[dict[str, Any]],
        mode: str | None = None,
        **kwargs: Any,
    ) -> list[ToolCall]:
        request_kwargs, multi = self._tool_request_kwargs(prompt, tools, mode, **kwargs)

        def _attempt(attempt: int) -> list[ToolCall]:
            del attempt
            response = cast(Any, self._client.chat.completions.create)(**request_kwargs)
            return self._finish_tool_calls(prompt, response, multi)

        return self._retry_request(_attempt, label="Tool call", catch_all=True)

    async def sample_tool_calls_async(
        self,
        prompt: str,
        tools: list[dict[str, Any]],
        mode: str | None = None,
        **kwargs: Any,
    ) -> list[ToolCall]:
        """Loop-native ``sample_tool_calls`` on the AsyncOpenAI client."""
        request_kwargs, multi = self._tool_request_kwargs(prompt, tools, mode, **kwargs)
        client = self._get_async_client()

        async def _attempt(attempt: int) -> list[ToolCall]:
            del attempt
            response = await cast(Any, client.chat.completions.create)(**request_kwargs)
            return self._finish_tool_calls(prompt, response, multi)

        return await self._retry_request_async(_attempt, label="Tool call", catch_all=True)

    def sample_structured(
        self,
        prompt: str,
        schema: dict[str, Any],
        *,
        max_tokens: int = 1200,
        temperature: float | None = None,
        **extra_request_kwargs: Any,
    ) -> dict[str, Any]:
        if temperature is None:
            temperature = self._temperature
        safe_schema_name = _safe_schema_name(str(schema.get("title") or "structured_response"))
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a helpful assistant. Return exactly one JSON object "
                    "matching the requested schema and no surrounding text."
                ),
            },
            {"role": "user", "content": prompt},
        ]

        response_format: dict[str, Any] = (
            {"type": "json_object"}
            if self._json_schema_rejected
            else {
                "type": "json_schema",
                "json_schema": {"name": safe_schema_name, "schema": schema, "strict": False},
            }
        )

        def _create() -> Any:
            return cast(Any, self._client.chat.completions.create)(
                **self._request_kwargs(
                    model=self._model_name,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout=_STRUCTURED_TIMEOUT_SECONDS,
                    response_format=response_format,
                    **extra_request_kwargs,
                )
            )

        def _attempt(attempt: int) -> dict[str, Any]:
            del attempt
            nonlocal response_format
            try:
                response = _create()
            except openai.BadRequestError as exc:
                # Only a rejected response_format falls back; any other 400 (e.g. a
                # context-length overflow) fails the same way in json_object mode.
                if response_format["type"] == "json_object" or not _rejects_schema(exc):
                    raise
                # The provider rejects json_schema: use plain json_object mode from now
                # on (for this model), counted as a degradation the run survived.
                if _rejects_schema_mode(exc):
                    self._note_json_schema_rejected(exc)
                response_format = {"type": "json_object"}
                response = _create()
            usage = self._record_usage(response)  # before parsing: the call was billed
            parsed = _parse_json_content(response.choices[0].message.content)
            self._log(prompt, json.dumps(parsed, ensure_ascii=True), usage=usage)
            return parsed

        return self._retry_request(_attempt, label="Structured output", catch_all=True)

    def _is_retryable(self, exc: Exception, *, catch_all: bool) -> bool:
        return _is_retryable(exc, catch_all=catch_all)

    def _note_json_schema_rejected(self, exc: Exception) -> None:
        if self._json_schema_rejected:
            return
        self._json_schema_rejected = True
        SimMetricsCollector.get().increment_counter("structured_output_downgrades")
        _LOGGER.warning(
            "%s rejected json_schema structured output (%s); using json_object mode "
            "for the rest of the run.",
            self._model_name,
            exc,
        )


def _choice_prompt(prompt: str, responses: Sequence[str]) -> str:
    return (
        prompt
        + "\nRespond EXACTLY with one of the following strings:\n"
        + "\n".join(responses)
        + "."
    )


def _parse_tool_call(tool_call: Any) -> ToolCall:
    """One typed tool call from the provider's; a malformed one raises so it is re-asked."""
    tool_name = str(tool_call.function.name or "").strip()
    if not tool_name:
        raise ValueError("Model returned a tool call without a name.")
    raw = tool_call.function.arguments
    try:
        arguments: Any = json.loads(raw) if raw else {}
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Tool call {tool_name} carried malformed JSON arguments: {raw!r}"
        ) from exc
    if not isinstance(arguments, dict):
        raise ValueError(f"Tool call {tool_name} arguments must be a JSON object, got {raw!r}.")
    return ToolCall(tool_name, arguments)


def _parse_json_content(content: str | None) -> dict[str, Any]:
    raw = str(content or "").strip()
    if raw.startswith("```"):
        raw = raw.removeprefix("```json").removeprefix("```").strip()
        raw = raw.removesuffix("```").strip()
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("Structured response was not a JSON object.")
    return parsed


def _safe_schema_name(schema_name: str) -> str:
    return (
        "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in schema_name)[:64]
        or "structured_response"
    )


def _coerce_int(value: Any, default: int = -1) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
