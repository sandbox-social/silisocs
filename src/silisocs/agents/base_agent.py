"""Agent base classes and the primitives every agent runtime shares.

This module declares the abstract :class:`silisocs.agents.base_agent.Agent` interface
used by the simulation runtime, the model-call planner behind ``Agent._call_model``
(:func:`plan_model_call` / :class:`ModelCallPlan`, public so compatibility layers can
execute the same plan), and the small history primitives native and harness agents
both keep (:func:`history_size`, :func:`text_items`, :class:`ObservationWindow`).
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple

from silisocs.runtime.types import (
    CHOICE_ACTION_TYPES,
    FREE_ACTION_TYPES,
    MODEL_KWARGS_KEY,
    SCHEMA_KEY,
    TOOL_MODE_KEY,
    TOOLS_KEY,
    ActionOutput,
    ActionSpec,
    OutputType,
)

if TYPE_CHECKING:
    from silisocs.runtime.language_models import LanguageModel


class ModelCallPlan(NamedTuple):
    """One planned model call: a sampling method, its arguments, and a result wrapper.

    ``finish`` turns the method's raw result into an :class:`ActionOutput`. Built by
    :func:`plan_model_call` and executed by :meth:`run` / :meth:`run_async`, so the
    output-type dispatch exists exactly once for every caller (``Agent._call_model``,
    its async twin, and the Concordia act component).
    """

    method: str
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    finish: Callable[[Any], ActionOutput]

    def _sync_method(self, model: Any) -> Callable[..., Any]:
        method = getattr(model, self.method, None)
        if not callable(method):
            raise NotImplementedError(f"Language model does not support {self.method}().")
        return method

    def run(self, model: Any) -> ActionOutput:
        """Call the planned sampling method on ``model`` and wrap its result."""
        return self.finish(self._sync_method(model)(*self.args, **self.kwargs))

    async def run_async(self, model: Any) -> ActionOutput:
        """Await the method's ``<method>_async`` twin when ``model`` has one.

        A duck-typed model without async twins falls back to its sync method on a
        helper thread, so any model works here without stalling the event loop.
        """
        async_fn = getattr(model, f"{self.method}_async", None)
        if callable(async_fn):
            return self.finish(await async_fn(*self.args, **self.kwargs))
        method = self._sync_method(model)
        return self.finish(await asyncio.to_thread(method, *self.args, **self.kwargs))


def plan_model_call(context: str, action_spec: ActionSpec) -> ActionOutput | ModelCallPlan:
    """Map one curated context + action spec to the model call it requires.

    Returns either a finished :class:`ActionOutput` (``SKIP`` needs no model call) or a
    :class:`ModelCallPlan` naming the sampling method, its arguments (including the
    spec's ``extra_args['model_kwargs']``), and the result-to-ActionOutput wrapper.
    """
    output_type = action_spec.output_type
    if output_type == OutputType.SKIP:
        return ActionOutput.skip()
    planner = _MODEL_CALL_PLANNERS.get(output_type)
    if planner is None:
        raise NotImplementedError(f"Unsupported output type: {output_type}")
    prompt = _join_context_and_prompt(context, action_spec.prompt)
    model_kwargs = dict(action_spec.extra_args.get(MODEL_KWARGS_KEY) or {})
    return planner(prompt, action_spec, model_kwargs)


class Agent(ABC):
    """Abstract base class for social-media simulation agents.

    All agents, whether component-based or custom implementations, must
    implement these core methods.
    """

    # Declared capability: this agent consumes the bare ``EPISODE: <n>`` observation
    # (it follows a pre-scripted, episode-keyed plan) instead of the backend's
    # observation. Every game master serves that observation to an acting agent
    # declaring it, whatever observe component is configured for its flow.
    wants_episode_observation: ClassVar[bool] = False

    def __init__(self, model: LanguageModel) -> None:
        """Store the language model used by this agent."""
        self._model = model

    @property
    def model(self) -> LanguageModel:
        """Return the language model bound to this agent."""
        return self._model

    @property
    @abstractmethod
    def name(self) -> str:
        """Return the agent's display name.

        Returns
        -------
        str
            The agent's name used in logs and output.
        """

    @abstractmethod
    def observe(self, observation: str) -> None:
        """Process an observation from the environment.

        Called at the start of each action cycle to inform the agent about the
        current state of the social-media timeline or environment.

        Parameters
        ----------
        observation : str
            A text observation (timeline, episode number, etc.)
        """

    def initialize(self, context: Any | None = None) -> None:
        """Initialize the agent before the simulation loop starts.

        Runtime initializers may pass shared memories, specific memories, or
        other setup context here. Simple custom agents can ignore it.
        """
        del context

    def get_state(self) -> dict[str, Any]:
        """Return serializable agent state for checkpoints."""
        return {}

    def set_state(self, state: dict[str, Any]) -> None:
        """Restore agent state from a checkpoint payload."""
        del state

    @abstractmethod
    def act(self, action_spec: Any) -> ActionOutput:
        """Generate the next action based on the current action specification.

        Called to request an action from the agent. The action_spec encodes the
        current context and desired behavior for this action cycle.

        Parameters
        ----------
        action_spec : Any
            ActionSpec object providing context, prompts, and constraints.

        Returns
        -------
        ActionOutput
            A typed action response for the engine and game master to resolve.
        """

    async def act_async(self, action_spec: Any) -> ActionOutput:
        """Async twin of :meth:`act`, used by the asyncio turn executor.

        The default runs the sync ``act`` on a helper thread, so an agent that
        only implements ``act`` is blocking-safe under the asyncio executor and
        mixes freely with async-native agents in the same step. Override this
        (typically routing through :meth:`_call_model_async`) to act on the
        event loop itself, where thousands of turns can be in flight at once.
        Sync ``act`` remains the required contract; this override is optional.
        """
        return await asyncio.to_thread(self.act, action_spec)

    def _call_model(self, context: str, action_spec: ActionSpec) -> ActionOutput:
        """Route one curated agent context and action spec to the bound model.

        Agent subclasses should build their local context inside ``act()`` and
        then call this helper to sample the correct model method for the
        requested output type.
        """
        plan = plan_model_call(context, action_spec)
        return plan if isinstance(plan, ActionOutput) else plan.run(self.model)

    async def _call_model_async(self, context: str, action_spec: ActionSpec) -> ActionOutput:
        """Async twin of :meth:`_call_model` for ``act_async`` implementations.

        Awaits the model's ``<method>_async`` twin when it provides one (native
        or the thread-wrapping default on :class:`LanguageModel`); a duck-typed
        model without async twins falls back to its sync method on a helper
        thread, so any model works here.
        """
        plan = plan_model_call(context, action_spec)
        return plan if isinstance(plan, ActionOutput) else await plan.run_async(self.model)


def _join_context_and_prompt(context: str, prompt: str) -> str:
    """Join curated context and action prompt with stable spacing."""
    context_text = str(context or "").strip()
    prompt_text = str(prompt or "").strip()
    if context_text and prompt_text:
        return f"{context_text}\n\n{prompt_text}"
    return context_text or prompt_text


# --- Output-type planners -------------------------------------------------
# One small function per sampled ``OutputType``: each validates what it needs
# from the action spec and names the sampling method plus the wrapper that turns
# its raw result into an ``ActionOutput``. :func:`plan_model_call` selects one
# through ``_MODEL_CALL_PLANNERS`` (``SKIP`` needs no model call).

_Planner = Callable[[str, ActionSpec, dict[str, Any]], ModelCallPlan]


def _plan_text(prompt: str, action_spec: ActionSpec, model_kwargs: dict[str, Any]) -> ModelCallPlan:
    """Plan free text: ``sample_text(prompt)``."""
    return ModelCallPlan("sample_text", (prompt,), model_kwargs, ActionOutput.from_text)


def _finish_choice(result: Any) -> ActionOutput:
    _idx, choice, raw = result
    return ActionOutput.choice_response(choice, raw=raw)


def _plan_choice(
    prompt: str, action_spec: ActionSpec, model_kwargs: dict[str, Any]
) -> ModelCallPlan:
    """Plan a multiple choice: ``sample_choice(prompt, options)``."""
    return ModelCallPlan(
        "sample_choice", (prompt, action_spec.options), model_kwargs, _finish_choice
    )


def _finish_float(value: Any) -> ActionOutput:
    try:
        normalized = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Model did not return a valid float: {value!r}") from exc
    return ActionOutput.float_response(normalized, raw=value)


def _plan_float(
    prompt: str, action_spec: ActionSpec, model_kwargs: dict[str, Any]
) -> ModelCallPlan:
    """Plan a number: ``sample_float(prompt)``."""
    return ModelCallPlan("sample_float", (prompt,), model_kwargs, _finish_float)


def _finish_tool_calls(calls: Any) -> ActionOutput:
    if not calls:
        raise ValueError("Model returned no tool calls for TOOL_CALLS action spec.")
    return ActionOutput.from_tool_calls(calls, raw=calls)


def _plan_tool_calls(
    prompt: str, action_spec: ActionSpec, model_kwargs: dict[str, Any]
) -> ModelCallPlan:
    """Plan tool calls: ``sample_tool_calls(prompt, tools, mode=...)``."""
    tools = action_spec.extra_args.get(TOOLS_KEY)
    if not isinstance(tools, list) or not tools:
        raise ValueError("TOOL_CALLS action spec requires extra_args['tools'].")
    return ModelCallPlan(
        "sample_tool_calls",
        (prompt, tools),
        {"mode": str(action_spec.extra_args.get(TOOL_MODE_KEY) or "single"), **model_kwargs},
        _finish_tool_calls,
    )


def _finish_structured(payload: Any) -> ActionOutput:
    if not isinstance(payload, dict):
        raise TypeError("sample_structured must return a dict.")
    return ActionOutput.structured_response(payload, raw=payload)


def _plan_structured(
    prompt: str, action_spec: ActionSpec, model_kwargs: dict[str, Any]
) -> ModelCallPlan:
    """Plan a JSON object: ``sample_structured(prompt, schema)``."""
    schema = action_spec.extra_args.get(SCHEMA_KEY)
    if not isinstance(schema, dict) or not schema:
        raise ValueError("STRUCTURED action spec requires extra_args['schema'].")
    return ModelCallPlan("sample_structured", (prompt, schema), model_kwargs, _finish_structured)


_MODEL_CALL_PLANNERS: dict[OutputType, _Planner] = {
    **dict.fromkeys(FREE_ACTION_TYPES, _plan_text),
    **dict.fromkeys(CHOICE_ACTION_TYPES, _plan_choice),
    OutputType.FLOAT: _plan_float,
    OutputType.TOOL_CALLS: _plan_tool_calls,
    OutputType.STRUCTURED: _plan_structured,
}


# --- History primitives ---------------------------------------------------
# Shared by every agent that keeps a rolling observation window (NativeAgent,
# HarnessAgent, the Concordia prefab), so a history knob means the same thing on
# each of them.


def history_size(value: Any, default: int) -> int:
    """Resolve a configured history length to a usable window size.

    An omitted key or an explicit YAML ``null`` means "unset" and takes
    ``default`` — ``int(None)`` would otherwise raise during construction. An
    explicit number is honoured and clamped to at least 1, so a configured ``0``
    never silently reverts to the default (what an ``or default`` fallback did).
    """
    if value is None:
        return default
    return max(1, int(value))


def text_items(value: Any) -> list[str]:
    """Normalize a memory/observation payload to a list of non-empty stripped strings.

    ``None`` is empty, a string is one item, a sequence is one item per non-blank
    element, and any other scalar is its ``str``.
    """
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, Sequence):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


class ObservationWindow:
    """The most recent ``size`` observations, oldest first.

    ``add`` ignores blank text; an observation pushed out of the window is handed to
    ``on_evict`` (NativeAgent records it to memory; harness agents simply drop it).
    Restoring (:meth:`restore`) trims to the window without evicting.
    """

    def __init__(self, size: int, *, on_evict: Callable[[str], None] | None = None) -> None:
        self.size = size
        self._items: list[str] = []
        self._on_evict = on_evict

    def add(self, observation: Any) -> None:
        text = str(observation or "").strip()
        if not text:
            return
        self._items.append(text)
        while len(self._items) > self.size:
            evicted = self._items.pop(0)
            if self._on_evict is not None:
                self._on_evict(evicted)

    @property
    def items(self) -> list[str]:
        """A copy of the buffered observations, oldest first."""
        return list(self._items)

    @property
    def latest(self) -> str | None:
        return self._items[-1] if self._items else None

    def text(self, last: int | None = None) -> str:
        """The buffered observations (optionally only the ``last`` few), one per line."""
        items = self._items if last is None else self._items[-last:]
        return "\n".join(items)

    def drain(self) -> str:
        """Return :meth:`text` and empty the window (without evicting)."""
        text = self.text()
        self._items = []
        return text

    def restore(self, items: Any) -> None:
        self._items = text_items(items)[-self.size :]

    def __len__(self) -> int:
        return len(self._items)
