"""``HarnessAgent`` — a silisocs ``Agent`` backed by a real agent harness.

A harness agent runs its *own* agentic loop inside one :meth:`act` call: the harness
picks a tool, the Tool Bridge executes it against the backend and returns the real
result, the harness continues, and eventually finishes — many model/tool calls, one
``ActionOutput``. That inverts where the loop lives (the harness owns it, not our turn
policy), so for a harness class the effective turn policy is ``single_action`` around
one complete harness run.

This class is backend/GM/engine-agnostic. A spec carrying the per-turn
:class:`ToolSurface` (bound by the default action-prompt component) is a turn; any other
spec (a probe, seed-post request, routing choice) is a one-shot question answered on the
probe path, so it never drains the buffered observations or enters the harness's own
memory. It also snapshots adapter state for checkpoints and packages the turn into an
``ActionOutput`` whose ``structured['harness_turn']`` payload the shared resolve base
records. Everything harness-specific lives behind the :class:`HarnessAdapter`.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from silisocs.agents.base_agent import Agent
from silisocs.agents.harness.adapter import (
    HarnessProbeRequest,
    HarnessProcessBinding,
    HarnessTurnRequest,
)
from silisocs.agents.harness.bridge import ToolSurface
from silisocs.agents.harness.proxy import HarnessModelProxy, Upstream
from silisocs.agents.harness.types import ExecutedToolCall, HarnessTurnResult
from silisocs.agents.history import ObservationWindow, history_size
from silisocs.runtime.language_models import LanguageModel
from silisocs.runtime.text import typed_output_from_text
from silisocs.runtime.types import (
    HARNESS_TURN_KEY,
    TOOL_SURFACE_KEY,
    ActionOutput,
    ActionSpec,
    OutputType,
)


def summarize_executed(executed: tuple[ExecutedToolCall, ...]) -> str:
    """A short human-readable summary of a turn's tool calls (fallback action text)."""
    if not executed:
        return "Harness turn produced no actions."
    parts = [call.name + ("" if call.ok else " (failed)") for call in executed]
    return "Executed: " + ", ".join(parts)


# Persona-pipeline fields HarnessAgent folds into its persona/SOUL text, in render order,
# so a harness's identity is seeded from the same declarative persona data native agents
# use. Every one is a HarnessAgent constructor param that subclasses inherit.
_PERSONA_FIELDS = (
    "context",
    "persona_context",
    "world_context",
    "bio",
    "goal",
    "style",
    "instructions",
)


def compose_persona(explicit: str = "", **persona_fields: Any) -> str:
    """Build a persona/SOUL string from declarative persona-pipeline fields."""
    parts: list[str] = []
    if str(explicit or "").strip():
        parts.append(str(explicit).strip())
    for key in _PERSONA_FIELDS:
        value = str(persona_fields.get(key) or "").strip()
        if value:
            parts.append(value)
    memories = persona_fields.get("shared_memories") or []
    specific = persona_fields.get("specific_memories") or []
    for line in list(memories) + list(specific):
        text = str(line or "").strip()
        if text:
            parts.append(text)
    # Deduplicate while preserving order (personas often repeat world context).
    return "\n\n".join(dict.fromkeys(parts))


