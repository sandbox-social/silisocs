"""Reddit-like social media app for simulation.

Wraps ``RedditLikePlatform`` (SQLite-backed engine) with the
``SocialBackendApp`` interface so it can be used as a drag-and-drop
replacement for the Mastodon app in the simulation.
"""

from __future__ import annotations

import dataclasses
import logging
import os
from collections.abc import Mapping
from typing import Any

from silisocs.environments.backends.base import ActionResult, VisualizerSpec, app_action
from silisocs.environments.backends.event_semantics import social_event_semantics
from silisocs.environments.backends.reddit_like.engine import RedditLikePlatform
from silisocs.environments.backends.social.app import CustomVerb, PlatformBackedSocialApp
from silisocs.environments.backends.sqlite_state import (
    restore_sqlite_database,
    snapshot_sqlite_database,
)
from silisocs.runtime.types import SYSTEM_ACTOR

_LOGGER = logging.getLogger(__name__)


def _vote_verb(action: str, target_type: str) -> CustomVerb:
    """Build a custom-mode vote on the TARGET ID post or comment."""
    return CustomVerb(
        action,
        lambda _content, target: {"target_id": target, "target_type": target_type},
        needs_target=True,
    )


# Target-taking custom-mode verbs; ``post`` depends on the default subreddit, so
# RedditLikeApp.custom_verbs adds it per instance.
_COMMENT = CustomVerb(
    "create_comment",
    lambda content, target: {"post_id": target, "content": content},
    needs_target=True,
)
_TARGETED_VERBS: Mapping[str, CustomVerb] = {
    # A reply is a comment on the target post.
    **dict.fromkeys(("comment", "reply"), _COMMENT),
    "upvote": _vote_verb("upvote", "post"),
    "downvote": _vote_verb("downvote", "post"),
    "upvote_comment": _vote_verb("upvote", "comment"),
    "downvote_comment": _vote_verb("downvote", "comment"),
}


def _subreddit_name(sub_cfg: Any) -> str:
    """Return a configured subreddit's canonical name, refusing to invent one.

    A mistyped key (``names:``) previously fell back to ``"general"``, quietly
    creating and subscribing everyone to the wrong community — a scenario that
    never runs what it declares. Config errors raise at setup.

    The ``r/`` prefix is stripped HERE, once, so every setup caller resolves the
    same canonical name. ``create_subreddit`` strips it internally but
    ``join_subreddit``/``get_subreddit_id`` do not, so a configured
    ``name: "r/politics"`` created ``politics`` and then failed to find it to
    subscribe anyone.
    """
    if not isinstance(sub_cfg, dict):
        name = str(sub_cfg).strip()
    else:
        name = str(sub_cfg.get("name", "")).strip()
    name = name.removeprefix("r/").strip()
    if not name:
        raise ValueError(
            "Each entry of env.graph_config.subreddits must declare a non-empty 'name'; "
            f"got {sub_cfg!r}."
        )
    return name


