"""Deterministic scripted model provider for tests and dry runs."""

import json
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

from silisocs.runtime.class_loading import instantiate_with_supported_kwargs, load_attr
from silisocs.runtime.io import write_jsonl_item
from silisocs.runtime.language_models.base import InvalidResponseError, LanguageModel
from silisocs.runtime.language_models.tool_schemas import (
    fill_required_args,
    required_parameters,
    tool_schema_name,
)
from silisocs.runtime.types import ToolCall

_DEFAULT_TEXT = "Scripted dry-run response."


class ScriptedLanguageModel(LanguageModel):
    """Deterministic public dry-run model with method-level default responses.

    Defaults are backend-neutral: ``sample_text`` answers ``text_response``; a
    tool-call spec is answered with ``tool_calls`` when configured, else with the
    FIRST offered tool whose required parameters are all strings, each filled with
    ``text_response``. A ``behavior_class_path`` object overrides any method it defines.
    """

    offline: ClassVar[bool] = True

    def __init__(
        self,
        *,
        text_response: str = _DEFAULT_TEXT,
        choice_response: str | None = None,
        float_response: float = 0.0,
        tool_calls: Sequence[Mapping[str, Any]] | None = None,
        structured_response: Mapping[str, Any] | None = None,
        behavior_class_path: str | None = None,
        behavior_params: Mapping[str, Any] | None = None,
        log_file: str | None = None,
        debug: bool | None = True,
    ) -> None:
        self.text_response = str(text_response or "")
        self.choice_response = choice_response
        self.float_response = float(float_response)
        self.default_tool_calls = [
            ToolCall(str(item["name"]), dict(item.get("arguments", {}) or {}))
            for item in tool_calls or ()
        ]
        self.structured_response = dict(structured_response or {"answer": self.text_response})
        self.behavior = _load_behavior(behavior_class_path, behavior_params or {})
        self._log_file = log_file
        self.debug = debug
        self.agent_names: list[str] = []

    @property
    def meta_data(self) -> dict[str, Any]:
        """The calling turn's context (agent, episode, phase, tag) for behaviours.

        Built from the per-thread/per-task runtime context, so concurrent turns each
        see their own agent — never a shared dict another turn just overwrote.
        """
        return {"episode_idx": -1, "agent_name": "scripted", "phase": "", "tag": ""} | (
            self.runtime_context()
        )

    def _log(self, prompt: str, output: str) -> None:
        if not self.debug or not self._log_file:
            return
        write_jsonl_item({"prompt": prompt, "output": output} | self.meta_data, self._log_file)

    def sample_text(self, prompt: str, **kwargs: Any) -> str:
        del kwargs
        scripted = self._behavior_call("sample_text", prompt)
        output = scripted if scripted is not None else self.text_response
        self._log(prompt, output)
        return str(output)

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
        response = str(self.choice_response if self.choice_response in responses else responses[0])
        idx = list(responses).index(response)
        self._log(prompt, response)
        return idx, response, {}

    def sample_float(self, prompt: str, **kwargs: Any) -> float:
        del kwargs
        self._log(prompt, str(self.float_response))
        return self.float_response

    def sample_tool_calls(
        self,
        prompt: str,
        tools: list[dict[str, Any]],
        *,
        mode: str = "single",
        **kwargs: Any,
    ) -> list[ToolCall]:
        del kwargs
        calls = self._behavior_call("sample_tool_calls", prompt, tools)
        if calls is None:
            calls = list(self.default_tool_calls) or self._first_offered_call(tools)
        calls = [
            call
            if isinstance(call, ToolCall)
            else ToolCall(str(call.get("name", "")), dict(call.get("arguments", {}) or {}))
            for call in calls
            if isinstance(call, (ToolCall, Mapping))
        ]
        if str(mode or "single").strip().lower() == "single":
            calls = calls[:1]
        self._log(prompt, "tool_calls:" + ", ".join(call.name for call in calls))
        return calls

    def sample_structured(
        self,
        prompt: str,
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        del kwargs
        value = self._behavior_call("sample_structured", prompt, schema)
        response = dict(value) if isinstance(value, Mapping) else dict(self.structured_response)
        self._log(prompt, json.dumps(response, ensure_ascii=True))
        return response

    def _first_offered_call(self, tools: Sequence[Mapping[str, Any]]) -> list[ToolCall]:
        """The first offered tool the scripted text completes (a plumbing check).

        Every required parameter must take free text (see ``fill_required_args``), so a
        tool needing an id or a target is skipped rather than called with an invented
        one; a tool that takes the text is preferred over one with no arguments. Which
        tool that is depends on the backend's catalog order, so configure
        ``tool_calls`` for a meaningful call.
        """
        text = self.text_response or _DEFAULT_TEXT
        complete = [
            (tool_schema_name(schema), args)
            for schema in tools
            if len(args := fill_required_args(schema, text=text))
            == len(required_parameters(schema))
        ]
        if complete:
            name, args = next((call for call in complete if call[1]), complete[0])
            return [ToolCall(name, args)]
        raise InvalidResponseError(
            "The scripted model cannot answer this tool-call spec: every offered tool needs "
            "an id, a target or a non-string argument. Configure `tool_calls` or a "
            "`behavior_class_path`."
        )

    def _behavior_call(self, method_name: str, *args: Any) -> Any:
        if self.behavior is None:
            return None
        method = getattr(self.behavior, method_name, None)
        if not callable(method):
            return None
        return method(*args, model=self)


def _load_behavior(class_path: str | None, params: Mapping[str, Any]) -> Any | None:
    path = str(class_path or "").strip()
    if not path:
        return None
    return instantiate_with_supported_kwargs(
        load_attr(path), dict(params or {}), config_path="sim.llm.extra_kwargs.behavior_params"
    )
