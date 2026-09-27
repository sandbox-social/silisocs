"""``HarnessAgent`` — a silisocs ``Agent`` backed by a real agent harness.

A harness agent runs its *own* agentic loop inside one :meth:`act` call: the harness
picks a tool, the Tool Bridge executes it against the backend and returns the real
result, the harness continues, and eventually finishes — many model/tool calls, one
``ActionOutput``. That inverts where the loop lives (the harness owns it, not our turn
policy), so for a harness class the effective turn policy is ``single_action`` around
one complete harness run.

This class is backend/GM/engine-agnostic: it reads the per-turn :class:`ToolSurface`
from the action spec (bound by the default action-prompt component), buffers
observations, answers one-shot questions (probes, seed posts, routing choices) without
running a turn, snapshots adapter state for checkpoints, and packages the turn into an
``ActionOutput`` whose ``structured['harness_turn']`` payload the shared resolve base
records. Everything harness-specific lives behind the :class:`HarnessAdapter`.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from silisocs.agents.base_agent import Agent
from silisocs.agents.harness.adapter import HarnessProbeRequest, HarnessTurnRequest
from silisocs.agents.harness.bridge import ToolSurface
from silisocs.agents.harness.proxy import HarnessModelProxy, Upstream
from silisocs.agents.harness.types import ExecutedToolCall, HarnessTurnResult
from silisocs.agents.native import history_size
from silisocs.runtime.language_models import LanguageModel
from silisocs.runtime.types import HARNESS_TURN_KEY, ActionOutput, ActionSpec, OutputType

# One-shot questions are answered on the probe path (``probe_mode``), never as a harness
# turn: a turn would drain the buffered observations, write the question into the
# harness's own memory, and book its tokens as simulation spend.
_PROBE_OUTPUT_TYPES = frozenset({OutputType.CHOICE, OutputType.STRUCTURED, OutputType.FLOAT})
_PROBE_TAGS = frozenset({"probe", "structured_probe"})
_ONE_SHOT_TAGS = _PROBE_TAGS | {"routing", "seed_post"}


def summarize_executed(executed: tuple[ExecutedToolCall, ...]) -> str:
    """A short human-readable summary of a turn's tool calls (fallback action text)."""
    if not executed:
        return "Harness turn produced no actions."
    parts = [call.name + ("" if call.ok else " (failed)") for call in executed]
    return "Executed: " + ", ".join(parts)


# Persona-pipeline fields a concrete harness agent folds into its persona/SOUL text, in
# render order. Concrete agents (FakeHarnessAgent, HermesAgent, ...) declare the ones they
# use and call this so the harness's identity is seeded from the same declarative persona
# data native agents use.
_PERSONA_FIELDS = ("context", "persona_context", "bio", "goal", "style", "instructions")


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


def _match_choice(answer: str, options: list[str]) -> str:
    """The single option ``answer`` names (whole-word match), or raise ``ValueError``."""
    lowered = answer.strip().lower()
    exact = [option for option in options if option.strip().lower() == lowered]
    if exact:
        return exact[0]
    named = [
        option
        for option in options
        if option.strip()
        and re.search(rf"(?<!\w){re.escape(option.strip().lower())}(?!\w)", lowered)
    ]
    if len(named) != 1:
        raise ValueError(f"Harness probe answer names {len(named)} of {options}: {answer!r}")
    return named[0]


