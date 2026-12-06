"""Custom-mode resolve for social backends: ``ACTION TYPE`` / ``TARGET ID`` / ``CONTENT``.

The agent names a verb (``post``, ``like``, ...) and the backend's declared
``custom_verbs()`` say what it does, so nothing here knows any backend's
vocabulary: the component only parses the block, applies the per-flow action
filter, and hands the parsed action to ``SocialBackendApp.parse_and_resolve_action``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar

from silisocs.environments.backends.base import ActionResult
from silisocs.environments.backends.social.app import SocialBackendApp
from silisocs.environments.gm.components.base import is_finish_token
from silisocs.environments.gm.components.resolve import (
    _BaseResolveComponent,
    _record_parse_failure,
)
from silisocs.runtime.types import ActionFormat, ActionOutput, ResolveReport

_ACTION_BLOCK_PATTERN = re.compile(
    r"(?ims)^\s*(?P<label>ACTION TYPE|TARGET ID|CONTENT|REASONING)\s*:\s*"
    r"(?P<value>.*?)(?=^\s*(?:ACTION TYPE|TARGET ID|CONTENT|REASONING)\s*:|\Z)"
)
# What a model writes in TARGET ID when the action has no target.
_NO_TARGET_PLACEHOLDERS = {
    "",
    "n/a",
    "na",
    "none",
    "null",
    "[n/a]",
    "[none]",
    "[none - new post]",
    "[n/a - new post]",
}


def _normalize_target_id(target_id: str, *, needs_target: bool) -> str:
    """Reduce a TARGET ID to the id itself (a target verb) or ``""`` (a placeholder)."""
    cleaned = target_id.strip()
    if not cleaned:
        return ""
    if needs_target:
        # "Tweet ID: 4650" -> "4650"; a target without digits is left for the
        # backend to reject as an invalid target.
        digit_match = re.search(r"\d+", cleaned)
        return digit_match.group(0) if digit_match else cleaned
    normalized = re.sub(r"\s+", " ", cleaned.strip("[]").strip().lower())
    if normalized in _NO_TARGET_PLACEHOLDERS or normalized.startswith(("none", "n/a")):
        return ""
    return cleaned


def find_and_parse_action_data(
    data_string: str, needs_target: Callable[[str], bool]
) -> dict[str, str] | None:
    """Find and parse an ACTION TYPE/TARGET ID/CONTENT/REASONING block.

    ``needs_target(verb)`` (the backend's ``verb_needs_target``) decides how the
    TARGET ID is normalized.
    """
    parsed_sections: dict[str, str] = {}
    for match in _ACTION_BLOCK_PATTERN.finditer(data_string):
        label = match.group("label").strip().lower().replace(" ", "_")
        parsed_sections[label] = match.group("value").strip()

    action_type = parsed_sections.get("action_type", "").strip()
    if not action_type:
        return None

    return {
        "action_type": action_type,
        "target_id": _normalize_target_id(
            parsed_sections.get("target_id", ""),
            needs_target=needs_target(action_type.lower()),
        ),
        "content": parsed_sections.get("content", "").strip(),
        "reasoning": parsed_sections.get("reasoning", "").strip(),
    }


@dataclass(eq=False)
class ParsedActionResolveComponent(_BaseResolveComponent):
    """Resolve ACTION TYPE/TARGET ID/CONTENT output through the backend's custom verbs."""

    required_backend: ClassVar[type | None] = SocialBackendApp
    # Filters may name a verb literally (matched with a warning when the backend
    # declares no such verb or action).
    literal_filter_tokens: ClassVar[bool] = True
    action_format: ClassVar[ActionFormat | None] = ActionFormat.PARSED_ACTION

    def resolve(self, *, active_agent: str, action: ActionOutput | str) -> str:
        """Resolve raw action text into a backend operation result."""
        action_text = action.text if isinstance(action, ActionOutput) else str(action)
        action_data = find_and_parse_action_data(action_text, self.backend.verb_needs_target)
        if action_data is None:
            return _record_parse_failure(active_agent, action_text, "no ACTION TYPE block found")
        action_type = action_data["action_type"].strip().lower()
        if not self.action_allowed(active_agent, action_type):
            return self.reject_filtered_action(active_agent, action_type)
        # The backend validates the target, dispatches through its invoke path
        # (rejection handling, logging) and reports the outcome; the agent observes
        # the message text either way. The state lock (re-entrant) is held here too,
        # so a backend that overrides parse_and_resolve_action stays race-free.
        with self.backend.state_lock:
            result = self.backend.parse_and_resolve_action(active_agent, action_data)
        message = result.message if isinstance(result, ActionResult) else result
        return ResolveReport(message, finished=is_finish_token(action_type))
