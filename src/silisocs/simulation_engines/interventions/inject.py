"""One-shot event interventions: inject an action or a post, broadcast an observation.

Injections go through the GM's resolve pipeline (``InterventionContext.resolve_action``),
the same seam agents speak, so they name no backend method.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from typing import Any, ClassVar

from silisocs.environments.gm.backend_set import posting_backend
from silisocs.runtime.class_loading import call_capability
from silisocs.runtime.types import ActionOutput, ToolCall
from silisocs.simulation_engines.interventions.base import (
    InterventionContext,
    InterventionHandler,
    register_intervention,
    resolve_gm,
    validate_gm_target,
)

logger = logging.getLogger(__name__)


@register_intervention
class _InjectAction(InterventionHandler):
    """Generic one-shot injection: any backend catalog action, invoked by name.

    The payload is a typed ``ToolCall`` — the same platform-neutral action
    language agents emit — resolved through the GM's resolve component.
    ``inject_post`` is sugar over this path for the common "post text" case.
    """

    kind = "inject_action"
    persistent = False
    allowed_keys = frozenset({"action", "args", "gm"})
    agent_keys = ("agent",)

    def validate(
        self,
        action: Mapping[str, Any],
        *,
        gm_names: Collection[str],
        flow_names: Collection[str] = (),
    ) -> None:
        if not str(action.get("agent") or "").strip():
            raise ValueError("inject_action requires a non-empty 'agent'.")
        if not str(action.get("action") or "").strip():
            raise ValueError("inject_action requires a non-empty 'action' (backend action name).")
        args = action.get("args")
        if args is not None and not isinstance(args, Mapping):
            raise ValueError("inject_action 'args' must be a mapping of action arguments.")
        validate_gm_target(action, gm_names)

    def apply(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        gm = resolve_gm(action, ctx)
        output = ActionOutput.from_tool_calls(
            [ToolCall(str(action["action"]).strip(), dict(action.get("args") or {}))]
        )
        ctx.resolve_action(gm, str(action["agent"]).strip(), output)


@register_intervention
class _InjectPost(InterventionHandler):
    """Sugar for ``inject_action``: post ``text`` as ``author`` via the backend's post action.

    The GM's backend builds the call through its declared ``post_action``
    capability, so this handler names no backend action or class; ``args``
    override that action's defaults. ``author`` may be any account, not only a
    simulated agent: a name no agent has posts from a backend-only account (the
    backend's ``ensure_account`` capability), created on its first post.
    """

    kind = "inject_post"
    persistent = False
    # ``backend`` names which of a GM's several backends takes the post.
    allowed_keys = frozenset({"text", "args", "gm", "backend"})
    account_keys = ("author",)
    retired_keys: ClassVar[Mapping[str, str]] = {
        "subreddit": "backend-specific post arguments go in args: {<argument>: <value>} "
        "(unset = the backend's own default)",
        "action_mapping": "the backend declares its post action (the "
        "SocialBackendApp.post_action capability), or use inject_action with the "
        "action's name",
    }

    def validate(
        self,
        action: Mapping[str, Any],
        *,
        gm_names: Collection[str],
        flow_names: Collection[str] = (),
    ) -> None:
        if not str(action.get("author") or "").strip():
            raise ValueError("inject_post requires a non-empty 'author'.")
        if not str(action.get("text") or "").strip():
            raise ValueError("inject_post requires non-empty 'text'.")
        args = action.get("args")
        if args is not None and not isinstance(args, Mapping):
            raise ValueError("inject_post 'args' must be a mapping of post-action arguments.")
        validate_gm_target(action, gm_names)

    def apply(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        gm = resolve_gm(action, ctx)
        backend, qualify = posting_backend(gm, action.get("backend"))
        author = str(action["author"]).strip()
        call = call_capability(
            backend,
            "post_action",
            author,
            str(action["text"]).strip(),
            kwargs=action.get("args"),
            requester="inject_post",
            hint=_POST_HINT,
        )
        if author not in {agent.name for agent in ctx.agents}:
            _ensure_account(backend, author)
        ctx.resolve_action(gm, author, ActionOutput.from_tool_calls([qualify(call)]))


_POST_HINT = "Post through one of its catalog actions instead (inject_action)."


def _ensure_account(backend: Any, author: str) -> None:
    """Give a non-agent ``inject_post`` author an account on the posting backend."""
    ensure_account = getattr(backend, "ensure_account", None)
    if not callable(ensure_account):
        raise ValueError(
            f"inject_post: {author!r} is not a simulated agent and backend "
            f"{type(backend).__name__} has no accounts to post from (ensure_account)."
        )
    try:
        ensure_account(author)
    except ValueError as exc:
        raise ValueError(f"inject_post: cannot post as {author!r}: {exc}") from exc
    logger.info("inject_post: %r is not a simulated agent; posting from its own account.", author)


@register_intervention
class _BroadcastObservation(InterventionHandler):
    kind = "broadcast_observation"
    persistent = False
    allowed_keys = frozenset({"text"})
    agent_keys = ("agents",)

    def validate(
        self,
        action: Mapping[str, Any],
        *,
        gm_names: Collection[str],
        flow_names: Collection[str] = (),
    ) -> None:
        if not str(action.get("text") or "").strip():
            raise ValueError("broadcast_observation requires non-empty 'text'.")
        targets = action.get("agents")
        if targets is not None and not isinstance(targets, (list, tuple)):
            raise ValueError("broadcast_observation 'agents' must be a list (empty = all).")

    def apply(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        text = str(action["text"])
        targets = {str(n) for n in (action.get("agents") or [])}
        for agent in ctx.agents:
            if not targets or agent.name in targets:
                agent.observe(text)