class HarnessAgent(Agent):
    """An ``Agent`` whose turns are run by an embedded/out-of-process harness."""

    # Duck-typed marker read by the default action-prompt component: agents that want a
    # per-turn Tool Bridge get one bound into ``ActionSpec.extra_args[TOOL_SURFACE_KEY]``.
    # Native agents lack this attribute, so nothing changes for non-harness runs.
    wants_tool_surface: bool = True

    def __init__(
        self,
        model: LanguageModel,
        *,
        name: str,
        adapter: Any,
        persona: str = "",
        probe_mode: str = "model",
        observation_history: int | None = 100,
        context: str = "",
        persona_context: str = "",
        world_context: str = "",
        bio: str = "",
        goal: str = "",
        style: str = "",
        instructions: str = "",
        shared_memories: Sequence[str] = (),
        specific_memories: Sequence[str] = (),
    ) -> None:
        super().__init__(model)
        self._name = str(name)
        self._adapter = adapter
        self._probe_mode = str(probe_mode or "model").strip().lower()
        if self._probe_mode not in {"model", "harness"}:
            raise ValueError("probe_mode must be 'model' or 'harness'.")
        if self._probe_mode == "harness" and not callable(getattr(adapter, "run_probe", None)):
            raise ValueError(
                f"probe_mode: harness needs an adapter with run_probe(); "
                f"{type(adapter).__name__} has none. Use probe_mode: model."
            )
        # The persona-pipeline fields fold into one persona, handed to the adapter
        # (e.g. Hermes' system prompt) and used as the model-mode probe context.
        self._persona = compose_persona(
            persona,
            context=context,
            persona_context=persona_context,
            world_context=world_context,
            bio=bio,
            goal=goal,
            style=style,
            instructions=instructions,
            shared_memories=shared_memories,
            specific_memories=specific_memories,
        )
        binder = getattr(adapter, "bind_persona", None)
        if callable(binder):
            binder(self._persona)
        # Observations buffer between turns; an agent that rarely acts keeps only the
        # most recent ones (same knob and default as NativeAgent).
        self._observations = ObservationWindow(history_size(observation_history, 100))
        self._last_turn_summary: str = ""
        self._proxy_route: Upstream | None = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Let a subclass inherit these constructor params through ``**kwargs``.

        A concrete harness agent declares only its own params and forwards the rest
        (``def __init__(self, model, *, name, knob=1, **harness: Any)``). The strict
        ``class_path`` builder reads constructor signatures, so the subclass's
        ``**harness`` is published as the parent's defaulted keyword-only params (the
        persona fields, ``probe_mode``, ...) it does not declare itself: configs are
        validated as strictly as if the subclass had spelled them out.
        """
        super().__init_subclass__(**kwargs)
        init = cls.__dict__.get("__init__")
        if init is None:
            return
        signature = inspect.signature(init)
        params = list(signature.parameters.values())
        if not params or params[-1].kind is not inspect.Parameter.VAR_KEYWORD:
            return
        declared = {param.name for param in params}
        inherited = [
            param
            for param in inspect.signature(super(cls, cls).__init__).parameters.values()
            if param.kind is inspect.Parameter.KEYWORD_ONLY
            and param.default is not inspect.Parameter.empty
            and param.name not in declared
        ]
        init.__signature__ = signature.replace(parameters=[*params[:-1], *inherited])

    @property
    def persona(self) -> str:
        """The composed persona text (explicit ``persona`` plus the pipeline fields)."""
        return self._persona

    @property
    def name(self) -> str:
        return self._name

    @property
    def adapter(self) -> Any:
        return self._adapter

    def bind_model_proxy(self, proxy: HarnessModelProxy, token: str) -> None:
        """Point this agent's harness at the run's Model Proxy under its routing token.

        Called once at runtime assembly after the proxy is up (the port is allocated
        then). Forwarded to the adapter as ``bind_model_proxy(base_url, token)`` when it
        exposes one — real adapters (Hermes/OpenClaw) build their model client against
        the proxy so all harness model calls flow through the unified telemetry plane;
        the fake adapter makes no model calls and has none.
        """
        self._proxy_route = proxy.upstream_for_token(token)
        binder = getattr(self._adapter, "bind_model_proxy", None)
        if callable(binder):
            binder(proxy.base_url, token)

    def bind_process(self, binding: HarnessProcessBinding) -> None:
        """Hand an out-of-process adapter the run's MCP tool server and its workspace.

        Called once at runtime assembly for an adapter that exposes ``bind_process``.
        """
        self._adapter.bind_process(binding)

    # ------------------------------------------------------------------ #
    # Observation buffering
    # ------------------------------------------------------------------ #

    def observe(self, observation: str) -> None:
        self._observations.add(observation)

    # ------------------------------------------------------------------ #
    # Acting
    # ------------------------------------------------------------------ #

    def act(self, action_spec: ActionSpec) -> ActionOutput:
        surface = action_spec.extra_args.get(TOOL_SURFACE_KEY)
        if not isinstance(surface, ToolSurface):
            return self._act_probe(action_spec)
        with self._observations_kept_on_failure():
            request = self._build_turn_request(action_spec, surface)
            result = self._coerce_turn_result(self._adapter.run_turn(request))
        return self._turn_to_output(result, surface)

    async def act_async(self, action_spec: ActionSpec) -> ActionOutput:
        surface = action_spec.extra_args.get(TOOL_SURFACE_KEY)
        if not isinstance(surface, ToolSurface):
            return await asyncio.to_thread(self._act_probe, action_spec)
        with self._observations_kept_on_failure():
            request = self._build_turn_request(action_spec, surface)
            run_turn_async = getattr(self._adapter, "run_turn_async", None)
            if callable(run_turn_async):
                result = self._coerce_turn_result(await run_turn_async(request))
            else:
                result = self._coerce_turn_result(
                    await asyncio.to_thread(self._adapter.run_turn, request)
                )
        return self._turn_to_output(result, surface)

    @contextmanager
    def _observations_kept_on_failure(self) -> Iterator[None]:
        """A turn that raises consumed nothing: its observations wait for the next one."""
        pending = self._observations.items
        try:
            yield
        except Exception:
            self._observations.restore([*pending, *self._observations.items])
            raise

    def _build_turn_request(
        self, action_spec: ActionSpec, surface: ToolSurface
    ) -> HarnessTurnRequest:
        return HarnessTurnRequest(
            agent_name=self._name,
            prompt=action_spec.prompt,
            observations=self._observations.drain(),
            surface=surface,
        )

    @staticmethod
    def _coerce_turn_result(result: Any) -> HarnessTurnResult:
        if isinstance(result, HarnessTurnResult):
            return result
        # An adapter that returns a bare string is treated as a closing text message.
        return HarnessTurnResult(final_text=str(result or ""))

    def _turn_to_output(self, result: HarnessTurnResult, surface: ToolSurface) -> ActionOutput:
        # The Tool Bridge is the authoritative record of what executed.
        executed = surface.executed
        text = result.final_text.strip() or summarize_executed(executed)
        self._last_turn_summary = text
        payload = {
            HARNESS_TURN_KEY: {
                "final_text": result.final_text,
                "executed": [call.to_dict() for call in executed],
                "usage": dict(result.usage),
                "finished": bool(result.finished),
                "tool_calls": len(executed),
                "failures": sum(1 for call in executed if not call.ok),
            }
        }
        if result.transcript:
            payload[HARNESS_TURN_KEY]["transcript"] = [dict(step) for step in result.transcript]
        return ActionOutput(output_type=OutputType.TEXT, text=text, structured=payload)

    # ------------------------------------------------------------------ #
    # Probes and other one-shot questions
    # ------------------------------------------------------------------ #

    def _act_probe(self, action_spec: ActionSpec) -> ActionOutput:
        if self._probe_mode == "harness":
            request = HarnessProbeRequest(
                agent_name=self._name,
                prompt=action_spec.prompt,
                options=tuple(action_spec.options),
            )
            # One-shot answers are evaluation-style spend, not simulation turns.
            with self._proxy_phase("probe"):
                answer = str(self._adapter.run_probe(request) or "")
            # An unparseable answer raises (the probe runner records a failed probe)
            # instead of being coerced to a default.
            return typed_output_from_text(action_spec, answer)
        # Default 'model' mode: answer through our own LanguageModel with a summary of
        # the agent's state as context, so probe usage is fully telemetered.
        return self._call_model(self._probe_context(), action_spec)

    @contextmanager
    def _proxy_phase(self, phase: str) -> Iterator[None]:
        """Book this agent's proxied model calls under ``phase`` for the block.

        Safe without a lock: one agent never runs a probe and a turn at once.
        """
        route = self._proxy_route
        if route is None:
            yield
            return
        previous, route.phase = route.phase, phase
        try:
            yield
        finally:
            route.phase = previous

    def _probe_context(self) -> str:
        parts: list[str] = []
        if self._persona:
            parts.append(self._persona)
        if self._last_turn_summary:
            parts.append(f"Your most recent activity: {self._last_turn_summary}")
        if len(self._observations):
            parts.append("Recent observations:\n" + self._observations.text(last=5))
        return "\n\n".join(parts)

    # ------------------------------------------------------------------ #
    # Checkpoint state (snapshot only — harnesses are never replay-restored)
    # ------------------------------------------------------------------ #

    def get_state(self) -> dict[str, Any]:
        snapshot = getattr(self._adapter, "snapshot", None)
        adapter_state = dict(snapshot()) if callable(snapshot) else {}
        return {
            "observations": self._observations.items,
            "last_turn_summary": self._last_turn_summary,
            "adapter": adapter_state,
        }

    def set_state(self, state: dict[str, Any]) -> None:
        if not state:
            return
        self._observations.restore(state.get("observations", ()))
        self._last_turn_summary = str(state.get("last_turn_summary", "") or "")
        restore = getattr(self._adapter, "restore", None)
        adapter_state = state.get("adapter")
        if callable(restore) and isinstance(adapter_state, dict):
            restore(adapter_state)
