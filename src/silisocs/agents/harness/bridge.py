"""The Tool Bridge: exposes a GM backend's action catalog to a harness agent.

A :class:`ToolSurface` is built per turn from the acting agent's GM backend. It is the
single, backend-agnostic seam every harness adapter consumes. The backend owns the
catalog: :meth:`schemas` returns ``backend.generate_tool_schemas()`` (already restricted
to the backend's ``enabled_actions``/``excluded_actions``), and :meth:`execute` forwards
to ``backend.invoke_action_detailed`` (which validates the call, logs committed actions
just like a native turn, and reports whether it committed). The surface adds only the
harness concerns: the GM's per-flow action filter (``action_allowed``, the same check the
native resolve applies), refusing calls that do not match the tool schemas it offered,
injecting the runtime-owned actor argument (via ``backend.action_accepts_param``, shared
with the native resolve components), and recording each call to ``harness_events.jsonl``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from typing import Any

from silisocs.agents.harness.types import ExecutedToolCall
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from silisocs.runtime.types import RUNTIME_AGENT_PARAM, RUNTIME_OWNED_ACTION_PARAMS

HARNESS_TOOL_FAILURES_COUNTER = "harness_tool_failures"

# harness_events.jsonl row discriminators (the EventLogger fixes event_type="harness").
EVENT_TOOL_EXECUTED = "tool_executed"
EVENT_TOOL_FAILED = "tool_failed"
EVENT_TURN_COMPLETED = "turn_completed"

_RESERVED_ACTOR_ARGS = RUNTIME_OWNED_ACTION_PARAMS
_RESULT_PREVIEW_CHARS = 500
_NOT_COMMITTED = "not-committed"


def _preview(text: str) -> str:
    text = str(text or "")
    return text if len(text) <= _RESULT_PREVIEW_CHARS else text[:_RESULT_PREVIEW_CHARS] + "…"


def _schema_name(schema: Mapping[str, Any]) -> str:
    return str(((schema or {}).get("function") or {}).get("name") or "").strip()


class ToolSurface:
    """Per-turn view of a backend's action catalog for one harness agent."""

    def __init__(
        self,
        *,
        backend: Any,
        agent_name: str,
        harness_logger: Any = None,
        action_allowed: Callable[[str, str], bool] | None = None,
    ) -> None:
        self._backend = backend
        self._agent_name = str(agent_name)
        self._harness_logger = harness_logger
        self._action_allowed = action_allowed
        self._executed: list[ExecutedToolCall] = []

    @property
    def agent_name(self) -> str:
        return self._agent_name

    @property
    def executed(self) -> tuple[ExecutedToolCall, ...]:
        """Every tool call attempted through this surface so far this turn, in order."""
        return tuple(self._executed)

    # ------------------------------------------------------------------ #
    # Discovery
    # ------------------------------------------------------------------ #

    def schemas(self) -> list[dict[str, Any]]:
        """Return the OpenAI-compatible tool schemas this agent may call.

        The backend's catalog (its ``enabled_actions``/``excluded_actions`` applied),
        minus any action the agent's per-flow filter forbids.
        """
        schemas = list(self._backend.generate_tool_schemas() or [])
        return [schema for schema in schemas if self._allowed(_schema_name(schema))]

    def tool_names(self) -> list[str]:
        """Return just the callable action names (schema name field)."""
        return [_schema_name(schema) for schema in self.schemas()]

    # ------------------------------------------------------------------ #
    # Execution
    # ------------------------------------------------------------------ #

    def execute(self, name: str, arguments: Mapping[str, Any] | None = None) -> ExecutedToolCall:
        """Validate and run one tool call, returning the result for the harness loop.

        A call the Bridge refuses (it does not match the offered tool schemas) counts
        toward ``harness_tool_failures``; a well-formed call the backend declines
        (an idempotent re-like, a missing post) is recorded as not committed but is
        not a failure — native turns are not counted for it either.
        """
        call = self._execute(str(name or "").strip(), dict(arguments or {}))
        if call.error and call.error != _NOT_COMMITTED:
            SimMetricsCollector.get().increment_counter(HARNESS_TOOL_FAILURES_COUNTER)
        self._executed.append(call)
        self._log_event(call)
        return call

    def _allowed(self, name: str) -> bool:
        return self._action_allowed is None or self._action_allowed(self._agent_name, name)

    def _execute(self, name: str, arguments: dict[str, Any]) -> ExecutedToolCall:
        def refused(error: str, result: str) -> ExecutedToolCall:
            return ExecutedToolCall(
                name=name, arguments=arguments, ok=False, error=error, result=result
            )

        if not name:
            return refused("empty-name", "No action name was provided.")
        reserved = sorted(set(arguments) & _RESERVED_ACTOR_ARGS)
        if reserved:
            return refused(
                "reserved-argument",
                "These arguments are managed by the platform and must not be supplied: "
                + ", ".join(reserved),
            )
        if not self._allowed(name):
            return refused(
                "flow-filtered",
                f"Action '{name}' is not permitted for your role in this scenario. "
                "Choose a different action from your available options.",
            )
        offered = {_schema_name(schema): schema for schema in self.schemas()}
        if name not in offered:
            return refused(
                "unknown-action",
                f"Unknown action '{name}'. Available actions: {', '.join(sorted(offered))}",
            )
        parameters = (offered[name].get("function") or {}).get("parameters") or {}
        missing = sorted(set(parameters.get("required") or ()) - set(arguments))
        unexpected = sorted(set(arguments) - set(parameters.get("properties") or {}))
        if missing or unexpected:
            return refused(
                "bad-arguments",
                f"Arguments for '{name}' do not match its schema"
                + (f"; missing: {', '.join(missing)}" if missing else "")
                + (f"; unexpected: {', '.join(unexpected)}" if unexpected else ""),
            )

        payload = dict(arguments)
        if self._backend.action_accepts_param(name, RUNTIME_AGENT_PARAM):
            payload[RUNTIME_AGENT_PARAM] = self._agent_name
        committed, result = self._backend.invoke_action_detailed(name, payload)
        return ExecutedToolCall(
            name=name,
            arguments=arguments,
            ok=bool(committed),
            error="" if committed else _NOT_COMMITTED,
            result=str(result),
        )

    # ------------------------------------------------------------------ #
    # Telemetry
    # ------------------------------------------------------------------ #

    def _log_event(self, call: ExecutedToolCall) -> None:
        log = getattr(self._harness_logger, "log", None)
        if not callable(log):
            return
        log(
            {
                "kind": EVENT_TOOL_EXECUTED if call.ok else EVENT_TOOL_FAILED,
                "agent_name": self._agent_name,
                "action": call.name,
                "arguments": dict(call.arguments),
                "ok": call.ok,
                "error": call.error,
                "result_preview": _preview(call.result),
            }
        )


class SurfaceRegistry:
    """Thread-safe map of a key (agent or harness session) -> its bound ToolSurface.

    For harnesses whose tool handlers are process-global and may run on the harness's
    own worker threads (Hermes, OpenClaw's MCP server): an adapter binds the surface for
    the duration of a turn and the handler looks it up by the key it is called with.
    """

    def __init__(self) -> None:
        self._surfaces: dict[str, ToolSurface] = {}
        self._lock = threading.Lock()

    def bind(self, key: str, surface: ToolSurface) -> None:
        with self._lock:
            self._surfaces[str(key)] = surface

    def clear(self, key: str) -> None:
        with self._lock:
            self._surfaces.pop(str(key), None)

    def get(self, key: str) -> ToolSurface | None:
        with self._lock:
            return self._surfaces.get(str(key))
