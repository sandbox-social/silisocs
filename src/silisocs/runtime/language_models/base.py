"""Language-model contracts used by agents and runtime components."""

import asyncio
import contextlib
import contextvars
import logging
import os
import random
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar, TypeVar

from silisocs.runtime.language_models.telemetry import ModelTelemetry
from silisocs.runtime.types import ToolCall

DEFAULT_MAX_TOKENS = 1200
DEFAULT_TERMINATORS: Collection[str] | None = ()
DEFAULT_TIMEOUT_SECONDS = 60.0
_TURN_FIELDS = ("agent_name", "episode_idx", "phase", "tag")
# Retry-loop defaults, each overridable per run by its environment variable.
_RETRY_SETTINGS: dict[str, tuple[str, float, type]] = {
    "_max_retries": ("SIM_LLM_MAX_RETRIES", 50, int),
    "_backoff_base_seconds": ("SIM_LLM_BACKOFF_BASE_SECONDS", 5, float),
    "_backoff_max_seconds": ("SIM_LLM_BACKOFF_MAX_SECONDS", 30.0, float),
}
# Backoff jitter draws from its own generator: the seeded global ``random`` is
# simulation state (checkpointed and restored), and network flakiness must not move it.
_JITTER = random.Random()
_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")


@dataclass(frozen=True)
class ChatEndpoint:
    """An OpenAI-compatible chat-completions endpoint a model can be reached at.

    ``base_url`` is the API root (``.../v1``). The key is kept out of ``repr`` so an
    endpoint can never leak it through a log line or an error message.
    """

    base_url: str
    api_key: str = field(default="", repr=False)
    model: str = ""


class InvalidResponseError(RuntimeError):
    """Raised when a model cannot produce a valid constrained response."""


