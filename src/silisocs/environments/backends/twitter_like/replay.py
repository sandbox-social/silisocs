"""Checkpoint replay for twitter_like: a logged action event -> the tool call that redoes it.

``TwitterLikeApp`` declares this as its ``replay_mapper``, which the built-in
``social_action_event_replay`` restore strategy reads. A custom backend that wants
replay writes the same kind of function next to itself and declares it the same way
(or registers it for its ``backend_type`` with ``register_replay_mapper``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from silisocs.runtime.types import ActionOutput, ToolCall

Args = Callable[[str, Mapping[str, Any]], dict[str, Any]]

# Logged field names, most specific first (older logs used the later spellings).
_POST_ID_KEYS = ("post_id", "tweet_id", "target_id")
_TEXT_KEYS = ("post_text", "text", "content", "status")
_QUOTE_TEXT_KEYS = ("content", "post_text", "status")
_TARGET_USER_KEYS = ("target_user", "target", "user")


def _require(label: str, data: Mapping[str, Any], keys: tuple[str, ...], what: str) -> str:
    """The first non-empty value among ``keys``; a missing one is a malformed log row."""
    for key in keys:
        if data.get(key):
            return str(data[key])
    raise ValueError(f"{label} event missing {what}: {data}")


def _post(label: str, data: Mapping[str, Any]) -> dict[str, Any]:
    return {"post_id": _require(label, data, _POST_ID_KEYS, "target id")}


def _status(keys: tuple[str, ...]) -> Args:
    return lambda label, data: {"status": _require(label, data, keys, "text")}


def _reply(keys: tuple[str, ...]) -> Args:
    return lambda label, data: {**_post(label, data), **_status(keys)(label, data)}


def _target_user(label: str, data: Mapping[str, Any]) -> dict[str, Any]:
    return {"target_user": _require(label, data, _TARGET_USER_KEYS, "target user")}


def _bio(label: str, data: Mapping[str, Any]) -> dict[str, Any]:
    bio = data.get("new_bio") or data.get("bio")
    if bio is None:
        raise ValueError(f"{label} event missing bio: {data}")
    return {"bio": str(bio)}


def _report(label: str, data: Mapping[str, Any]) -> dict[str, Any]:
    # An explicitly logged reason (even "") is kept; an absent one uses the default.
    reason = data.get("reason")
    return _post(label, data) if reason is None else {**_post(label, data), "reason": str(reason)}


# Logged label -> (action to replay, its arguments from the logged data).
_REPLAY: dict[str, tuple[str, Args]] = {
    "post": ("create_tweet", _status(_TEXT_KEYS)),
    "reply": ("reply_to_tweet", _reply(_TEXT_KEYS)),
    "quote_repost": ("quote_repost_tweet", _reply(_QUOTE_TEXT_KEYS)),
    "like": ("like_tweet", _post),
    "unlike": ("unlike_tweet", _post),
    "repost": ("repost_tweet", _post),
    # Logged by the removed ``unlike_post`` action (runs written before 0.5.0).
    "unlike_post": ("unlike_tweet", _post),
    "dislike_post": ("dislike_post", _post),
    "undo_dislike_post": ("undo_dislike_post", _post),
    "report_post": ("report_post", _report),
    "follow": ("follow_user", _target_user),
    "unfollow": ("unfollow_user", _target_user),
    "mute_user": ("mute_user", _target_user),
    "unmute_user": ("unmute_user", _target_user),
    "update_profile": ("update_profile", _bio),
}


def microblog_event_to_replay_action(label: str, data: Mapping[str, Any]) -> ActionOutput | None:
    """Map one logged twitter_like action event to the action that replays it.

    Setup and read rows never reach it: the restore strategy skips the labels
    the backend declares in ``non_replayable_labels``. Raises on any other label
    this backend never logs.
    """
    if label not in _REPLAY:
        raise ValueError(f"Unknown microblog action event label for checkpoint replay: {label}")
    action, args = _REPLAY[label]
    return ActionOutput.from_tool_calls([ToolCall(action, args(label, data))])