class HarnessAgent(Agent):
    """An ``Agent`` whose turns are run by an embedded/out-of-process harness."""

    # Duck-typed marker read by the default action-prompt component: agents that want a
    # per-turn Tool Bridge get one bound into ``ActionSpec.extra_args['tool_surface']``.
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
    ) -> None:
        super().__init__(model)
        self._name = str(name)
        self._adapter = adapter
        self._persona = str(persona or "")
        self._probe_mode = str(probe_mode or "model").strip().lower()
        if self._probe_mode not in {"model", "harness"}:
            raise ValueError("probe_mode must be 'model' or 'harness'.")
        # Observations buffer between turns; an agent that rarely acts keeps only the
        # most recent ones (same knob and default as NativeAgent).
        self._observation_history = history_size(observation_history, 100)
        self._pending_observations: list[str] = []
        self._last_turn_summary: str = ""
        self._proxy_route: Upstream | None = None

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

    # ------------------------------------------------------------------ #
    # Observation buffering
    # ------------------------------------------------------------------ #

    def observe(self, observation: str) -> None:
        text = str(observation or "").strip()
        if text:
            self._pending_observations.append(text)
            del self._pending_observations[: -self._observation_history]

    def _drain_observations(self) -> str:
        text = "\n".join(self._pending_observations)
        self._pending_observations = []
        return text

    # ------------------------------------------------------------------ #
    # Acting
    # ------------------------------------------------------------------ #

    @staticmethod
    def _is_one_shot(action_spec: ActionSpec) -> bool:
        return action_spec.output_type in _PROBE_OUTPUT_TYPES or action_spec.tag in _ONE_SHOT_TAGS

    def act(self, action_spec: ActionSpec) -> ActionOutput:
        if self._is_one_shot(action_spec):
            return self._act_probe(action_spec)
        request = self._build_turn_request(action_spec)
        result = self._coerce_turn_result(self._adapter.run_turn(request))
        return self._turn_to_output(result, request.surface)

    async def act_async(self, action_spec: ActionSpec) -> ActionOutput:
        if self._is_one_shot(action_spec):
            return await asyncio.to_thread(self._act_probe, action_spec)
        request = self._build_turn_request(action_spec)
        run_turn_async = getattr(self._adapter, "run_turn_async", None)
        if callable(run_turn_async):
            result = self._coerce_turn_result(await run_turn_async(request))
        else:
            result = self._coerce_turn_result(
                await asyncio.to_thread(self._adapter.run_turn, request)
            )
        return self._turn_to_output(result, request.surface)

    def _build_turn_request(self, action_spec: ActionSpec) -> HarnessTurnRequest:
        surface = action_spec.extra_args.get("tool_surface")
        if not isinstance(surface, ToolSurface):
            raise TypeError(
                f"Harness agent '{self._name}' got a turn without a Tool Bridge "
                "(ActionSpec.extra_args['tool_surface']). The GM's action_prompt component "
                "must bind one for agents declaring `wants_tool_surface` (the default "
                "component does)."
            )
        return HarnessTurnRequest(
            agent_name=self._name,
            prompt=action_spec.prompt,
            observations=self._drain_observations(),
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
        return ActionOutput(output_type=OutputType.TEXT, text=text, structured=payload)

    # ------------------------------------------------------------------ #
    # Probes and other one-shot questions
    # ------------------------------------------------------------------ #

    def _act_probe(self, action_spec: ActionSpec) -> ActionOutput:
        run_probe = getattr(self._adapter, "run_probe", None)
        if self._probe_mode == "harness" and callable(run_probe):
            request = HarnessProbeRequest(
                agent_name=self._name,
                prompt=action_spec.prompt,
                options=tuple(action_spec.options),
            )
            phase = "probe" if action_spec.tag in _PROBE_TAGS else "other"
            with self._proxy_phase(phase):
                answer = str(run_probe(request) or "")
            return self._probe_answer_to_output(action_spec, answer)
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

    def _probe_answer_to_output(self, action_spec: ActionSpec, answer: str) -> ActionOutput:
        """Parse a free-text harness answer; an unparseable one raises (the probe runner
        records it as a failed probe) instead of being coerced to a default.
        """
        output_type = action_spec.output_type
        if output_type == OutputType.CHOICE:
            choice = _match_choice(answer, [str(option) for option in action_spec.options])
            return ActionOutput.choice_response(choice, raw=answer)
        if output_type == OutputType.FLOAT:
            try:
                value = float(answer.strip())
            except ValueError as exc:
                raise ValueError(f"Harness probe answer is not a number: {answer!r}") from exc
            return ActionOutput.float_response(value, raw=answer)
        if output_type == OutputType.STRUCTURED:
            parsed = json.loads(answer)
            if not isinstance(parsed, dict):
                raise ValueError(f"Harness probe answer is not a JSON object: {answer!r}")
            return ActionOutput.structured_response(parsed, raw=answer)
        return ActionOutput.from_text(answer, raw=answer)

    def _probe_context(self) -> str:
        parts: list[str] = []
        if self._persona:
            parts.append(self._persona)
        if self._last_turn_summary:
            parts.append(f"Your most recent activity: {self._last_turn_summary}")
        if self._pending_observations:
            parts.append("Recent observations:\n" + "\n".join(self._pending_observations[-5:]))
        return "\n\n".join(parts)

    # ------------------------------------------------------------------ #
    # Checkpoint state (snapshot only — harnesses are never replay-restored)
    # ------------------------------------------------------------------ #

    def get_state(self) -> dict[str, Any]:
        snapshot = getattr(self._adapter, "snapshot", None)
        adapter_state = dict(snapshot()) if callable(snapshot) else {}
        return {
            "observations": list(self._pending_observations),
            "last_turn_summary": self._last_turn_summary,
            "adapter": adapter_state,
        }

    def set_state(self, state: dict[str, Any]) -> None:
        if not state:
            return
        self._pending_observations = [str(item) for item in state.get("observations", [])][
            -self._observation_history :
        ]
        self._last_turn_summary = str(state.get("last_turn_summary", "") or "")
        restore = getattr(self._adapter, "restore", None)
        adapter_state = state.get("adapter")
        if callable(restore) and isinstance(adapter_state, dict):
            restore(adapter_state)