class LanguageModel(ABC):
    """Abstract base for language models used by Silisocs agents and components.

    Subclasses must implement :meth:`sample_text`. All other sampling methods
    have default implementations that delegate to ``sample_text`` or raise
    ``NotImplementedError`` for capabilities the provider may not support.

    The base also owns what every provider shares, so a custom provider inherits it
    without calling ``super().__init__``: per-turn runtime context, the telemetry
    buckets the run summary reads (:meth:`get_usage_counters`,
    :meth:`get_retry_counters`; record into them with :meth:`_record_token_usage`
    / :meth:`_record_missing_usage`), and the bounded retry loop
    (:meth:`_retry_request`, with :meth:`_is_retryable` / :meth:`_retry_delay` as
    hooks). Override :attr:`model_name`, :meth:`chat_endpoint` (harness-agent
    support) and :meth:`set_agent_roster` when they apply.
    """

    #: A model that never leaves the process (scripted/disabled dry runs). Harness
    #: agents on an offline model get a deterministic scripted proxy upstream.
    offline: ClassVar[bool] = False
    # Model-wide telemetry phase the engine brackets around a probe/action sweep.
    _retry_phase: str = "other"
    # Retry settings; ``None`` resolves from the environment on first use.
    _max_retries: int | None = None
    _backoff_base_seconds: float | None = None
    _backoff_max_seconds: float | None = None

    # --- Identity and capabilities --------------------------------------------

    @property
    def model_name(self) -> str:
        """The label run summaries report this model under (default: the class name).

        Assignable, so a provider's ``self.model_name = model_name`` just works.
        """
        return str(self.__dict__.get("_model_name") or type(self).__name__)

    @model_name.setter
    def model_name(self, value: str) -> None:
        self._model_name = str(value)

    def chat_endpoint(self) -> "ChatEndpoint | None":
        """The OpenAI-compatible endpoint this model calls, or ``None`` if it has none.

        Harness agents route their own model traffic through the Model Proxy, which
        forwards to this endpoint; a provider that speaks OpenAI-compatible HTTP
        without subclassing ``OpenAILanguageModel`` returns its endpoint here.
        """
        return None

    def set_agent_roster(self, names: Sequence[str]) -> None:
        """Receive the run's full agent roster once agents are built.

        The default keeps it on ``agent_names`` (what custom providers read); a
        subclass that indexes the roster extends this with ``super()``.
        """
        self.agent_names = list(names)

    @abstractmethod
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
        """Generate a text completion for the given prompt."""

    def sample_choice(
        self,
        prompt: str,
        responses: Sequence[str],
        *,
        seed: int | None = None,
        **kwargs: Any,
    ) -> tuple[int, str, dict[str, float]]:
        del seed, kwargs
        if not responses:
            raise InvalidResponseError("No responses provided.")
        sample = self.sample_text(prompt)
        answer = extract_choice_response(sample)
        try:
            idx = list(responses).index(answer)
        except ValueError as exc:
            raise InvalidResponseError(
                f"Model response was not one of the allowed choices: {answer!r}"
            ) from exc
        return idx, responses[idx], {}

    def sample_float(self, prompt: str, **kwargs: Any) -> float:
        raw = self.sample_text(prompt, **kwargs)
        try:
            return float(str(raw).strip())
        except ValueError as exc:
            raise InvalidResponseError(f"Model response is not a float: {raw!r}") from exc

    def sample_tool_calls(
        self,
        prompt: str,
        tools: list[dict[str, Any]],
        *,
        mode: str = "single",
        **kwargs: Any,
    ) -> list[ToolCall]:
        del prompt, tools, mode, kwargs
        raise NotImplementedError("This language model does not support tool calls.")

    def sample_structured(
        self,
        prompt: str,
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        del prompt, schema, kwargs
        raise NotImplementedError("This language model does not support structured output.")

    # --- Async counterparts (additive) -------------------------------------
    # Every sampling method has an ``*_async`` twin whose default runs the sync
    # method on a helper thread, so every provider — including custom ones that
    # predate the async path — works under the asyncio turn executor unchanged.
    # Providers with a native async client override these to keep thousands of
    # requests in flight on the event loop (see OpenAILanguageModel).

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
        """Async twin of :meth:`sample_text`; default runs it on a helper thread.

        Mirrors :meth:`sample_text`'s explicit, ``**kwargs``-free contract (the
        other sampling methods carry ``**kwargs`` in the ABC and so do their
        twins). A custom model that widens ``sample_text`` with extra keyword
        arguments should override this twin (or ``act_async``) to forward them.
        """
        return await asyncio.to_thread(
            self.sample_text,
            prompt,
            max_tokens=max_tokens,
            terminators=terminators,
            temperature=temperature,
            timeout=timeout,
            media=media,
            seed=seed,
        )

    async def sample_choice_async(
        self,
        prompt: str,
        responses: Sequence[str],
        **kwargs: Any,
    ) -> tuple[int, str, dict[str, float]]:
        """Async twin of :meth:`sample_choice`; default runs it on a helper thread."""
        return await asyncio.to_thread(self.sample_choice, prompt, responses, **kwargs)

    async def sample_float_async(self, prompt: str, **kwargs: Any) -> float:
        """Async twin of :meth:`sample_float`; default runs it on a helper thread."""
        return await asyncio.to_thread(self.sample_float, prompt, **kwargs)

    async def sample_tool_calls_async(
        self,
        prompt: str,
        tools: list[dict[str, Any]],
        **kwargs: Any,
    ) -> list[ToolCall]:
        """Async twin of :meth:`sample_tool_calls`; default runs it on a helper thread."""
        return await asyncio.to_thread(self.sample_tool_calls, prompt, tools, **kwargs)

    async def sample_structured_async(
        self,
        prompt: str,
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Async twin of :meth:`sample_structured`; default runs it on a helper thread."""
        return await asyncio.to_thread(self.sample_structured, prompt, schema, **kwargs)

    # --- Telemetry ------------------------------------------------------------
    # One ModelTelemetry per model (created lazily). Calls book into the calling
    # turn's phase (the engine stamps it per turn), else the model-wide phase.

    @property
    def telemetry(self) -> ModelTelemetry:
        """The usage/retry buckets this model books into."""
        telemetry = self.__dict__.get("_telemetry")
        if telemetry is None:
            telemetry = self.__dict__.setdefault("_telemetry", ModelTelemetry())
        return telemetry

    def set_retry_phase(self, phase: str) -> None:
        """Set the model-wide phase (probe/action/other) calls outside a turn book into."""
        normalized = str(phase).strip().lower()
        self._retry_phase = normalized if normalized in {"probe", "action"} else "other"

    def _accounting_phase(self) -> str:
        """The phase this call books into: the turn's phase, else the model-wide one.

        An unbucketed phase such as ``routing`` counts as ``other``.
        """
        return self.runtime_context().get("phase") or self._retry_phase

    def _record_token_usage(
        self, prompt_tokens: int, completion_tokens: int, *, total_tokens: int | None = None
    ) -> None:
        """Book one call's provider-reported token usage."""
        self.telemetry.record_usage(
            prompt_tokens,
            completion_tokens,
            total_tokens=total_tokens,
            phase=self._accounting_phase(),
        )

    def _record_missing_usage(self) -> None:
        """Book one call whose provider reported no token usage."""
        self.telemetry.record_call_without_usage(phase=self._accounting_phase())

    def _record_retry_outcome(self, retries: int, success: bool) -> None:
        """Book one finished call (retries taken, success) — the retry loop does this."""
        self.telemetry.record_retry(retries, success=success, phase=self._accounting_phase())

    def get_usage_counters(self, phase: str = "all") -> dict[str, int]:
        """Token totals for a phase (probe/action/other) or the run total ('all')."""
        return self.telemetry.get_usage_counters(phase)

    def get_retry_counters(self, phase: str = "all") -> dict[str, int]:
        """``calls_total``/``failed_calls_total``/``retries_total`` for a phase or 'all'."""
        return self.telemetry.get_retry_counters(phase)

    def retry_history(self) -> list[int]:
        """Retries per call over the most recent calls (rolling window)."""
        return self.telemetry.retry_history()

    @property
    def max_retries(self) -> int | None:
        """The retry budget, or ``None`` for a model that never ran the retry loop."""
        return self._max_retries

    # --- Bounded retry loop ------------------------------------------------------
    # Transient failures back off exponentially (with jitter) and retry up to
    # ``SIM_LLM_MAX_RETRIES`` times; permanent ones raise at once. Every finished
    # call — success, permanent failure, exhaustion — is booked in the telemetry.

    def _configure_retries(self) -> None:
        """Resolve every unset retry setting from its environment variable now."""
        for attr, (env_var, default, kind) in _RETRY_SETTINGS.items():
            if getattr(self, attr, None) is None:
                setattr(self, attr, kind(os.getenv(env_var, default)))

    def _retry_setting(self, attr: str) -> Any:
        if getattr(self, attr, None) is None:
            self._configure_retries()
        return getattr(self, attr)

    def _is_retryable(self, exc: Exception, *, catch_all: bool) -> bool:
        """Whether a failed attempt is worth retrying (hook).

        Connection and timeout errors always are. ``catch_all`` marks calls whose
        reply is parsed (tool calls, structured output): an unparsable or invalid
        reply (``ValueError``, :class:`InvalidResponseError`) is worth re-asking. A
        programming or configuration error (``TypeError``, a bad argument) fails the
        same way on every attempt and raises at once. Providers extend this with
        their client's transient error types.
        """
        if isinstance(exc, (ConnectionError, TimeoutError)):
            return True
        return catch_all and isinstance(exc, (ValueError, InvalidResponseError))

    def _retry_delay(self, attempt: int) -> float:
        """Seconds to wait before retry ``attempt + 1`` (hook): capped exponential + jitter."""
        base = float(self._retry_setting("_backoff_base_seconds"))
        cap = float(self._retry_setting("_backoff_max_seconds"))
        return min(base * (2**attempt), cap) + _JITTER.uniform(0, base)

    def _backoff_or_fail(self, exc: Exception, attempt: int, label: str, catch_all: bool) -> float:
        """Return the delay before retrying ``exc``; raise it (or exhaustion) instead.

        A permanent failure re-raises at once; once retries are exhausted a
        ``RuntimeError`` chained to the last failure is raised. Both count as a failed
        call. Shared by the sync and async retry loops.
        """
        if not self._is_retryable(exc, catch_all=catch_all):
            self._record_retry_outcome(attempt, success=False)
            raise exc
        max_retries = int(self._retry_setting("_max_retries"))
        _LOGGER.warning(
            "%s error (attempt %d of %d, model=%s): %s",
            label,
            attempt + 1,
            max_retries + 1,
            self.model_name,
            exc,
        )
        if attempt >= max_retries:
            self._record_retry_outcome(attempt, success=False)
            raise RuntimeError(
                f"{label} failed after bounded retries. "
                f"max_retries={max_retries}, model={self.model_name}"
            ) from exc
        return self._retry_delay(attempt)

    def _retry_request(
        self, attempt_fn: Callable[[int], _T], *, label: str = "LLM call", catch_all: bool = False
    ) -> _T:
        """Run ``attempt_fn(attempt)`` under the bounded retry loop; book the outcome.

        ``attempt_fn`` performs one request attempt (``attempt`` is 0-based) and
        returns its result; raising retries or fails per :meth:`_is_retryable`. A
        success is booked with the retries it took.
        """
        for attempt in range(int(self._retry_setting("_max_retries")) + 1):
            try:
                result = attempt_fn(attempt)
            except Exception as exc:
                delay = self._backoff_or_fail(exc, attempt, label, catch_all)
            else:
                self._record_retry_outcome(attempt, success=True)
                return result
            time.sleep(delay)
        raise RuntimeError(f"{label} did not produce a response.")  # defensive backstop

    async def _retry_request_async(
        self,
        attempt_fn: Callable[[int], Awaitable[_T]],
        *,
        label: str = "LLM call",
        catch_all: bool = False,
    ) -> _T:
        """Async twin of :meth:`_retry_request`: sleeps suspend instead of blocking."""
        for attempt in range(int(self._retry_setting("_max_retries")) + 1):
            try:
                result = await attempt_fn(attempt)
            except Exception as exc:
                delay = self._backoff_or_fail(exc, attempt, label, catch_all)
            else:
                self._record_retry_outcome(attempt, success=True)
                return result
            await asyncio.sleep(delay)
        raise RuntimeError(f"{label} did not produce a response.")  # defensive backstop

    # --- Per-turn runtime context -------------------------------------------
    # The engine stamps each turn's identity (agent, episode, phase, tag) on the
    # model before the turn and clears it after. It lives per thread AND per
    # asyncio task (see ContextLocal), never on the shared model object, so
    # concurrent turns cannot read each other's. Providers read it with
    # ``runtime_context()``; nothing needs overriding.

    @property
    def _turn_context(self) -> "ContextLocal":
        local = self.__dict__.get("_turn_local")
        if local is None:  # created lazily: subclasses need not call super().__init__
            local = self.__dict__.setdefault("_turn_local", ContextLocal())
        return local

    def set_runtime_context(
        self,
        *,
        agent_name: str | None = None,
        episode_idx: int | None = None,
        phase: str | None = None,
        action_tag: str | None = None,
    ) -> None:
        """Stamp the current thread/task's turn context (``None`` leaves a field as is)."""
        turn = self._turn_context
        if agent_name is not None:
            turn.agent_name = str(agent_name)
        if episode_idx is not None:
            turn.episode_idx = int(episode_idx)
        if phase is not None:
            turn.phase = str(phase)
        if action_tag is not None:
            turn.tag = str(action_tag)

    def clear_runtime_context(self) -> None:
        """Clear only the current thread/task's turn context."""
        turn = self._turn_context
        for attr in _TURN_FIELDS:
            delattr(turn, attr)

    def runtime_context(self) -> dict[str, Any]:
        """The current thread/task's turn context: any of ``agent_name``,
        ``episode_idx``, ``phase``, ``tag`` that the engine set.
        """
        turn = self._turn_context
        return {attr: getattr(turn, attr) for attr in _TURN_FIELDS if hasattr(turn, attr)}


@contextlib.contextmanager
def model_turn_context(
    agent: Any,
    *,
    phase: str,
    episode_idx: int | None = None,
    action_tag: str | None = None,
) -> Iterator[None]:
    """Stamp ``agent``'s model with one call's telemetry context, then clear it.

    The one bracket around every framework-initiated model call (the engine's action
    turn, a router's routing ask), so usage and retry telemetry attribute the call to
    ``(agent, episode, phase, tag)``. A custom router or policy that calls
    ``agent.act(...)`` itself wraps the call the same way::

        with model_turn_context(agent, phase="routing", episode_idx=ctx.step):
            answer = agent.act(spec)

    Nested brackets restore the outer context on exit (a routing ask inside an
    action turn leaves the turn's attribution intact). Duck-typed: an agent without
    a ``model``, or a model without ``set_runtime_context``/``clear_runtime_context``,
    is a no-op.
    """
    model = getattr(agent, "model", None)
    set_ctx = getattr(model, "set_runtime_context", None)
    clear_ctx = getattr(model, "clear_runtime_context", None)
    read_ctx = getattr(model, "runtime_context", None)
    outer = dict(read_ctx()) if callable(read_ctx) else {}
    if callable(set_ctx):
        set_ctx(agent_name=agent.name, episode_idx=episode_idx, phase=phase, action_tag=action_tag)
    try:
        yield
    finally:
        if callable(clear_ctx):
            clear_ctx()
        if outer and callable(set_ctx):
            set_ctx(
                agent_name=outer.get("agent_name"),
                episode_idx=outer.get("episode_idx"),
                phase=outer.get("phase"),
                action_tag=outer.get("tag"),
            )


class NoLanguageModel(LanguageModel):
    """Deterministic no-op model for tests and dry runs."""

    offline: ClassVar[bool] = True

    def sample_text(self, prompt: str, **kwargs: Any) -> str:
        del prompt, kwargs
        return ""

    def sample_choice(
        self,
        prompt: str,
        responses: Sequence[str],
        *,
        seed: int | None = None,
        **kwargs: Any,
    ) -> tuple[int, str, dict[str, float]]:
        del prompt, seed, kwargs
        if not responses:
            raise InvalidResponseError("No responses provided.")
        return 0, responses[0], {}

    def sample_tool_calls(
        self,
        prompt: str,
        tools: list[dict[str, Any]],
        *,
        mode: str = "single",
        **kwargs: Any,
    ) -> list[ToolCall]:
        del prompt, tools, mode, kwargs
        return []

    def sample_structured(
        self,
        prompt: str,
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        del prompt, schema, kwargs
        return {}

    def sample_float(self, prompt: str, **kwargs: Any) -> float:
        del prompt, kwargs
        return 0.0


class ContextLocal:
    """``threading.local`` drop-in backed by a :class:`contextvars.ContextVar`.

    Providers stash per-call runtime context (agent name, episode, phase) on a
    "local" object so concurrent turns don't clobber each other. A plain
    ``threading.local`` isolates per OS thread, which breaks under the asyncio
    turn executor where many turns interleave on one loop thread. ContextVars
    isolate per thread AND per asyncio task (``to_thread`` propagates them into
    its worker), so the same attribute-style call sites work in both modes.
    """

    def __init__(self) -> None:
        object.__setattr__(self, "_var", contextvars.ContextVar[dict[str, Any]]("context_local"))

    def _mapping(self) -> dict[str, Any]:
        return self._var.get({})

    def __getattr__(self, name: str) -> Any:
        mapping = object.__getattribute__(self, "_var").get({})
        if name in mapping:
            return mapping[name]
        raise AttributeError(name)

    def __setattr__(self, name: str, value: Any) -> None:
        self._var.set({**self._mapping(), name: value})

    def __delattr__(self, name: str) -> None:
        mapping = dict(self._mapping())
        if name in mapping:
            del mapping[name]
            self._var.set(mapping)


def extract_choice_response(sample: str) -> str:
    """The first non-blank line of ``sample`` (``""`` for an empty reply)."""
    lines = str(sample or "").strip().splitlines()
    return lines[0].strip() if lines else ""
