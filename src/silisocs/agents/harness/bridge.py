"""The Tool Bridge: exposes a GM backend's action catalog to a harness agent.

A :class:`ToolSurface` is built per turn by the acting agent's game master. It is the
single, backend-agnostic seam every harness adapter consumes. The backend owns the
catalog: :meth:`schemas` returns ``backend.generate_tool_schemas()`` (already restricted
to the backend's ``enabled_actions``/``excluded_actions``). The game master owns
execution: :meth:`execute` hands each valid call to the GM's ``dispatch``, which runs it
through the agent's resolve component under the GM's turn lock, so every rule a resolver
enforces binds harness agents exactly as it binds native ones. The surface adds only the
harness concerns: the GM's per-flow action filter (``action_allowed``), refusing calls
that do not match the tool schemas it offered, the episode's action budget, and recording
each call to ``harness_events.jsonl``. There is no path around the game master: a
surface always executes through its ``dispatch``.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Protocol

from silisocs.agents.harness.types import ExecutedToolCall
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from silisocs.runtime.types import (
    FINISH_TOKENS,
    RUNTIME_OWNED_ACTION_PARAMS,
)

HARNESS_TOOL_FAILURES_COUNTER = "harness_tool_failures"

# harness_events.jsonl row discriminators (the EventLogger fixes event_type="harness").
EVENT_TOOL_EXECUTED = "tool_executed"
EVENT_TOOL_FAILED = "tool_failed"
EVENT_TURN_COMPLETED = "turn_completed"
# A tool the harness used that is not a backend action (its own shell, web or file tool).
EVENT_SIDE_TOOL_USED = "side_tool_used"

_RESERVED_ACTOR_ARGS = RUNTIME_OWNED_ACTION_PARAMS
_RESULT_PREVIEW_CHARS = 500
_NOT_COMMITTED = "not-committed"
# The agent's action budget for the episode is spent (see ``ActionBudget``): neither a
# Bridge refusal nor a backend decline, so it is logged but never counted as a failure.
BUDGET_EXHAUSTED = "budget-exhausted"
BUDGET_EXHAUSTED_MESSAGE = (
    "Your action budget for this episode is spent: the world pauses here. Take no "
    "further actions now and end your turn with your summary; you act again next episode."
)


class ActionBudget(Protocol):
    """A per-agent action allowance the Tool Bridge enforces inside one harness turn.

    The engine binds one onto the turn's surface (:meth:`ToolSurface.bind_budget`)
    when an episode is defined by a number of actions (the ``autonomous`` step
    strategy). ``acquire`` reserves one action and returns ``False`` when none is
    left; ``release`` gives a reservation back when the call did not commit. Reads
    (the backend's declared ``read_actions``) and the FINISHED control action never
    draw on it.
    """

    def acquire(self) -> bool: ...

    def release(self) -> None: ...


def _preview(text: str) -> str:
    text = str(text or "")
    return text if len(text) <= _RESULT_PREVIEW_CHARS else text[:_RESULT_PREVIEW_CHARS] + "…"


def _schema_name(schema: Mapping[str, Any]) -> str:
    return str(((schema or {}).get("function") or {}).get("name") or "").strip()


# Executes one validated call: ``(action name, arguments) -> (committed, result text)``.
# The arguments never carry the actor; the dispatcher supplies it.
ToolDispatch = Callable[[str, dict[str, Any]], tuple[bool, str]]


class ToolSurface:
    """Per-turn view of a backend's action catalog for one harness agent."""

    def __init__(
        self,
        *,
        backend: Any,
        agent_name: str,
        dispatch: ToolDispatch,
        harness_logger: Any = None,
        action_allowed: Callable[[str, str], bool] | None = None,
    ) -> None:
        self._backend = backend
        self._agent_name = str(agent_name)
        self._dispatch = dispatch
        self._harness_logger = harness_logger
        self._action_allowed = action_allowed
        self._executed: list[ExecutedToolCall] = []
        self._budget: ActionBudget | None = None
        self._observe: Callable[[], str] | None = None
        # The offered tools, computed once per turn: the catalog and filters are
        # fixed for a turn, and every call is validated against them.
        self._offered: dict[str, dict[str, Any]] | None = None
        self._reads: frozenset[str] | None = None

    @property
    def agent_name(self) -> str:
        return self._agent_name

    def bind_budget(self, budget: ActionBudget | None) -> None:
        """Enforce ``budget`` on this turn's non-read actions (``None`` = unbounded)."""
        self._budget = budget

    def bind_observation(self, observe: Callable[[], str] | None) -> None:
        """Follow every executed call's result with ``observe()`` (``None`` = don't).

        How ``observe_before_act: always`` reaches a harness agent: its actions are
        tool calls, so the agent's ordinary observation arrives with each result,
        before it picks its next call.
        """
        self._observe = observe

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
        return list(self._offered_schemas().values())

    def tool_names(self) -> list[str]:
        """Return just the callable action names (schema name field)."""
        return list(self._offered_schemas())

    def read_actions(self) -> list[str]:
        """Offered tools the backend declares as reads (empty when it declares none)."""
        return [name for name in self._offered_schemas() if name in self._declared_reads()]

    def _offered_schemas(self) -> dict[str, dict[str, Any]]:
        if self._offered is None:
            schemas = self._backend.generate_tool_schemas() or []
            self._offered = {
                _schema_name(schema): schema
                for schema in schemas
                if self._allowed(_schema_name(schema))
            }
        return self._offered

    def _declared_reads(self) -> frozenset[str]:
        if self._reads is None:
            declared = getattr(self._backend, "read_actions", None)
            self._reads = frozenset(declared()) if callable(declared) else frozenset()
        return self._reads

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
        return self._record(self._execute(str(name or "").strip(), dict(arguments or {})))

    def refuse(
        self, name: str, error: str, result: str, arguments: Mapping[str, Any] | None = None
    ) -> ExecutedToolCall:
        """Record a call an adapter refused before it reached :meth:`execute`.

        For refusals only the adapter can detect (arguments that are not a JSON
        object): counted toward ``harness_tool_failures`` and logged exactly like a
        Bridge refusal.
        """
        call = ExecutedToolCall(
            name=str(name or "").strip(),
            arguments=dict(arguments or {}),
            ok=False,
            error=error,
            result=result,
        )
        return self._record(call)

    def _record(self, call: ExecutedToolCall) -> ExecutedToolCall:
        if call.error and call.error not in (_NOT_COMMITTED, BUDGET_EXHAUSTED):
            SimMetricsCollector.get().increment_counter(HARNESS_TOOL_FAILURES_COUNTER)
        self._executed.append(call)
        self._log_event(call)
        return call

    def _allowed(self, name: str) -> bool:
        return self._action_allowed is None or self._action_allowed(self._agent_name, name)

    def _execute(self, name: str, arguments: dict[str, Any]) -> ExecutedToolCall:
        refusal = self._refusal(name, arguments)
        if refusal is not None:
            return refusal
        budgeted = self._budget is not None and self._draws_on_budget(name)
        if budgeted and not self._budget.acquire():  # type: ignore[union-attr]
            return ExecutedToolCall(
                name=name,
                arguments=arguments,
                ok=False,
                error=BUDGET_EXHAUSTED,
                result=BUDGET_EXHAUSTED_MESSAGE,
            )
        committed, result = self._dispatch(name, dict(arguments))
        if budgeted and not committed:
            self._budget.release()  # type: ignore[union-attr]
        return ExecutedToolCall(
            name=name,
            arguments=arguments,
            ok=bool(committed),
            error="" if committed else _NOT_COMMITTED,
            result=self._with_observation(str(result)),
        )

    def _with_observation(self, result: str) -> str:
        observation = self._observe().strip() if self._observe is not None else ""
        return f"{result}\n\n{observation}" if observation else result

    def _refusal(self, name: str, arguments: dict[str, Any]) -> ExecutedToolCall | None:
        """Why the Bridge refuses this call before it reaches the backend (``None`` = valid)."""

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
        offered = self._offered_schemas()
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
        return None

    def _draws_on_budget(self, name: str) -> bool:
        """Whether ``name`` is an action (not a declared read, not FINISHED)."""
        return name.upper() not in FINISH_TOKENS and name not in self._declared_reads()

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


NO_SURFACE_MESSAGE = "No active tool surface; the harness may only act during its turn."


def _parse_arguments(raw: Any) -> dict[str, Any] | str:
    """A tool call's arguments as a dict, or the refusal message when they are not one.

    Harness tool handlers receive arguments as a dict or a JSON string; blank/``None``
    means no arguments.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return "Could not parse the arguments: expected a JSON object."
    if not isinstance(raw, Mapping):
        return "The arguments must be a JSON object."
    return dict(raw)


class SurfaceRegistry:
    """Thread-safe map of a key (agent or harness session) -> its bound ToolSurface.

    For harnesses whose tool handlers are process-global and may run on the harness's
    own worker threads (Hermes, OpenClaw's MCP server): an adapter binds the surface for
    the duration of a turn (:meth:`bound`) and the handler routes each call by the key
    it is called with (:meth:`execute`).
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

    @contextmanager
    def bound(self, key: str, surface: ToolSurface) -> Iterator[ToolSurface]:
        """Bind ``surface`` under ``key`` for the ``with`` block (one harness turn)."""
        self.bind(key, surface)
        try:
            yield surface
        finally:
            self.clear(key)

    def execute(self, key: str, name: str, arguments: Any = None) -> ExecutedToolCall:
        """Run one handler-dispatched tool call on the surface bound under ``key``.

        ``arguments`` may be a dict or a JSON string. Every refusal is counted toward
        ``harness_tool_failures`` exactly once: a call with no bound surface (outside a
        turn — there is no turn log to write it to, so it is counted only), and
        arguments that are not a JSON object (counted and logged by the surface, like
        any Bridge refusal).
        """
        surface = self.get(key)
        if surface is None:
            SimMetricsCollector.get().increment_counter(HARNESS_TOOL_FAILURES_COUNTER)
            return ExecutedToolCall(
                name=str(name or ""), ok=False, error="no-surface", result=NO_SURFACE_MESSAGE
            )
        parsed = _parse_arguments(arguments)
        if isinstance(parsed, str):
            return surface.refuse(name, "bad-arguments", f"Action '{name}': {parsed}")
        return surface.execute(name, parsed)
