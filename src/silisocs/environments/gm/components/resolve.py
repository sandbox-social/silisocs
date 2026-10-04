"""Native resolve components: generic text, tool calls, and the shared resolve base.

The social custom mode (``ACTION TYPE`` / ``TARGET ID`` / ``CONTENT``) lives
beside its domain in ``gm/components/social_media/resolve.py``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, ClassVar

from silisocs.environments.gm.components.base import (
    ACTION_FLOW_FILTERED_COUNTER,
    HARNESS_TURNS_COUNTER,
    ResolveComponent,
    is_finish_token,
)
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from silisocs.runtime.types import (
    DEFAULT_FLOW_TAG,
    RUNTIME_AGENT_PARAM,
    RUNTIME_OWNED_ACTION_PARAMS,
    ActionFormat,
    ActionOutput,
    OutputType,
    ResolveReport,
)

_LOGGER = logging.getLogger(__name__)

PARSE_FAILURE_COUNTER = "action_parse_failures"

__all__ = [
    "ACTION_FLOW_FILTERED_COUNTER",
    "DEFAULT_FLOW_TAG",
    "HARNESS_TURNS_COUNTER",
    "PARSE_FAILURE_COUNTER",
    "GenericActionResolveComponent",
    "ToolCallingResolveComponent",
    "execute_tool_calls",
]


def _record_parse_failure(agent_name: str, action_text: str, reason: str) -> ResolveReport:
    """Surface a dropped agent action instead of failing silently.

    A bare finish token (a legitimate non-action) is not a failure: it resolves to
    an empty report flagged ``finished``.
    """
    if is_finish_token(action_text):
        return ResolveReport("", finished=True)
    if action_text.strip():
        SimMetricsCollector.get().increment_counter(PARSE_FAILURE_COUNTER)
        snippet = action_text.strip().replace("\n", " | ")
        if len(snippet) > 300:
            snippet = snippet[:300] + "…"
        _LOGGER.warning(
            "Dropped action from agent '%s' (%s). Raw output: %s",
            agent_name,
            reason,
            snippet,
        )
    return ResolveReport("", finished=False)


_RUNTIME_ARG_PATTERN = re.compile(
    r"(?im)^\s*(?:"
    + "|".join(re.escape(name) for name in sorted(RUNTIME_OWNED_ACTION_PARAMS))
    + r")\s*:"
)


@dataclass(eq=False)
class _BaseResolveComponent(ResolveComponent):
    """Base class for the built-in text/tool-call resolvers.

    ``flow_action_filters`` / ``agent_flow_tags`` let a directly constructed resolver
    bind its per-flow filter (see :meth:`ResolveComponent.set_flow_action_filters`);
    under a game master the GM binds the slot's filter itself. Concrete resolvers
    implement :meth:`resolve`.
    """

    backend: Any
    action_prompt_template: str = ""
    model: Any = None
    flow_action_filters: Any = None
    agent_flow_tags: Any = None

    # The grammar this resolver reads; the GM binds it into the action prompt so
    # a non-LLM agent writes that shape. None: the resolver declares no format.
    action_format: ClassVar[ActionFormat | None] = None

    def __post_init__(self) -> None:
        self.set_flow_action_filters(
            self.flow_action_filters, backend=self.backend, agent_flow_tags=self.agent_flow_tags
        )

    def resolve_action(self, agent_name: str, action: ActionOutput | str) -> str:
        """Resolve one agent's action through the concrete :meth:`resolve`."""
        return self.resolve(active_agent=agent_name, action=action)

    def _action_has_parameter(self, action_name: str, parameter_name: str) -> bool:
        """Return whether an app action accepts the named parameter."""
        # Declared on BackendApp and enforced by the backend factory, so this is a
        # direct call (matching the harness Tool Bridge): a missing method is a
        # broken backend, not a "no such parameter" answer.
        return bool(self.backend.action_accepts_param(action_name, parameter_name))

    def resolve(self, *, active_agent: str, action: ActionOutput | str) -> str:
        """Resolve raw action text into backend operation result."""
        raise NotImplementedError


@dataclass(eq=False)
class GenericActionResolveComponent(_BaseResolveComponent):
    """Resolve generic ACTION: name / param: value format."""

    action_format: ClassVar[ActionFormat | None] = ActionFormat.GENERIC_ACTION

    def resolve(self, *, active_agent: str, action: ActionOutput | str) -> str:
        """Resolve generic action text into a backend operation result."""
        action_text = action.text if isinstance(action, ActionOutput) else str(action)
        action_match = re.search(r"(?i)ACTION:\s*(\w+)", action_text)
        if not action_match:
            return _record_parse_failure(active_agent, action_text, "no ACTION: line found")
        action_name = action_match.group(1).strip()
        if not self.action_allowed(active_agent, action_name):
            return self.reject_filtered_action(active_agent, action_name)
        args_text = action_text[action_match.end() :].strip()
        if _RUNTIME_ARG_PATTERN.search(args_text):
            raise ValueError(
                "Agent action output must not include runtime-owned actor arguments "
                f"({RUNTIME_AGENT_PARAM})."
            )
        if self._action_has_parameter(action_name, RUNTIME_AGENT_PARAM):
            args_text = f"{RUNTIME_AGENT_PARAM}: {active_agent}" + (
                f"\n{args_text}" if args_text else ""
            )
        return ResolveReport(
            self.backend.invoke_action_by_name(action_name, args_text) or "",
            finished=is_finish_token(action_name),
        )


