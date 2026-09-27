"""Hermes Agent (Nous Research) as a silisocs harness.

Hermes is a pure-Python assistant harness embeddable via ``from run_agent import
AIAgent``; one ``run_conversation()`` call is one full agentic turn (its inner tool loop
runs to completion, bounded by ``max_iterations``). This adapter maps that onto the
:class:`HarnessAdapter` contract:

- **Tools**: Hermes' tool registry is process-global, so tool schemas can't vary per
  turn. We register one generic ``silisocs_action(action_name, arguments)`` tool whose
  handler dispatches to the :class:`ToolSurface` bound for the calling agent's Hermes
  ``session_id`` (a lock-protected :class:`SurfaceRegistry`: Hermes runs concurrent tool
  calls on its own worker threads, which a ContextVar would not reach). The per-turn
  message lists the backend actions the agent may call, so the model knows the
  vocabulary.
- **Model plane**: the ``AIAgent`` is built against the run's Model Proxy
  (``base_url`` + the agent's routing token as ``api_key``, chat-completions mode), so
  all Hermes model calls flow through the unified telemetry plane. Real provider keys
  never enter Hermes.
- **State**: ``snapshot``/``restore`` round-trip the serialized ``conversation_history``
  (Hermes is snapshot-restored, never replayed).

The live wiring to the ``run_agent`` module is isolated behind the injectable
``aiagent_factory`` seam (the default imports Hermes lazily; tests inject a fake), so
this module imports and is contract-tested without Hermes installed. There is no
silisocs extra for it: install the ``hermes-agent`` package yourself (it supplies the
``run_agent`` and ``tools`` modules imported below). The default factory's calls match
the hermes-agent 0.19 API (``registry.register(name, toolset, schema, handler)``,
handlers called as ``handler(args, **kwargs)``); no live Hermes test runs in CI.

Dependency note: ``hermes-agent`` pins ``openai==2.24.0`` which conflicts with the
silisocs ``openai<2.0.0`` pin; install it in an isolated environment (or after the
openai 2.x migration). See ``docs/harness_agents.md``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from silisocs.agents.harness.adapter import HarnessProbeRequest, HarnessTurnRequest
from silisocs.agents.harness.base import HarnessAgent, compose_persona
from silisocs.agents.harness.bridge import HARNESS_TOOL_FAILURES_COUNTER, SurfaceRegistry
from silisocs.agents.harness.types import HarnessTurnResult, extract_text, extract_usage
from silisocs.runtime.language_models import LanguageModel
from silisocs.runtime.telemetry.collector import SimMetricsCollector

# The ToolSurface bound for each Hermes session's in-flight turn, keyed by session_id.
_SURFACES = SurfaceRegistry()

AIAgentFactory = Callable[..., Any]

# Keys a Hermes ``run_conversation`` result may carry its closing message under.
_HERMES_TEXT_KEYS = ("final_response", "output", "final", "content", "response")

_SILISOCS_ACTION_SCHEMA = {
    "name": "silisocs_action",
    "description": (
        "Perform one action in the silisocs social environment. "
        "Pass the action name and its arguments."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action_name": {"type": "string", "description": "One of the listed actions."},
            "arguments": {"type": "object", "description": "The action's arguments."},
        },
        "required": ["action_name"],
    },
}


def _hermes_final_text(result: Any) -> str:
    """Hermes' closing turn text: a direct key, else the last assistant message.

    ``run_conversation`` returns ``{"final_response": ..., "messages": [...]}``; older
    variants carry only the conversation, whose trailing assistant message is the text.
    """
    if isinstance(result, dict):
        for key in _HERMES_TEXT_KEYS:
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value
        messages = result.get("messages")
        if isinstance(messages, list):
            for message in reversed(messages):
                if isinstance(message, dict) and str(message.get("role")) == "assistant":
                    content = message.get("content")
                    if isinstance(content, str) and content.strip():
                        return content
    return extract_text(result, _HERMES_TEXT_KEYS)


def _silisocs_action(args: Mapping[str, Any], **kwargs: Any) -> str:
    """Hermes handler for ``silisocs_action``: run it on the calling session's surface.

    Hermes calls ``handler(args, **kwargs)`` with the agent's ``session_id`` in kwargs,
    possibly from a tool worker thread. A call refused before reaching the surface is
    counted like any Tool Bridge refusal.
    """

    def refused(message: str) -> str:
        SimMetricsCollector.get().increment_counter(HARNESS_TOOL_FAILURES_COUNTER)
        return message

    surface = _SURFACES.get(str(kwargs.get("session_id") or ""))
    if surface is None:
        return refused("No active tool surface; the harness may only act during its turn.")
    action_name = str(args.get("action_name") or "")
    arguments = args.get("arguments") or {}
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError:
            return refused(f"Could not parse arguments for '{action_name}': expected JSON.")
    if not isinstance(arguments, dict):
        return refused(f"Arguments for '{action_name}' must be a JSON object.")
    return surface.execute(action_name, arguments).result


def _default_aiagent_factory(**kwargs: Any) -> Any:
    """Build a real Hermes ``AIAgent`` and register the silisocs tool (lazy import).

    This is the single live-integration seam. It imports ``run_agent`` only when a real
    Hermes agent is actually constructed, and registers the generic ``silisocs_action``
    tool with Hermes' process-global tool registry (re-registering from the same
    toolset just replaces the entry). Kept isolated so the rest of the adapter is
    testable without Hermes installed.
    """
    from run_agent import AIAgent  # type: ignore[import-not-found]
    from tools.registry import registry  # type: ignore[import-not-found]

    registry.register(
        name="silisocs_action",
        toolset="silisocs",
        schema=_SILISOCS_ACTION_SCHEMA,
        handler=_silisocs_action,
    )

    return AIAgent(
        model=kwargs["model_name"],
        base_url=kwargs["base_url"],
        api_key=kwargs["api_key"],
        api_mode=kwargs.get("api_mode", "chat_completions"),
        enabled_toolsets=["silisocs"],
        skip_memory=True,
        skip_context_files=True,
        quiet_mode=True,
        max_iterations=int(kwargs.get("max_iterations", 4)),
        session_id=kwargs.get("session_id", ""),
        ephemeral_system_prompt=kwargs.get("ephemeral_system_prompt", ""),
    )


class HermesAdapter:
    """Drive a Hermes ``AIAgent`` as a silisocs harness turn."""

    def __init__(
        self,
        *,
        name: str,
        persona: str = "",
        model_name: str = "gpt-4o-mini",
        max_iterations: int = 4,
        api_mode: str = "chat_completions",
        aiagent_factory: AIAgentFactory | None = None,
    ) -> None:
        self._name = str(name)
        self._persona = str(persona or "")
        self._model_name = str(model_name)
        self._max_iterations = int(max_iterations)
        self._api_mode = str(api_mode)
        self._factory = aiagent_factory or _default_aiagent_factory
        self._base_url = ""
        self._api_key = ""
        self._agent: Any = None
        self._history: list[Any] = []

    def bind_model_proxy(self, base_url: str, api_key: str) -> None:
        self._base_url = str(base_url)
        self._api_key = str(api_key)
        self._agent = None  # rebuild against the proxy on next turn

    @property
    def session_id(self) -> str:
        return f"silisocs-{self._name}"

    def _ensure_agent(self) -> Any:
        if self._agent is None:
            self._agent = self._factory(
                model_name=self._model_name,
                base_url=self._base_url,
                api_key=self._api_key,
                api_mode=self._api_mode,
                ephemeral_system_prompt=self._persona,
                max_iterations=self._max_iterations,
                session_id=self.session_id,
            )
        return self._agent

    @staticmethod
    def _compose_message(request: HarnessTurnRequest) -> str:
        parts: list[str] = []
        if request.observations.strip():
            parts.append(request.observations.strip())
        if request.prompt.strip():
            parts.append(request.prompt.strip())
        names = [n for n in request.surface.tool_names() if n]
        if names:
            parts.append(
                "Available actions (call the silisocs_action tool with one of these "
                "names and its arguments): " + ", ".join(names)
            )
        return "\n\n".join(parts)

    def run_turn(self, request: HarnessTurnRequest) -> HarnessTurnResult:
        agent = self._ensure_agent()
        message = self._compose_message(request)
        _SURFACES.bind(self.session_id, request.surface)
        try:
            result = agent.run_conversation(message, conversation_history=self._history)
        finally:
            _SURFACES.clear(self.session_id)
        if isinstance(result, dict) and isinstance(result.get("messages"), list):
            self._history = list(result["messages"])
        return HarnessTurnResult(
            final_text=_hermes_final_text(result),
            usage=extract_usage(result),
            finished=True,
            raw=result,
        )

    def run_probe(self, request: HarnessProbeRequest) -> str:
        """Answer from the agent's own conversation so far (a copy: the probe exchange
        is never kept in its memory). No surface is bound, so tools are refused.
        """
        agent = self._ensure_agent()
        instruction = request.prompt
        if request.options:
            instruction += "\nAnswer with exactly one of: " + ", ".join(request.options)
        result = agent.run_conversation(instruction, conversation_history=list(self._history))
        return _hermes_final_text(result)

    def snapshot(self) -> dict[str, Any]:
        return {"history": list(self._history)}

    def restore(self, state: dict[str, Any]) -> None:
        self._history = list(state.get("history", []) or [])


class HermesAgent(HarnessAgent):
    """A silisocs agent backed by a Hermes ``AIAgent``.

    Referenceable via ``persona_pipeline.classes.<class>.class_path``:
    ``silisocs.agents.harness.hermes.HermesAgent``. The persona-pipeline fields seed the
    Hermes ``ephemeral_system_prompt``; the model name comes from the per-class model
    config (routed through the Model Proxy).
    """

    def __init__(
        self,
        model: LanguageModel,
        *,
        name: str,
        persona: str = "",
        probe_mode: str = "model",
        hermes_model: str | None = None,
        max_iterations: int = 4,
        api_mode: str = "chat_completions",
        aiagent_factory: AIAgentFactory | None = None,
        observation_history: int | None = 100,
        context: str = "",
        world_context: str = "",
        bio: str = "",
        goal: str = "",
        style: str = "",
        instructions: str = "",
        shared_memories: Sequence[str] = (),
        specific_memories: Sequence[str] = (),
    ) -> None:
        model_name = str(hermes_model or getattr(model, "_model_name", "") or "gpt-4o-mini")
        composed_persona = compose_persona(
            persona,
            context=context,
            world_context=world_context,
            bio=bio,
            goal=goal,
            style=style,
            instructions=instructions,
            shared_memories=shared_memories,
            specific_memories=specific_memories,
        )
        adapter = HermesAdapter(
            name=name,
            persona=composed_persona,
            model_name=model_name,
            max_iterations=max_iterations,
            api_mode=api_mode,
            aiagent_factory=aiagent_factory,
        )
        super().__init__(
            model,
            name=name,
            adapter=adapter,
            persona=composed_persona,
            probe_mode=probe_mode,
            observation_history=observation_history,
        )
