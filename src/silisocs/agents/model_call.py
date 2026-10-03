"""Planning one model call from an agent context and an action spec.

``Agent._call_model`` routes through :func:`plan_model_call`; it is public so a
compatibility layer can execute the same plan (sync or async).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, NamedTuple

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