@dataclass(eq=False)
class ToolCallingResolveComponent(_BaseResolveComponent):
    """Resolve typed tool-call invocations from an agent action output."""

    action_format: ClassVar[ActionFormat | None] = ActionFormat.TOOL_CALLING
    consumes_tool_calls: ClassVar[bool] = True

    def resolve(self, *, active_agent: str, action: ActionOutput | str) -> str:
        """Handle typed tool calls from an agent."""
        if not isinstance(action, ActionOutput) or action.output_type != OutputType.TOOL_CALLS:
            raise TypeError("ToolCallingResolveComponent requires ActionOutput.TOOL_CALLS.")
        return execute_tool_calls(self, self.backend, active_agent, action)


def execute_tool_calls(
    resolver: ResolveComponent, backend: Any, agent_name: str, action: ActionOutput
) -> ResolveReport:
    """Execute ``action``'s typed tool calls on ``backend`` as ``agent_name``.

    The one tool-call execution path: the ``tool_calling`` resolver runs agent calls
    through it, and the game master runs any typed call (a seed post, an injected
    action) through it when the agent's resolver reads text only. ``resolver``
    supplies the per-flow action filter.
    """
    tool_calls = [(call.name, dict(call.arguments)) for call in action.tool_calls]
    if not tool_calls:
        raise ValueError("TOOL_CALLS action output must include at least one tool call.")

    # Two passes (order-preserving): validate every call first — raising on a
    # forbidden actor arg BEFORE any backend side effect — then dispatch the
    # allowed calls. This keeps a multi-tool batch atomic, so a forbidden call
    # later in the batch cannot leave earlier calls partially committed.
    plans: list[tuple[str, Any]] = []  # ("reject", message) | ("call", (name, payload))
    for tool_name, arguments in tool_calls:
        if not resolver.action_allowed(agent_name, tool_name):
            plans.append(("reject", resolver.reject_filtered_action(agent_name, tool_name)))
            continue
        payload = dict(arguments)
        provided_actor_args = sorted(set(payload) & RUNTIME_OWNED_ACTION_PARAMS)
        if provided_actor_args:
            raise ValueError(
                "Agent tool calls must not include runtime-owned actor arguments: "
                + ", ".join(provided_actor_args)
            )
        if backend.action_accepts_param(tool_name, RUNTIME_AGENT_PARAM):
            payload[RUNTIME_AGENT_PARAM] = agent_name
        plans.append(("call", (tool_name, payload)))

    # Dispatch each planned call, tracking how many COMMITTED a backend change
    # (validated + executed without error) vs how many were merely attempted, so
    # a committed-counting turn policy can tell an accepted action from a rejected
    # or failed one. Rejects are attempted-not-committed. A duck-typed backend that
    # implements only invoke_action_with_kwargs (not the detailed seam) can't report
    # commit outcomes -> committed stays None (policy falls back to emitted counting).
    detailed = getattr(backend, "invoke_action_detailed", None)
    detailed = detailed if callable(detailed) else None
    results: list[str] = []
    committed: int | None = 0 if detailed is not None else None
    for kind, value in plans:
        if kind == "reject":
            results.append(str(value))
            continue
        tool_name, payload = value
        if detailed is not None:
            ok, result = detailed(tool_name, payload)
            committed = (committed or 0) + int(bool(ok))
        else:
            result = backend.invoke_action_with_kwargs(tool_name, payload)
        results.append(str(result))
    return ResolveReport(
        "\n".join(result for result in results if result),
        committed=committed,
        attempted=len(plans),
        finished=any(is_finish_token(name) for name, _ in tool_calls),
    )


# Moved to the social layer (the ACTION TYPE format is the social custom mode).
_MOVED_TO_SOCIAL = frozenset({"ParsedActionResolveComponent", "find_and_parse_action_data"})


def __getattr__(name: str) -> Any:
    if name in _MOVED_TO_SOCIAL:
        raise AttributeError(
            f"{__name__}.{name} moved to "
            f"silisocs.environments.gm.components.social_media.resolve.{name}; "
            "update the import or class_path (built_in: parsed_action is unchanged)."
        )
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
