"""Mastodon social network app for simulation.

``SocialNetworkApp`` is the Mastodon implementation of the ``SocialBackendApp``
interface. It wraps a live Mastodon server through ``mastodon_ops`` (only when
``perform_operations`` is on; otherwise every action is a logged dry run) and
exposes ``@app_action`` methods to the game master.
"""

import dataclasses
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from html import unescape
from pathlib import Path
from typing import Any

from silisocs.environments.backends.base import (
    COLOR_TYPE,
    ActionResult,
    SocialBackendApp,
    app_action,
    is_action_rejection,
    record_invalid_action_target,
    record_unexpected_action_error,
)
from silisocs.environments.backends.event_semantics import social_event_semantics
from silisocs.environments.backends.mastodon.errors import PartialDeletionError
from silisocs.runtime.types import RUNTIME_AGENT_PARAM, ActionOutput, ToolCall

_LOGGER = logging.getLogger(__name__)

_MASTODON_EXTRA_INSTALL_HINT = (
    "Mastodon live operations require the optional Mastodon dependencies. "
    "Install them with `pip install 'silisocs[mastodon]'` or "
    "`uv sync --extra mastodon` before setting "
    "`env.gm.backend.params.perform_operations=true`."
)
_DRY_RUN_NOTICE = "Skipping real Mastodon API call since perform_operations is set to False"
# Custom-mode verbs whose TARGET ID must be a toot id.
_TARGET_REQUIRED_ACTIONS = frozenset({"reply", "reply_to_toot", "like", "like_toot", "boost"})


def _load_mastodon_ops() -> Any:
    """Import the optional Mastodon operations module only for live mode."""
    try:
        from silisocs.environments.backends.mastodon import mastodon_ops
    except ModuleNotFoundError as exc:
        if exc.name == "mastodon" or str(exc.name).startswith(("mastodon.", "dotenv")):
            raise RuntimeError(_MASTODON_EXTRA_INSTALL_HINT) from exc
        raise
    return mastodon_ops


def _display_name_key(display_name: str) -> str:
    """Return the account lookup key for a display name: its words joined."""
    return "".join(str(display_name).split())


def _display_name_aliases(display_name: str) -> tuple[str, ...]:
    """Return the names an agent may be referred by: full, joined, and first name."""
    raw_name = str(display_name).strip()
    parts = raw_name.split()
    return tuple(dict.fromkeys(a for a in (raw_name, _display_name_key(raw_name), *parts[:1]) if a))


def _clean_html(html_string: str) -> str:
    """Strip tags and collapse whitespace in a status's HTML content."""
    return re.sub(r"\s+", " ", re.sub("<[^<]+?>", "", unescape(html_string))).strip()


def _is_real_id(value: Any) -> bool:
    return value not in (None, "", "None")


# region[Mastodon Social Network App]