@dataclasses.dataclass
class RedditLikeApp(PlatformBackedSocialApp):
    """Reddit-like social media app.

    A forum-style platform where users create posts in subreddits, comment
    on posts (with threaded replies), and upvote/downvote content.
    Uses a local SQLite database as the backend.
    """

    action_logger: Any = None
    # Authoritative checkpoint state: full SQLite snapshot + user mapping.
    provides_checkpoint_state = True
    supports_checkpoint_branching = True
    # Setup and read rows this app logs (replay skips them).
    non_replayable_labels = frozenset(
        {
            "init_create_subreddit",
            "get_home_feed",
            "get_subreddit_feed",
            "get_post_comments",
            "get_trending",
            "do_nothing",
        }
    )
    # Self-described analysis semantics (custom-mode labels the decorators can't
    # see); decorator-declared tags on new actions merge in on top.
    event_semantics = social_event_semantics(
        roots={"post"},
        replies={"comment"},
        reactions={"upvote", "downvote"},
        follows=set(),
        negative={"downvote", "dislike_post", "report_post", "mute_user"},
        reads={"get_home_feed", "get_post_comments", "get_trending", "timeline_retrieval"},
        content_ids=("post_id",),
        response_ids=("comment_id",),
        parent_ids=("parent_id", "post_id"),
        reaction_target_id_fields=("target_id",),
        reaction_target_type_fields=("target_type",),
    )
    visualizer = VisualizerSpec(
        "REDDIT_LIKE_DB",
        "silisocs.environments.backends.reddit_like.visualizer.server",
        8001,
        app_factory=(
            "silisocs.environments.backends.reddit_like.visualizer.server:create_viewer_app"
        ),
    )
    app_description: str = "RedditLikeApp"
    db_path: str = "reddit_like.db"
    _platform: RedditLikePlatform = dataclasses.field(default=None, init=False, repr=False)  # type: ignore[assignment]
    _default_subreddit: str = dataclasses.field(default="general", init=False)

    def __post_init__(self) -> None:
        super().__init__()
        # Ensure the directory for the DB file exists (for output folder paths)
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self._platform = RedditLikePlatform(self.db_path, use_queue=True)

    # ------------------------------------------------------------------ #
    # SocialBackendApp required interface
    # ------------------------------------------------------------------ #

    def name(self) -> str:
        """Return the name of the app."""
        return "RedditLikeApp"

    def description(self) -> str:
        """Return a description of the app."""
        return self.app_description

    def initialize(self, agent_names: list[str], **kwargs: Any) -> None:
        """Compatibility no-op; runtime initializers own forum setup."""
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
        """Set up users, subreddits, and role-based memberships.

        Reddit uses **subreddit membership** instead of a follow graph.
        Configure subreddits and which roles subscribe to them via the
        GM initialize component graph config::

            env.gm.components.initialize.params.graph:
              subreddits:
                - name: general
                  description: General discussion
                  roles: all
                - name: politics
                  description: Political discussion
                  roles: [voter, candidate]
              default_subreddit: general

        """
        del following_graph
        sim_roles = dict(sim_roles or {})
        graph_config = dict(graph_config or {})
        agent_bios = dict(agent_bios or {})

        subreddit_configs = graph_config.get(
            "subreddits",
            [{"name": "general", "description": "General discussion", "roles": "all"}],
        )
        default_subreddit = graph_config.get("default_subreddit", "general")

        # Create subreddits.
        for sub_cfg in subreddit_configs:
            sub_name = _subreddit_name(sub_cfg)
            sub_desc = sub_cfg.get("description", "") if isinstance(sub_cfg, dict) else ""
            self._platform.create_subreddit(sub_name, sub_desc)
            self._log_action_event(
                SYSTEM_ACTOR,
                "init_create_subreddit",
                {
                    "subreddit": sub_name,
                    "description": sub_desc,
                },
            )

        self._create_accounts(agent_names, agent_bios)

        # Subscribe agents to subreddits based on role.
        sub_count = 0
        for raw_cfg in subreddit_configs:
            sub_cfg = (
                raw_cfg if isinstance(raw_cfg, dict) else {"name": str(raw_cfg), "roles": "all"}
            )
            sub_name = _subreddit_name(sub_cfg)
            allowed_roles = sub_cfg.get("roles", "all")
            if isinstance(allowed_roles, str) and allowed_roles != "all":
                # A single role name, not a substring pool ("" or "vote" must not match "voter").
                allowed_roles = [allowed_roles]

            for display_name in agent_names:
                agent_role = sim_roles.get(display_name, "")
                if allowed_roles == "all" or agent_role in allowed_roles:
                    username = self._get_username(display_name)
                    # Setup, not a turn: a failed subscription means the scenario
                    # runs with a subreddit nobody is in, so it fails loudly here
                    # rather than producing a silently empty world.
                    self._platform.join_subreddit(username, sub_name)
                    sub_count += 1

        self._default_subreddit = _subreddit_name(default_subreddit)
        self._log_social_setup(
            {
                "platform": "reddit_like",
                "num_users": len(agent_names),
                "num_subreddits": len(subreddit_configs),
                "num_subscriptions": sub_count,
            }
        )
        self._print(
            f"Initialized {len(agent_names)} users, "
            f"{len(subreddit_configs)} subreddits, {sub_count} subscriptions",
        )

    def get_timeline(self, user_name: str, limit: int = 10) -> list[dict]:
        """Fetch the home feed for a user (posts from joined subreddits).

        Args:
            user_name: Display name of the user.
            limit: Maximum number of posts.

        Returns
        -------
            List of post dicts from the platform engine.
        """
        username = self._get_username(user_name)
        # A failed read PROPAGATES: swallowing it here would turn a transient DB
        # error into a legitimately-empty feed, and get_home_feed would log a
        # committed ``num_posts_retrieved: 0`` row for a read that never happened.
        feed = self._platform.get_feed("home", username=username, limit=limit)
        return feed.get("posts", [])

    def format_timeline_for_observation(self, timeline: list[dict]) -> str:
        """Format timeline posts as a clean text block for the LLM.

        Args:
            timeline: List of post dicts.

        Returns
        -------
            Formatted string with one block per post.
        """
        result = ""
        for post in timeline:
            result += (
                f"\n\nSubreddit: r/{post.get('subreddit_name', '?')}\n"
                f"User: {post['username']}\n"
                f"Title: {post.get('title', '')}\n"
                f"Content: {post.get('content', '')}\n"
                f"Post ID: {post['id']}\n"
                f"Score: {post.get('upvotes', 0) - post.get('downvotes', 0)} "
                f"(↑{post.get('upvotes', 0)} ↓{post.get('downvotes', 0)}), "
                f"Comments: {post.get('comment_count', 0)}\n"
            )
        return result

    def custom_verbs(self) -> Mapping[str, CustomVerb]:
        """Return the custom-mode verbs: post, comment (reply), up/downvote (post or comment).

        A post goes to the scenario's default subreddit, its content serving as
        title and body.
        """
        post = CustomVerb(
            "create_reddit_post",
            lambda content, _target: {
                "subreddit": self._default_subreddit,
                "title": content[:100],
                "content": content,
            },
        )
        return {"post": post, **_TARGETED_VERBS}

    # ------------------------------------------------------------------ #
    # Lifecycle and checkpoint state
    # ------------------------------------------------------------------ #

    def shutdown(self) -> None:
        """Clean shutdown of the platform engine."""
        self._platform.shutdown()

    def get_state(self) -> dict[str, Any]:
        """Return serializable backend state for checkpoints."""
        return {
            "db_snapshot_b64": snapshot_sqlite_database(self.db_path),
            "user_mapping": dict(self._user_mapping),
            "default_subreddit": self._default_subreddit,
            "committed_events": self._committed_events_state(),
        }

    def set_state(self, state: dict[str, Any]) -> None:
        """Restore backend state from a checkpoint payload."""
        if not isinstance(state, Mapping):
            raise TypeError("RedditLikeApp checkpoint state must be a mapping.")
        snapshot = state.get("db_snapshot_b64")
        if not isinstance(snapshot, str) or not snapshot:
            raise ValueError("RedditLikeApp checkpoint state requires db_snapshot_b64.")
        self._close_platform_for_restore()
        restore_sqlite_database(self.db_path, snapshot)
        self._platform = RedditLikePlatform(self.db_path, use_queue=True)
        user_mapping = state.get("user_mapping", {})
        if not isinstance(user_mapping, Mapping):
            raise TypeError("RedditLikeApp checkpoint user_mapping must be a mapping.")
        self._user_mapping = {str(k): str(v) for k, v in user_mapping.items()}
        self._default_subreddit = str(state.get("default_subreddit") or "general")
        self._restore_committed_events(state.get("committed_events"))

    def _close_platform_for_restore(self) -> None:
        # Best-effort: the DB file is replaced right after this, so a failed close
        # must not abort the restore — but it must be visible, because a connection
        # left open is exactly what corrupts the replacement.
        try:
            local_conn = getattr(getattr(self._platform, "_local", None), "conn", None)
            if local_conn is not None:
                local_conn.close()
                self._platform._local.conn = None
        except Exception:
            _LOGGER.warning(
                "Failed to close the thread-local reddit_like connection before checkpoint "
                "restore of %s.",
                self.db_path,
                exc_info=True,
            )
        try:
            self._platform.shutdown()
        except Exception:
            _LOGGER.warning(
                "Failed to shut down the reddit_like platform before checkpoint restore of %s; "
                "open connections may interfere with the database replacement.",
                self.db_path,
                exc_info=True,
            )

    # ------------------------------------------------------------------ #
    # @app_action methods — Core actions
    # ------------------------------------------------------------------ #

    @app_action
    def create_reddit_post(self, agent_name: str, subreddit: str, title: str, content: str) -> str:
        """Create a new post in a subreddit.

        Args:
            agent_name: The full display name of the user posting.
            subreddit: The name of the subreddit to post in (e.g. "general").
            title: The title of the post.
            content: The body text content of the post.
        """
        actor_display_name = str(agent_name)
        username = self._get_username(agent_name)
        post_id = self._platform.create_post(
            username, subreddit, title, content, episode=self.current_episode()
        )
        result_msg = f'{actor_display_name} posted in r/{subreddit} (ID: {post_id}): "{title}"'
        self._print(result_msg, emoji="📝")
        self._log_action_event(
            source_user=actor_display_name,
            label="post",
            data={
                "post_id": str(post_id),
                "subreddit": subreddit,
                "title": title,
                "content": content,
            },
        )
        return result_msg

    @app_action
    def create_comment(
        self, agent_name: str, post_id: int, content: str, parent_id: int | None = None
    ) -> str:
        """Comment on a post or reply to an existing comment.

        Args:
            agent_name: The full display name of the user commenting.
            post_id: The ID of the post to comment on.
            content: The text content of the comment.
            parent_id: The ID of the parent comment if replying to a comment
                (omit for top-level comments on a post).
        """
        actor_display_name = str(agent_name)
        username = self._get_username(agent_name)
        comment_id = self._platform.create_comment(username, post_id, content, parent_id=parent_id)
        if parent_id:
            result_msg = f'{actor_display_name} replied to comment {parent_id} on post {post_id}: "{content}"'
        else:
            result_msg = f'{actor_display_name} commented on post {post_id}: "{content}"'
        self._print(result_msg, emoji="💬")
        self._log_action_event(
            source_user=actor_display_name,
            label="comment",
            data={
                "comment_id": str(comment_id),
                "post_id": str(post_id),
                "parent_id": str(parent_id) if parent_id else None,
                "content": content,
            },
        )
        return result_msg

    @app_action
    def upvote(self, agent_name: str, target_id: int, target_type: str) -> str | ActionResult:
        """Upvote a post or comment to increase its score.

        Args:
            agent_name: The full display name of the user voting.
            target_id: The ID of the post or comment to upvote.
            target_type: Either "post" or "comment".
        """
        actor_display_name = str(agent_name)
        username = self._get_username(agent_name)
        try:
            # Returns False for a re-affirming vote (already upvoted) — a no-op.
            committed = self._platform.vote(username, target_id, target_type, 1) is not False
            result_msg = (
                f"{actor_display_name} upvoted {target_type} {target_id}."
                if committed
                else f"{actor_display_name} had already upvoted {target_type} {target_id}."
            )
        except ValueError as e:
            result_msg = f"Error upvoting {target_type} {target_id}: {e}"
            committed = False
        self._print(result_msg, emoji="⬆️")
        # Committed state changes only: failures leave no row in the canonical
        # action log (replay/eval consume it as ground truth).
        if not committed:
            return ActionResult(result_msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="upvote",
            data={"target_id": str(target_id), "target_type": target_type},
        )
        return result_msg

    @app_action
    def downvote(self, agent_name: str, target_id: int, target_type: str) -> str | ActionResult:
        """Downvote a post or comment to decrease its score.

        Args:
            agent_name: The full display name of the user voting.
            target_id: The ID of the post or comment to downvote.
            target_type: Either "post" or "comment".
        """
        actor_display_name = str(agent_name)
        username = self._get_username(agent_name)
        try:
            # Returns False for a re-affirming vote (already downvoted) — a no-op.
            committed = self._platform.vote(username, target_id, target_type, -1) is not False
            result_msg = (
                f"{actor_display_name} downvoted {target_type} {target_id}."
                if committed
                else f"{actor_display_name} had already downvoted {target_type} {target_id}."
            )
        except ValueError as e:
            result_msg = f"Error downvoting {target_type} {target_id}: {e}"
            committed = False
        self._print(result_msg, emoji="⬇️")
        if not committed:
            return ActionResult(result_msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="downvote",
            data={"target_id": str(target_id), "target_type": target_type},
        )
        return result_msg

    @app_action
    def get_home_feed(self, agent_name: str, limit: int) -> str:
        """Read your home feed showing posts from subreddits you've joined.

        Args:
            agent_name: The full display name of the user reading the feed.
            limit: Maximum number of posts to retrieve.
        """
        actor_display_name = str(agent_name)
        timeline = self.get_timeline(agent_name, limit)
        str_timeline = self.format_timeline_for_observation(timeline)
        self._print(f"Retrieved {len(timeline)} posts for {actor_display_name}", emoji="📊")
        self._log_action_event(
            source_user=actor_display_name,
            label="get_home_feed",
            data={"num_posts_retrieved": len(timeline)},
        )
        return f"Reddit Home Feed for {actor_display_name}:\n{str_timeline}"

    @app_action
    def update_profile(self, agent_name: str, bio: str) -> str | ActionResult:
        """Update your profile bio.

        Args:
            agent_name: The full display name of the user updating their profile.
            bio: The new bio text for the profile.
        """
        actor_display_name = str(agent_name)
        username = self._get_username(agent_name)
        try:
            self._platform.update_profile(username, bio)
            msg = f'Profile updated for {actor_display_name}: "{bio}"'
            committed = True
        except ValueError as e:
            msg = f"Error updating profile: {e}"
            committed = False
        self._print(msg, emoji="✏️")
        if not committed:
            return ActionResult(msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="update_profile",
            data={"new_bio": bio},
        )
        return msg

    @app_action
    def view_profile(self, agent_name: str, target_user: str) -> str | ActionResult:
        """View a user's profile including their bio and stats.

        Args:
            agent_name: The full display name of the user viewing the profile.
            target_user: The full display name of the user whose profile to view.
        """
        target_user_full = str(target_user)
        tgt_username = self._get_username(target_user)
        try:
            profile = self._platform.view_profile(tgt_username)
            if profile:
                msg = (
                    f"Profile of {target_user_full} (@{tgt_username}):\n"
                    f"  Bio: {profile.get('bio', '')}\n"
                    f"  Karma: {profile.get('karma', 0)}\n"
                )
            else:
                self._print(f"Profile not found for {target_user_full}.", emoji="👤")
                return ActionResult(f"Profile not found for {target_user_full}.", committed=False)
        except ValueError as e:
            msg = f"Error viewing profile for {target_user_full}: {e}"
            self._print(msg, emoji="👤")
            return ActionResult(msg, committed=False)
        self._print(msg, emoji="👤")
        return msg

    @app_action
    def get_post_comments(
        self, agent_name: str, post_id: int, limit: int = 20
    ) -> str | ActionResult:
        """Read the comments on a specific post.

        Args:
            agent_name: The full display name of the user reading comments.
            post_id: The ID of the post to read comments for.
            limit: Maximum number of comments to retrieve.
        """
        actor_display_name = str(agent_name)
        try:
            comments = self._platform.get_post_comments(post_id, limit=limit, as_tree=False)
            if comments:
                msg = f"Comments on post {post_id}:\n"
                for c in comments:
                    cdict = c if isinstance(c, dict) else c.to_dict()
                    indent = "  " if cdict.get("parent_id") else ""
                    msg += (
                        f"{indent}Comment ID: {cdict['id']} | @{cdict['username']}: "
                        f"{cdict['content'][:100]}\n"
                        f"{indent}  Score: ↑{cdict.get('upvotes', 0)} ↓{cdict.get('downvotes', 0)}\n"
                    )
            else:
                msg = f"No comments on post {post_id}."
            committed = True
        except ValueError as e:
            msg = f"Error fetching comments for post {post_id}: {e}"
            committed = False
        self._print(msg, emoji="💬")
        if not committed:
            return ActionResult(msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="get_post_comments",
            data={"post_id": str(post_id)},
        )
        return msg

    @app_action
    def search_subreddits(self, agent_name: str, query: str, limit: int = 20) -> str | ActionResult:
        """Search for subreddits by name or description.

        Args:
            agent_name: The full display name of the user searching.
            query: The search text to look for.
            limit: Maximum number of results to return.
        """
        try:
            results = self._platform.search_subreddits(query, limit=limit)
            if results:
                msg = f"Subreddit search results for '{query}':\n"
                for sub in results:
                    msg += f"  r/{sub['name']}: {sub.get('description', '')}\n"
            else:
                msg = f"No subreddits found matching '{query}'."
        except ValueError as e:
            msg = f"Error searching subreddits: {e}"
            self._print(msg, emoji="🔍")
            return ActionResult(msg, committed=False)
        self._print(msg, emoji="🔍")
        return msg

    # ================================================================ #
    # Extended social actions
    # ================================================================ #

    @app_action
    def unlike_post(self, agent_name: str, post_id: int) -> str | ActionResult:
        """Remove an upvote from a post.

        Args:
            agent_name: The full display name of the user removing the upvote.
            post_id: The ID of the post to unlike.
        """
        actor_display_name = str(agent_name)
        username = self._get_username(agent_name)
        result = self._platform.unlike_post(username, post_id)
        msg = f"{actor_display_name} {'removed upvote from' if result else 'could not remove upvote from'} post {post_id}."
        self._print(msg, emoji="🚫⬆️")
        if not result:
            return ActionResult(msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="unlike_post",
            data={"post_id": str(post_id)},
        )
        return msg

    @app_action
    def dislike_post(self, agent_name: str, post_id: int) -> str | ActionResult:
        """Downvote a post (negative reaction).

        Args:
            agent_name: The full display name of the user downvoting.
            post_id: The ID of the post to downvote.
        """
        actor_display_name = str(agent_name)
        username = self._get_username(agent_name)
        result = self._platform.dislike_post(username, post_id)
        msg = f"{actor_display_name} {'downvoted' if result else 'could not downvote'} post {post_id}."
        self._print(msg, emoji="⬇️")
        if not result:
            return ActionResult(msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="dislike_post",
            data={"post_id": str(post_id)},
        )
        return msg

    @app_action
    def undo_dislike_post(self, agent_name: str, post_id: int) -> str | ActionResult:
        """Remove a downvote from a post.

        Args:
            agent_name: The full display name of the user removing the downvote.
            post_id: The ID of the post to undo downvote for.
        """
        actor_display_name = str(agent_name)
        username = self._get_username(agent_name)
        result = self._platform.undo_dislike_post(username, post_id)
        msg = f"{actor_display_name} {'removed downvote from' if result else 'could not remove downvote from'} post {post_id}."
        self._print(msg, emoji="🆗")
        if not result:
            return ActionResult(msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="undo_dislike_post",
            data={"post_id": str(post_id)},
        )
        return msg

    @app_action
    def mute_user(self, agent_name: str, target_user: str) -> str | ActionResult:
        """Mute another user to hide their posts.

        Args:
            agent_name: The full display name of the user doing the muting.
            target_user: The full display name of the user to mute.
        """
        actor_display_name = str(agent_name)
        target_user_full = str(target_user)
        src_username = self._get_username(agent_name)
        tgt_username = self._get_username(target_user)
        result = self._platform.mute_user(src_username, tgt_username)
        msg = f"{actor_display_name} {'muted' if result else 'could not mute'} {target_user_full}."
        self._print(msg, emoji="🔇")
        if not result:
            return ActionResult(msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="mute_user",
            data={"target_user": target_user_full},
        )
        return msg

    @app_action
    def unmute_user(self, agent_name: str, target_user: str) -> str | ActionResult:
        """Unmute a user.

        Args:
            agent_name: The full display name of the user doing the unmuting.
            target_user: The full display name of the user to unmute.
        """
        actor_display_name = str(agent_name)
        target_user_full = str(target_user)
        src_username = self._get_username(agent_name)
        tgt_username = self._get_username(target_user)
        result = self._platform.unmute_user(src_username, tgt_username)
        msg = f"{actor_display_name} {'unmuted' if result else 'could not unmute'} {target_user_full}."
        self._print(msg, emoji="🔊")
        if not result:
            return ActionResult(msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="unmute_user",
            data={"target_user": target_user_full},
        )
        return msg

    @app_action
    def report_post(
        self, agent_name: str, post_id: int, reason: str = "Inappropriate content"
    ) -> str | ActionResult:
        """Report a post for moderation.

        Args:
            agent_name: The full display name of the user reporting.
            post_id: The ID of the post to report.
            reason: The reason for reporting.
        """
        actor_display_name = str(agent_name)
        username = self._get_username(agent_name)
        result = self._platform.report_post(username, post_id, reason)
        msg = f"{actor_display_name} {'reported' if result else 'could not report'} post {post_id} ({reason})."
        self._print(msg, emoji="⚠️")
        if not result:
            return ActionResult(msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="report_post",
            data={"post_id": str(post_id), "reason": reason},
        )
        return msg

    @app_action
    def get_trending_posts(
        self, agent_name: str, limit: int = 10, days: int = 7
    ) -> str | ActionResult:
        """Get trending posts from the last N days.

        Args:
            agent_name: The full display name of the user requesting trends.
            limit: Maximum number of posts to return.
            days: Number of days to consider for trending.
        """
        actor_display_name = str(agent_name)
        try:
            results = self._platform.get_trending_posts(limit=limit, days=days)
            if results:
                msg = f"Trending posts (last {days} days):\n"
                for post in results:
                    engagement = post.get("engagement_score", 0)
                    msg += (
                        f"  ID:{post['id']} | @{post['username']}: "
                        f"{post['title'][:60]} (engagement: {engagement:.1f})\n"
                    )
            else:
                msg = "No trending posts found."
            committed = True
        except ValueError as e:
            msg = f"Error getting trending posts: {e}"
            committed = False
        self._print(msg, emoji="🔥")
        if not committed:
            return ActionResult(msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="get_trending",
            data={"limit": limit, "days": days},
        )
        return msg

    @app_action
    def do_nothing(self, agent_name: str) -> str:
        """Take no action (used as a baseline or filler action).

        Args:
            agent_name: The full display name of the user.
        """
        actor_display_name = str(agent_name)
        msg = f"{actor_display_name} did nothing."
        self._log_action_event(
            source_user=actor_display_name,
            label="do_nothing",
            data={},
        )
        return msg

    # ------------------------------------------------------------------ #
    # @app_action methods — Subreddit management
    # ------------------------------------------------------------------ #

    @app_action
    def create_subreddit(
        self, agent_name: str, subreddit_name: str, description: str
    ) -> str | ActionResult:
        """Create a new subreddit.

        Args:
            agent_name: The full display name of the user creating the subreddit.
            subreddit_name: The name for the new subreddit.
            description: A description of the subreddit's purpose and topic.
        """
        actor_display_name = str(agent_name)
        try:
            sub_id = self._platform.create_subreddit(subreddit_name, description)
            committed = sub_id is not False
            msg = (
                f"{actor_display_name} created subreddit r/{subreddit_name} (ID: {sub_id})."
                if committed
                else f"Subreddit r/{subreddit_name} already exists."
            )
        except ValueError as e:
            msg = f"Error creating subreddit: {e}"
            committed = False
        self._print(msg, emoji="🏠")
        if not committed:
            return ActionResult(msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="create_subreddit",
            data={"subreddit_name": subreddit_name, "description": description},
        )
        return msg

    @app_action
    def join_subreddit(self, agent_name: str, subreddit_name: str) -> str | ActionResult:
        """Join a subreddit to see its posts in your home feed.

        Args:
            agent_name: The full display name of the user joining.
            subreddit_name: The name of the subreddit to join.
        """
        actor_display_name = str(agent_name)
        username = self._get_username(agent_name)
        try:
            committed = self._platform.join_subreddit(username, subreddit_name)
            msg = (
                f"{actor_display_name} joined r/{subreddit_name}."
                if committed
                else f"{actor_display_name} is already a member of r/{subreddit_name}."
            )
        except ValueError as e:
            msg = f"Error joining subreddit: {e}"
            committed = False
        self._print(msg, emoji="📌")
        if not committed:
            return ActionResult(msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="join_subreddit",
            data={"subreddit_name": subreddit_name},
        )
        return msg

    @app_action
    def leave_subreddit(self, agent_name: str, subreddit_name: str) -> str | ActionResult:
        """Leave a subreddit to stop seeing its posts.

        Args:
            agent_name: The full display name of the user leaving.
            subreddit_name: The name of the subreddit to leave.
        """
        actor_display_name = str(agent_name)
        username = self._get_username(agent_name)
        try:
            committed = self._platform.leave_subreddit(username, subreddit_name)
            msg = (
                f"{actor_display_name} left r/{subreddit_name}."
                if committed
                else f"{actor_display_name} is not a member of r/{subreddit_name}."
            )
        except ValueError as e:
            msg = f"Error leaving subreddit: {e}"
            committed = False
        self._print(msg, emoji="🚪")
        if not committed:
            return ActionResult(msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="leave_subreddit",
            data={"subreddit_name": subreddit_name},
        )
        return msg

    @app_action
    def get_subreddit_feed(
        self, agent_name: str, subreddit_name: str, limit: int
    ) -> str | ActionResult:
        """Read the feed for a specific subreddit.

        Args:
            agent_name: The full display name of the user browsing.
            subreddit_name: The name of the subreddit to browse.
            limit: Maximum number of posts to retrieve.
        """
        actor_display_name = str(agent_name)
        try:
            feed = self._platform.get_subreddit_feed(subreddit_name, limit=limit)
            posts = feed.get("posts", [])
            str_feed = self.format_timeline_for_observation(posts)
            msg = f"r/{subreddit_name} Feed for {actor_display_name}:\n{str_feed}"
            committed = True
        except ValueError as e:
            msg = f"Error fetching subreddit feed: {e}"
            committed = False
        self._print(msg, emoji="📰")
        if not committed:
            return ActionResult(msg, committed=False)
        self._log_action_event(
            source_user=actor_display_name,
            label="get_subreddit_feed",
            data={"subreddit_name": subreddit_name},
        )
        return msg