@dataclasses.dataclass
class SocialNetworkApp(SocialBackendApp):
    """Mastodon social network app.

    A Twitter-like application: post toots, follow users, like, boost, reply,
    and read notifications. Actions that reference a post need a real
    ``toot_id`` from a timeline.
    """

    action_logger: Any = None
    # Self-described analysis semantics (custom-mode labels the decorators can't
    # see); decorator-declared tags on new actions merge in on top.
    event_semantics = social_event_semantics(
        roots={"post", "post_status"},
        replies={"reply"},
        reactions={"like_toot", "boost_toot"},
        follows={"follow", "unfollow"},
        negative={"block_user", "mute_account"},
        reads={"get_public_timeline", "get_own_timeline", "get_user_timeline"},
        content_ids=("toot_id",),
        response_ids=("toot_id",),
        parent_ids=("reply_to.toot_id", "in_reply_to_id"),
    )
    # Mastodon's authoritative state lives on a live server a checkpoint cannot
    # snapshot, so its checkpoint "state" is its committed action history (the
    # committed-events mirror): ``set_state`` replays it to rebuild the server.
    # like/boost/reply targets are remapped from the old toot id to the new one,
    # so replay yields a *similar*, not identical, server state.
    provides_checkpoint_state = True
    perform_operations: bool = False
    reset_server_on_setup: bool = False
    # Directory agents may attach media from. None disables attachments: an agent
    # must never be able to make the process read and upload arbitrary local files.
    media_dir: str | None = None
    app_description: str = "MastodonSocialNetworkApp"
    _log_color: COLOR_TYPE = dataclasses.field(default="blue", init=False)
    _mastodon_ops: Any = dataclasses.field(default=None, init=False)
    _user_mapping: dict[str, str] = dataclasses.field(default_factory=dict, init=False)
    # First names shared by several agents: referring to someone by one is refused.
    _ambiguous_aliases: set[str] = dataclasses.field(default_factory=set, init=False)
    # Checkpoint-replay state: maps a pre-resume (logged) toot id to the new id
    # the server assigns when the post is re-created during replay.
    _replay_id_map: dict[str, str] = dataclasses.field(default_factory=dict, init=False)
    _pending_replay_old_id: str | None = dataclasses.field(default=None, init=False)

    def __post_init__(self) -> None:  # noqa: D105
        super().__init__()
        if self.perform_operations:
            self._mastodon_ops = _load_mastodon_ops()

    def name(self) -> str:
        """Define the name of the app."""
        return "MastodonSocialNetworkApp"

    def description(self) -> str:
        """Define the description of the app."""
        return self.app_description

    def _log_action_event(self, *args: Any, **kwargs: Any) -> None:
        """Accept Mastodon's single event-dict form as well as the base positional form."""
        if len(args) == 1 and isinstance(args[0], dict) and not kwargs:
            event = args[0]
        elif len(args) >= 3:
            event = {"source_user": args[0], "label": args[1], "data": args[2]}
        else:
            event = dict(kwargs)
        super()._log_action_event(
            str(event.get("source_user", "")),
            str(event.get("label", "")),
            dict(event.get("data") or {}),
        )

    def _require_mastodon_ops(self) -> Any:
        """Return the live Mastodon operations module, importing it if needed."""
        if self._mastodon_ops is None:
            self._mastodon_ops = _load_mastodon_ops()
        return self._mastodon_ops

    def _live(self, failure: str, op: str, *args: Any, **kwargs: Any) -> Any:
        """Run a live op, or return None in dry-run mode.

        A request the server refused as invalid (unknown account or toot, bad
        argument — the ops' ``REJECTED_ERRORS``) becomes a rejection,
        ``ValueError("<failure>: <reason>")``, which the agent sees. Anything else
        (network, auth, rate limit, 5xx, a bug) propagates and is counted as an
        unexpected backend error.
        """
        if not self.perform_operations:
            self._print(_DRY_RUN_NOTICE, color="light_grey")
            return None
        ops = self._require_mastodon_ops()
        try:
            return getattr(ops, op)(*args, **kwargs)
        except getattr(ops, "REJECTED_ERRORS", ()) as exc:
            raise ValueError(f"{failure}: {exc}") from exc

    # ------------------------------------------------------------------ #
    # Checkpoint: the committed history is the state
    # ------------------------------------------------------------------ #

    def get_state(self) -> dict[str, Any]:
        """Embed the user mapping and the committed action history."""
        return {
            "user_mapping": dict(self._user_mapping),
            "committed_events": self._committed_events_state(),
        }

    def set_state(self, state: dict[str, Any]) -> None:
        """Rebuild the server by replaying the checkpointed committed history.

        The live server is wiped during resume init (``reset_server_on_setup``).
        Each committed action is remapped (old->new toot ids) and re-executed as
        its original user, in order, without writing to the action log again.
        A replayed action that does not commit raises: the restored world would
        silently differ from the checkpoint. Afterwards the mirror is restored
        exactly (labels and episodes).
        """
        if not isinstance(state, Mapping):
            raise TypeError("Mastodon checkpoint state must be a mapping.")
        if state.get("user_mapping"):
            self._apply_user_mapping(dict(state["user_mapping"]))
        # ``replay_events`` is the pre-mirror checkpoint format.
        history = state.get("committed_events") or state.get("replay_events") or []
        self.begin_action_replay()
        for event in history:
            if isinstance(event, Mapping):
                self._replay_logged_action(event)
        self._restore_committed_events(state.get("committed_events"))

    def begin_action_replay(self) -> None:
        """Reset per-replay state before replaying logged events."""
        self._replay_id_map.clear()
        self._pending_replay_old_id = None
        if self.perform_operations and not self.reset_server_on_setup:
            _LOGGER.warning(
                "Mastodon action replay without reset_server_on_setup=true will duplicate "
                "content on the live server (the original run's toots/follows are still there)."
            )

    def _replay_logged_action(self, event: Mapping[str, Any]) -> None:
        """Remap and re-execute one committed action as its original user."""
        action = self._replay_event_to_action(str(event.get("label", "")), event.get("data") or {})
        if action is None:
            return
        agent = str(event.get("source_user", "") or "")
        lookup = self._action_lookup()
        with self.replaying(event.get("episode")):
            for tool_call in action.tool_calls:
                payload = dict(tool_call.arguments)
                descriptor = lookup.get(tool_call.name)
                if descriptor is not None and any(
                    param.name == RUNTIME_AGENT_PARAM for param in descriptor.parameters
                ):
                    payload[RUNTIME_AGENT_PARAM] = agent
                committed, message = self.invoke_action_detailed(tool_call.name, payload)
                if not committed:
                    raise RuntimeError(
                        f"Mastodon checkpoint replay of {tool_call.name} for {agent!r} "
                        f"did not commit: {message}"
                    )

    def _replay_event_to_action(  # noqa: C901, PLR0911, PLR0912 - one branch per label
        self, label: str, data: Mapping[str, Any]
    ) -> ActionOutput | None:
        """Map a committed Mastodon action event to a replayable action.

        Every state-changing label replays. References to server-assigned toot
        ids are remapped through ``_replay_id_map``; an unmapped reference is
        skipped. Reads and ``init_*`` setup rows (redone by setup on resume)
        return ``None``.
        """

        def call(name: str, **arguments: Any) -> ActionOutput:
            return ActionOutput.from_tool_calls([ToolCall(name, arguments)])

        if label in {"post", "post_status"}:
            text = data.get("post_text") or data.get("status") or data.get("text")
            if not text:
                raise ValueError(f"Mastodon post event missing text: {data}")
            arguments: dict[str, Any] = {"status": str(text)}
            if label == "post_status":
                for key in ("visibility", "spoiler_text"):
                    if data.get(key):
                        arguments[key] = str(data[key])
                if data.get("sensitive"):
                    arguments["sensitive"] = True
                if _is_real_id(data.get("in_reply_to_id")):
                    parent = self._lookup_new_id(data["in_reply_to_id"])
                    if parent is None:
                        return None
                    arguments["in_reply_to_id"] = parent
            old_id = data.get("toot_id") or data.get("post_id")
            self._pending_replay_old_id = str(old_id) if _is_real_id(old_id) else None
            return call("post_toot" if label == "post" else "post_status", **arguments)
        if label in {"follow", "unfollow", "block_user", "unblock_user", "unmute_account"}:
            target = data.get("target_user") or data.get("target") or data.get("user")
            if not target:
                raise ValueError(f"Mastodon {label} event missing target user: {data}")
            name = f"{label}_user" if label in {"follow", "unfollow"} else label
            return call(name, target_user=str(target))
        if label == "mute_account":
            return call(
                "mute_account",
                target_user=str(data["target_user"]),
                notifications=bool(data.get("notifications", False)),
                duration=int(data.get("duration") or 0),
            )
        if label == "send_direct_message":
            return call(
                "send_direct_message",
                target_user=str(data["target_user"]),
                message=str(data["message"]),
            )
        if label == "update_profile":
            return call("update_profile", bio=str(data.get("new_bio") or data.get("bio") or ""))
        if label in {"like", "like_toot", "boost", "boost_toot", "repost"}:
            new_id = self._remapped_toot_id(data)
            if new_id is None:
                return None
            return call("like_toot" if "like" in label else "boost_toot", toot_id=new_id)
        if label in {"reply", "reply_to_toot"}:
            text = data.get("post_text") or data.get("status") or data.get("text")
            # The parent being answered lives under reply_to.toot_id; data.toot_id
            # is the reply's *own* id (captured below for downstream references).
            reply_to = data.get("reply_to")
            parent_old = (
                reply_to.get("toot_id")
                if isinstance(reply_to, Mapping)
                else (data.get("in_reply_to_id") or data.get("reply_to_id"))
            )
            parent_new = self._lookup_new_id(parent_old)
            if parent_new is None or not text:
                return None
            own_old = data.get("toot_id")
            self._pending_replay_old_id = str(own_old) if _is_real_id(own_old) else None
            return call("reply_to_toot", in_reply_to_id=parent_new, status=str(text))
        if label == "delete_posts":
            if data.get("delete_all") or data.get("recent_count"):
                return call(
                    "delete_posts",
                    recent_count=int(data.get("recent_count") or 0),
                    delete_all=bool(data.get("delete_all")),
                )
            post_ids = [
                new_id
                for new_id in (self._lookup_new_id(pid) for pid in data.get("post_ids") or [])
                if new_id is not None
            ]
            return call("delete_posts", post_ids=post_ids) if post_ids else None
        return None

    def _remapped_toot_id(self, data: Mapping[str, Any]) -> str | None:
        """Return the new server id for a logged (old) toot id, or None to skip."""
        return self._lookup_new_id(
            data.get("toot_id") or data.get("post_id") or data.get("target_id")
        )

    def _lookup_new_id(self, old_id: Any) -> str | None:
        """Translate a logged (pre-resume) toot id to its new replay id, or None."""
        if not _is_real_id(old_id):
            return None
        new_id = self._replay_id_map.get(str(old_id))
        if new_id is None:
            _LOGGER.warning(
                "Mastodon replay: toot id %s referenced before it was re-created; skipping.",
                old_id,
            )
        return new_id

    def _record_replayed_post_id(self, new_toot_id: Any) -> None:
        """Map the pending old toot id to the new server id after a replayed post."""
        if self._pending_replay_old_id is not None and _is_real_id(new_toot_id):
            self._replay_id_map[self._pending_replay_old_id] = str(new_toot_id)
        self._pending_replay_old_id = None

    # ------------------------------------------------------------------ #
    # SocialBackendApp interface
    # ------------------------------------------------------------------ #

    def initialize(self, agent_names: list[str], **kwargs: Any) -> None:
        """Compatibility no-op; runtime initializers own Mastodon setup."""
        del agent_names, kwargs

    def setup_social_state(
        self,
        *,
        agent_names: list[str],
        sim_roles: dict[str, str] | None = None,
        graph_config: dict[str, Any] | None = None,
        following_graph: dict[str, list[str]] | None = None,
        agent_bios: dict[str, str] | None = None,
    ) -> None:
        """Map agents to accounts, then apply bios and the initializer's follows.

        Setup changes are logged as ``init_*`` rows: they are redone by setup on
        resume, so checkpoint replay skips them.
        """
        del sim_roles, graph_config
        following = dict(following_graph or {})
        self.set_user_mapping(
            {display_name: f"user{i + 1:04d}" for i, display_name in enumerate(agent_names)}
        )
        for display_name, bio in (agent_bios or {}).items():
            if bio:
                username = self._get_username(display_name)
                self._live(f"Error setting bio for @{username}", "update_bio", username, bio)
                self._log_action_event(display_name, "init_update_profile", {"new_bio": bio})
        for display_name, followees in following.items():
            for followee in followees:
                source, target = self._get_username(display_name), self._get_username(followee)
                if source != target:
                    self._live(f"Error following @{target}", "follow", source, target)
                    self._log_action_event(display_name, "init_follow", {"target_user": followee})

        follow_edges = sum(len(v) for v in following.values())
        self._last_initialization_stats = {
            "platform": "mastodon",
            "num_users": len(agent_names),
            "num_follow_edges": follow_edges,
        }
        self._print(
            f"Initialized {len(agent_names)} users on Mastodon ({follow_edges} follow edges)",
        )

    def get_timeline(self, user_name: str, limit: int = 10) -> list[dict]:
        """Fetch a user's server-provided home timeline (empty in dry-run mode).

        A failed read raises: an empty timeline would be indistinguishable from a
        legitimately empty feed.
        """
        username = self._get_username(user_name)
        if not self.perform_operations:
            return []
        return list(self._require_mastodon_ops().get_own_timeline(username, limit=limit) or [])

    # Timeline modes for consistency with Twitter/Reddit backends
    TIMELINE_MODES = {
        "follower_chronological": {
            "description": "Home feed from Mastodon server (always chronological, federated)",
            "note": "Mastodon's federated nature means timeline is server-determined",
        },
    }

    def get_timeline_mode(
        self,
        timeline_mode: str,
        user_name: str,
        limit: int = 10,
        recsys_type: str | None = None,
        **timeline_config,
    ) -> list[dict]:
        """Return the server's chronological feed (Mastodon has no algorithmic modes)."""
        del timeline_mode, recsys_type, timeline_config
        return self.get_timeline(user_name, limit)

    # Recommendation APIs are intentionally unsupported for Mastodon.
    def init_recsys(self, recsys_type: str = "") -> None:
        del recsys_type
        raise NotImplementedError(
            "Mastodon backend does not support recommendation algorithms. "
            "Use timeline_mode='follower_chronological'."
        )

    def update_recommendations(
        self,
        active_user_ids: list[int] | None = None,
        max_posts: int = 10,
        active_agent_names: Sequence[str] | None = None,
    ) -> None:
        del active_user_ids, max_posts, active_agent_names
        raise NotImplementedError("Mastodon backend does not support recommendation updates.")

    def get_recommendations(
        self,
        username: str,
        limit: int = 10,
        recsys_type: str | None = None,
    ) -> list[dict]:
        del username, limit, recsys_type
        raise NotImplementedError("Mastodon backend does not support recommendation retrieval.")

    def format_timeline_for_observation(self, timeline: list[dict]) -> str:
        """Format Mastodon timeline posts for LLM observation."""
        return self.print_and_return_timeline(timeline)

    def action_aliases(self) -> list[set[str]]:
        """Domain-verb <-> method-name synonyms (keep in sync with parse_and_resolve_action)."""
        return [
            {"post", "post_toot"},
            {"reply", "reply_to_toot"},
            {"like", "like_toot"},
            {"boost", "repost", "boost_toot"},
        ]

    def parse_and_resolve_action(self, user_name: str, action_data: dict) -> str | ActionResult:
        """Dispatch a parsed custom-mode action to the matching ``@app_action`` method."""
        action_type = action_data.get("action_type", "").lower().strip()
        target_id = str(action_data.get("target_id", "")).strip()
        content = action_data.get("content", "")
        if action_type in _TARGET_REQUIRED_ACTIONS and not target_id.isdigit():
            return record_invalid_action_target(action_type, target_id)

        # Verb -> the call it performs (synonyms share one entry).
        handlers: dict[str, Callable[[], str | ActionResult]] = {
            **dict.fromkeys(
                ("finished", "finish", "finish_action_episode"), self.finish_action_episode
            ),
            **dict.fromkeys(("post", "post_toot"), lambda: self.post_toot(user_name, content)),
            **dict.fromkeys(
                ("reply", "reply_to_toot"),
                lambda: self.reply_to_toot(
                    user_name, status=content, in_reply_to_id=int(target_id)
                ),
            ),
            **dict.fromkeys(("like", "like_toot"), lambda: self.like_toot(user_name, target_id)),
            **dict.fromkeys(
                ("boost", "repost", "boost_toot"), lambda: self.boost_toot(user_name, target_id)
            ),
        }
        handler = handlers.get(action_type)
        if handler is None:
            return f"Unknown action type: {action_type}"

        try:
            return handler()
        except Exception as e:
            if is_action_rejection(e):
                # A legitimate rejection (unknown user, refused request): the agent
                # sees the message, nothing is counted.
                self._print(f"Error resolving action {action_type}: {e}", color="red")
                return f"Error performing {action_type}: {e}"
            record_unexpected_action_error(action_type, e)
            raise

    # ------------------------------------------------------------------ #
    # User mapping management
    # ------------------------------------------------------------------ #

    def set_user_mapping(self, mapping: dict[str, str]) -> None:
        """Set the display-name -> account mapping (resetting the server if opted in)."""
        self._apply_user_mapping(mapping)
        self._print(f"Updated user mapping with {len(mapping)} entries", emoji="🔄")
        if self.perform_operations and self.reset_server_on_setup:
            mastodon_ops = self._require_mastodon_ops()
            mastodon_ops.check_env()
            mastodon_ops.clear_mastodon_server(len(set(self._user_mapping.values())))

    def _apply_user_mapping(self, mapping: Mapping[str, str]) -> None:
        """Expand ``mapping`` with each name's aliases.

        Two agents whose full or joined names collide would share one account,
        so that raises; a shared first name just becomes ambiguous (refused).
        """
        expanded: dict[str, str] = {}
        for display_name, username in mapping.items():
            for alias in _display_name_aliases(display_name)[:2]:  # full and joined names
                owner = expanded.setdefault(alias, username)
                if owner != username:
                    raise ValueError(
                        f"Agent names collide on {alias!r}: accounts {owner} and "
                        f"{username} would be indistinguishable."
                    )
        first_names: dict[str, set[str]] = {}
        for display_name, username in mapping.items():
            for alias in _display_name_aliases(display_name)[2:]:
                first_names.setdefault(alias, set()).add(username)
        ambiguous: set[str] = set()
        for alias, owners in first_names.items():
            if alias in expanded:  # someone's full name wins
                continue
            if len(owners) == 1:
                expanded[alias] = next(iter(owners))
            else:
                ambiguous.add(alias)
        self._user_mapping = expanded
        self._ambiguous_aliases = ambiguous

    def get_user_mapping(self) -> dict[str, str]:
        """Get the mapping of display names to usernames."""
        return self._user_mapping

    def _get_username(self, display_name: str) -> str:
        """Return the account for a display name (full, joined, or unique first name)."""
        for alias in _display_name_aliases(display_name):
            if alias in self._user_mapping:
                return self._user_mapping[alias]
            if alias in self._ambiguous_aliases:
                raise ValueError(
                    f"{display_name!r} is ambiguous: several participants share that name."
                )
        raise ValueError(f"No username found for display name: {display_name}")

    def ensure_account(self, display_name: str, bio: str = "") -> None:
        """Accept only names with a server account (``user_mapping``); none are created."""
        del bio
        self._get_username(display_name)

    def public_get_username(self, display_name: str) -> str:
        """Public interface to get the username."""
        return self._get_username(display_name)

    def _relation(self, source: str, target: str) -> dict[str, Any]:
        """Return the live relationship flags (empty in dry-run mode)."""
        return self._live(f"Error reading @{target}", "relationship", source, target) or {}

    def _media_paths(self, paths: list[str] | None) -> list[str] | None:
        """Resolve agent-supplied attachment names inside ``media_dir``, or reject them."""
        if not paths:
            return None
        if self.media_dir is None:
            raise ValueError("Media attachments are disabled for this run.")
        root = Path(self.media_dir).resolve()
        resolved = []
        for raw in paths:
            path = (root / str(raw)).resolve()
            if "://" in str(raw) or not path.is_relative_to(root) or not path.is_file():
                raise ValueError(f"Media {raw!r} is not a file in the media directory.")
            resolved.append(str(path))
        return resolved

    # ------------------------------------------------------------------ #
    # Profile and relationship actions
    # ------------------------------------------------------------------ #

    @app_action
    def update_profile(self, agent_name: str, bio: str) -> str:
        """Update the user's bio."""
        username = self._get_username(agent_name)
        self._live(f"Error updating profile for @{username}", "update_bio", username, bio)
        message = f'Profile updated successfully: "{bio}"'
        self._print(message, emoji="✅")
        self._log_action_event(str(agent_name), "update_profile", {"new_bio": bio})
        return message

    @app_action
    def read_profile(self, agent_name: str, target_user: str) -> str:
        """Read a user's profile on Mastodon social network."""
        current = self._get_username(agent_name)
        target = self._get_username(target_user)
        profile = self._live(f"Error reading profile of @{target}", "read_bio", current, target)
        display_name, bio = profile or ("Mock Name", "Mock Bio")
        self._log_action_event(
            str(agent_name), "read_profile", {"target_user": str(target_user), "bio": bio}
        )
        return f"Profile of {target_user} (@{target}):\n  Name: {display_name}\n  Bio: {bio}"

    def _relationship_action(
        self,
        agent_name: str,
        target_user: str,
        *,
        op: str,
        flag: str,
        want: bool,
        label: str,
        verb: str,
        done: str,
        **op_kwargs: Any,
    ) -> str | ActionResult:
        """Follow/unfollow/block/unblock/mute/unmute: one shape, one no-op rule.

        Acting on yourself, or setting a relationship that already holds (live
        mode reads it first), changes nothing and is not committed.
        """
        current = self._get_username(agent_name)
        target = self._get_username(target_user)
        if current == target:
            return ActionResult(f"{agent_name} cannot {verb} themselves.", committed=False)
        if self.perform_operations and bool(self._relation(current, target).get(flag)) == want:
            return ActionResult(
                f"{agent_name} (@{current}) already has that relationship with @{target}; "
                "nothing changed.",
                committed=False,
            )
        self._live(f"Error trying to {verb} @{target}", op, current, target, **op_kwargs)
        message = f"{agent_name} (@{current}) {done} {target_user} (@{target})"
        self._print(message, emoji="✅")
        data = {"target_user": str(target_user), **op_kwargs}
        self._log_action_event(str(agent_name), label, data)
        return message

    @app_action
    def follow_user(self, agent_name: str, target_user: str) -> str | ActionResult:
        """Follow a user on Mastodon social network."""
        return self._relationship_action(
            agent_name,
            target_user,
            op="follow",
            flag="following",
            want=True,
            label="follow",
            verb="follow",
            done="followed",
        )

    @app_action
    def unfollow_user(self, agent_name: str, target_user: str) -> str | ActionResult:
        """Unfollow a user."""
        return self._relationship_action(
            agent_name,
            target_user,
            op="unfollow",
            flag="following",
            want=False,
            label="unfollow",
            verb="unfollow",
            done="unfollowed",
        )

    @app_action
    def block_user(self, agent_name: str, target_user: str) -> str | ActionResult:
        """Block a user on the Mastodon social network."""
        return self._relationship_action(
            agent_name,
            target_user,
            op="block_user",
            flag="blocking",
            want=True,
            label="block_user",
            verb="block",
            done="blocked",
        )

    @app_action
    def unblock_user(self, agent_name: str, target_user: str) -> str | ActionResult:
        """Unblock a previously blocked user."""
        return self._relationship_action(
            agent_name,
            target_user,
            op="unblock_user",
            flag="blocking",
            want=False,
            label="unblock_user",
            verb="unblock",
            done="unblocked",
        )

    @app_action
    def mute_account(
        self,
        agent_name: str,
        target_user: str,
        notifications: bool = False,
        duration: int = 0,
    ) -> str | ActionResult:
        """Mute an account, optionally keeping notifications, for ``duration`` seconds (0 = indefinitely)."""
        return self._relationship_action(
            agent_name,
            target_user,
            op="mute_account",
            flag="muting",
            want=True,
            label="mute_account",
            verb="mute",
            done="muted",
            notifications=notifications,
            duration=duration,
        )

    @app_action
    def unmute_account(self, agent_name: str, target_user: str) -> str | ActionResult:
        """Unmute a previously muted account."""
        return self._relationship_action(
            agent_name,
            target_user,
            op="unmute_account",
            flag="muting",
            want=False,
            label="unmute_account",
            verb="unmute",
            done="unmuted",
        )

    # ------------------------------------------------------------------ #
    # Posting actions
    # ------------------------------------------------------------------ #

    def _post(self, agent_name: str, status: str, **kwargs: Any) -> Any:
        """Post a status live and return its id (None in dry-run mode)."""
        username = self._get_username(agent_name)
        posted = self._live(
            f"Error posting for @{username}",
            "post_status",
            login_user=username,
            status=status,
            **kwargs,
        )
        if self.perform_operations and not posted:
            raise ValueError(f"Error posting for @{username}: no status returned.")
        return posted["id"] if posted else None

    @app_action
    def post_status(
        self,
        agent_name: str,
        status: str,
        visibility: str | None = None,
        sensitive: bool = False,
        spoiler_text: str | None = None,
        in_reply_to_id: int | None = None,
        media_files: list[str] | None = None,
    ) -> str:
        """Post a status with visibility, content-warning, reply, and media controls.

        Args:
            agent_name (str): The display name of the user posting the status.
            status (str): The text content of the status update.
            visibility (str | None): Visibility level: 'public', 'unlisted', 'private', or 'direct'.
            sensitive (bool): Whether the post should be marked as sensitive content.
            spoiler_text (str | None): Content-warning text shown before the status.
            in_reply_to_id (int | None): The ``toot_id`` of the status this post replies to.
            media_files (list[str] | None): Names of files in the run's media directory to attach.
        """
        toot_id = self._post(
            agent_name,
            status,
            visibility=visibility,
            sensitive=sensitive,
            spoiler_text=spoiler_text,
            in_reply_to_id=in_reply_to_id,
            media_files=self._media_paths(media_files),
        )
        # Everything replay needs to re-create the same kind of post.
        options = {
            "visibility": visibility,
            "sensitive": sensitive,
            "spoiler_text": spoiler_text,
            "in_reply_to_id": in_reply_to_id,
        }
        data = {
            "toot_id": str(toot_id),
            "post_text": status,
            **{key: value for key, value in options.items() if value},
        }
        self._log_action_event(str(agent_name), "post_status", data)
        self._record_replayed_post_id(toot_id)
        return f"{agent_name} posted a status with Toot ID: {toot_id} --- {status}\n"

    @app_action
    def post_toot(
        self,
        agent_name: str,
        status: str,
        media_links: list[str] | None = None,
    ) -> str:
        """Post a new toot to the Mastodon-like social network.

        Args:
            agent_name (str): The username of the user posting the status.
            status (str): The text content of the status update.
            media_links (list[str] | None): Names of files in the run's media directory to attach.
        """
        toot_id = self._post(agent_name, status, media_files=self._media_paths(media_links))
        self._log_action_event(
            str(agent_name), "post", {"toot_id": str(toot_id), "post_text": status}
        )
        # During checkpoint replay, map the pre-resume toot id to this new server id
        # so subsequent like/boost/reply events can be retargeted (no-op otherwise).
        self._record_replayed_post_id(toot_id)
        return f"{agent_name} posted a toot with Toot ID: {toot_id} --- {status}\n"

    @app_action
    def reply_to_toot(self, agent_name: str, status: str, in_reply_to_id: int) -> str:
        """Reply to an existing toot.

        Args:
            agent_name (str): The username of the user posting the reply.
            status (str): The text content of the reply.
            in_reply_to_id (int): The `toot_id` of the status this post is replying to.
        """
        # A failed reply is rejected; it is never re-posted as a new root toot.
        toot_id = self._post(agent_name, status, in_reply_to_id=in_reply_to_id)
        self._log_action_event(
            str(agent_name),
            "reply",
            {
                "reply_to": {"toot_id": in_reply_to_id},
                "toot_id": "" if toot_id is None else toot_id,
                "post_text": status,
            },
        )
        # A reply is itself a new toot: record its old->new id so deeper
        # replies/likes that reference it can be remapped during replay.
        self._record_replayed_post_id(toot_id)
        return f"{agent_name} replied to a toot with toot id {in_reply_to_id} : {status}"

    @app_action
    def send_direct_message(self, agent_name: str, target_user: str, message: str) -> str:
        """Send a direct (private) message to another user."""
        target = self._get_username(target_user)
        self._post(agent_name, f"@{target} {message}", visibility="direct")
        self._log_action_event(
            str(agent_name),
            "send_direct_message",
            {"target_user": str(target_user), "message": message},
        )
        return f"{agent_name} sent a direct message to {target_user} (@{target})"

    @app_action
    def delete_posts(
        self,
        agent_name: str,
        post_ids: list[int] | None = None,
        recent_count: int = 0,
        delete_all: bool = False,
    ) -> str | ActionResult:
        """Delete a user's own posts (by id, recent count, or all)."""
        username = self._get_username(agent_name)
        if not (delete_all or recent_count or post_ids):
            return ActionResult(f"{agent_name} specified no posts to delete.", committed=False)
        try:
            deleted = self._live(
                f"Error deleting posts for @{username}",
                "delete_posts",
                username,
                post_ids=post_ids,
                recent_count=recent_count,
                delete_all=delete_all,
            )
            failed: list[int] = []
        except PartialDeletionError as exc:
            if not exc.deleted:
                raise ValueError(f"Error deleting posts for @{username}: {exc}") from exc
            # Deletions are irreversible: commit the ones that really happened.
            deleted, failed = exc.deleted, exc.failed
        if deleted is None:  # dry run: the request is recorded as if performed
            deleted = list(post_ids or [])
        elif not deleted:
            return ActionResult(
                f"{agent_name} (@{username}) had no posts to delete.", committed=False
            )
        data: dict[str, Any] = {
            "post_ids": [str(pid) for pid in deleted],
            "recent_count": recent_count,
            "delete_all": delete_all,
        }
        if failed:
            data["failed_post_ids"] = [str(pid) for pid in failed]
        self._log_action_event(str(agent_name), "delete_posts", data)
        if failed:
            return f"{agent_name} (@{username}) deleted {len(deleted)} post(s); {len(failed)} failed: {failed}."
        return f"{agent_name} (@{username}) deleted {len(deleted)} post(s)."

    # ------------------------------------------------------------------ #
    # Reading actions
    # ------------------------------------------------------------------ #

    def print_and_return_timeline(self, timeline: list[dict[str, Any]]) -> str:
        """Format a timeline as text (also printed for the console)."""
        output = []
        for post in timeline:
            output.extend(
                [
                    "----------------------------------------",
                    f"User: {post['account']['display_name']} (@{post['account']['username']})",
                    f"Content: {_clean_html(post['content'])}",
                    f"Toot ID: {post['id']}",
                    f"Favourites: {post['favourites_count']}, Reblogs: {post['reblogs_count']}",
                    "",
                ]
            )
        output.append("----------------------------------------")
        str_timeline = "\n".join(output)
        self._print(str_timeline)
        return str_timeline

    def _read_timeline(self, agent_name: str, label: str, op: str, *args: Any, **data: Any) -> str:
        """Fetch a timeline live, log the read, and return it as text."""
        timeline = self._live(f"Error fetching the timeline ({label})", op, *args) or []
        self._log_action_event(
            str(agent_name), label, {**data, "num_posts_retrieved": len(timeline)}
        )
        return self.print_and_return_timeline(timeline)

    @app_action
    def get_public_timeline(self, agent_name: str, limit: int) -> str:
        """Read the public Mastodon social network feed."""
        text = self._read_timeline(agent_name, "get_public_timeline", "get_public_timeline", limit)
        return f"{agent_name} viewed the Public Mastodon timeline:\n{text}"

    @app_action
    def get_own_timeline(self, agent_name: str, limit: int) -> str:
        """Read the Mastodon social network feed for the current user."""
        username = self._get_username(agent_name)
        text = self._read_timeline(
            agent_name, "get_own_timeline", "get_own_timeline", username, limit
        )
        return f"Own Mastodon Timeline:\n{text}"

    @app_action
    def get_user_timeline(self, agent_name: str, target_user: str, limit: int) -> str:
        """Read a specific user's timeline on the Mastodon social network."""
        current = self._get_username(agent_name)
        target = self._get_username(target_user)
        text = self._read_timeline(
            agent_name,
            "get_user_timeline",
            "get_user_timeline",
            current,
            target,
            limit,
            target_user=str(target_user),
        )
        return f"@{target}'s Mastodon Timeline (viewed by @{current}):\n{text}"

    def print_notifications(self, notifications: list[dict[str, Any]]) -> str:
        """Generate a string of important details of notifications, one per line."""
        if not notifications:
            return "No notifications to display."
        lines = []
        for notification in notifications:
            notif_type = notification["type"]
            created_at = notification["created_at"].strftime("%Y-%m-%d %H:%M:%S")
            account = notification["account"]
            line = (
                f"[{created_at}] {notif_type.capitalize()} from "
                f"{account['display_name']} (@{account['username']})"
            )
            if notif_type == "mention":
                content = _clean_html(notification.get("status", {}).get("content", ""))
                line += f" - Content: {content[:50]}"
            lines.append(line)
        return "\n".join(lines)

    @app_action
    def read_notifications(self, agent_name: str, clear: bool, limit: int) -> str:
        """Read Mastodon social network notifications."""
        username = self._get_username(agent_name)
        notifications = (
            self._live(
                f"Error reading notifications for @{username}",
                "read_notifications",
                username,
                clear=clear,
                limit=limit,
            )
            or []
        )
        self._log_action_event(
            str(agent_name),
            "read_notification",
            {"num_notifications_retrieved": len(notifications)},
        )
        return (
            f"Retrieved {len(notifications)} notifications for {agent_name}:\n"
            f"{self.print_notifications(notifications)}"
        )

    # ------------------------------------------------------------------ #
    # Reactions
    # ------------------------------------------------------------------ #

    def _react(self, agent_name: str, toot_id: str, *, kind: str) -> str | ActionResult:
        """Like or boost a toot; a repeat is a no-op, not a commit."""
        username = self._get_username(agent_name)
        verb = "liked" if kind == "like" else "boosted"
        if self._live(f"Error checking toot {toot_id}", f"{kind}_check", username, toot_id):
            return ActionResult(
                f"{agent_name} (@{username}) has previously {verb} post {toot_id}. "
                "Please conduct a different action!!",
                committed=False,
            )
        self._live(
            f"There was an error in {kind}ing toot {toot_id}", f"{kind}_toot", username, toot_id
        )
        self._log_action_event(str(agent_name), f"{kind}_toot", {"toot_id": str(toot_id)})
        return f"{agent_name} (@{username}) {verb} post {toot_id}"

    @app_action
    def like_toot(self, agent_name: str, toot_id: str) -> str | ActionResult:
        """Like (favorite) a toot."""
        return self._react(agent_name, toot_id, kind="like")

    @app_action
    def boost_toot(self, agent_name: str, toot_id: str) -> str | ActionResult:
        """Boost (reblog) a toot."""
        return self._react(agent_name, toot_id, kind="boost")


# endregion
