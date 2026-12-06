"""The social backend tier: :class:`SocialBackendApp` and :class:`PlatformBackedSocialApp`.

Timelines, accounts, recommenders and the custom-mode verbs (``ACTION TYPE: like``)
live here, on top of the domain-neutral :class:`~silisocs.environments.backends.base.BackendApp`.
"""

import dataclasses
import inspect
import logging
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any, ClassVar

from silisocs.environments.backends.base import ActionResult, BackendApp
from silisocs.environments.backends.social.identity import username_for, username_mapping
from silisocs.environments.backends.social.network import generate_follow_network
from silisocs.environments.backends.social.sqlite_engine import SqliteSocialEngineBase
from silisocs.environments.backends.sqlite_state import (
    SQLITE_SNAPSHOT_KEY,
    restore_sqlite_database,
    snapshot_sqlite_database,
)
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from silisocs.runtime.types import RUNTIME_AGENT_PARAM, SYSTEM_ACTOR, ToolCall

_LOGGER = logging.getLogger(__name__)


def record_invalid_action_target(action_type: str, target_id: Any) -> str:
    """Count an unparseable target id and return the agent-facing rejection message.

    Used by the custom-mode dispatcher (``SocialBackendApp.parse_and_resolve_action``)
    so a non-numeric TARGET ID is counted as ``action_invalid_targets`` rather than
    surfacing as an argument-coercion failure disguised as a backend error.
    """
    SimMetricsCollector.get().increment_counter("action_invalid_targets")
    _LOGGER.warning(
        "Action '%s' has invalid TARGET ID %r (numeric id required).", action_type, target_id
    )
    return (
        f"Could not perform '{action_type}': TARGET ID {target_id!r} is not a valid "
        "numeric id. Use an id from the timeline."
    )


# Custom-mode ACTION TYPE tokens that end the agent's turn.
_FINISH_VERBS = frozenset({"finished", "finish", "finish_action_episode"})


@dataclasses.dataclass(frozen=True)
class CustomVerb:
    """One custom-mode verb (``ACTION TYPE: like``): the action it performs.

    ``arguments(content, target)`` turns the parsed CONTENT and TARGET ID into
    the keyword arguments of ``action`` (the actor argument is injected for you,
    and text values are coerced to the action's declared parameter types). A
    ``needs_target`` verb is dispatched only with a numeric TARGET ID.
    """

    action: str
    arguments: Callable[[str, str], Mapping[str, Any]]
    needs_target: bool = False


class SocialBackendApp(BackendApp):
    """Backend capability interface for timeline and recommendation components.

    Backends that use timeline observation, social state setup, parsed social
    actions, or recommendation update components implement this interface on
    top of the domain-neutral :class:`BackendApp`.

    Every timeline/recommendation capability raises (or reports "none") until
    the concrete backend implements it, so each backend owns its timeline and
    recommendation behavior outright (mastodon implements them against a live
    server). Custom mode is declarative: a backend lists its verbs in
    :meth:`custom_verbs` and inherits the dispatcher. Backends built on a local
    SQLite platform engine can opt into the shared plumbing in
    :class:`PlatformBackedSocialApp` instead of re-writing it (twitter_like,
    reddit_like).
    """

    # ``initialize`` is the setup summary (setup redoes it on resume); the recsys
    # rows are diagnostics older runs logged before they left the action log.
    non_replayable_labels: ClassVar[frozenset[str]] = frozenset(
        {
            "initialize",
            "recsys_update_attempt",
            "recsys_update_skipped",
            "recsys_update_complete",
            "recsys_update_error",
            "recsys_reinit_after_restore",
        }
    )

    def _get_username(self, display_name: str) -> str:
        """Map an agent display name to this backend's platform username."""
        del display_name
        raise NotImplementedError(f"{type(self).__name__} does not map agent names to users.")

    def _log_social_setup(self, summary: Mapping[str, Any]) -> None:
        """Log ``setup_social_state``'s summary as the one ``initialize`` row (call it last)."""
        self._log_action_event(SYSTEM_ACTOR, "initialize", dict(summary))

    def ensure_account(self, display_name: str, bio: str = "") -> None:
        """Make sure ``display_name`` has an account to act from (an ``inject_post`` author).

        The default accepts only names the backend already maps to an account
        (:meth:`_get_username`) and refuses the rest: a backend whose accounts
        live elsewhere (a live server) cannot create one. Backends that can
        create accounts override it (:class:`PlatformBackedSocialApp` does).
        """
        del bio
        try:
            self._get_username(display_name)
        except (ValueError, NotImplementedError) as exc:  # unknown name / no name mapping
            raise ValueError(
                f"{type(self).__name__} cannot create accounts, and {display_name!r} has none "
                f"({exc})."
            ) from exc

    # ------------------------------------------------------------------ #
    # Custom mode (ACTION TYPE / TARGET ID / CONTENT)
    # ------------------------------------------------------------------ #

    def custom_verbs(self) -> Mapping[str, CustomVerb]:
        """Return the custom-mode verbs this backend understands, keyed by lowercase verb.

        Synonyms map to the same :class:`CustomVerb`. A verb is also reachable by
        its action's own name (or a configured alias of it). The default declares
        none: the backend has no custom mode.
        """
        return {}

    def _custom_verb(self, token: str) -> CustomVerb | None:
        """Find the verb a token names: a declared verb, else the verb of that action."""
        verbs = self.custom_verbs()
        key = str(token).strip().lower()
        verb = verbs.get(key)
        if verb is None:
            action = self.canonical_action_name(key)
            verb = next((v for v in verbs.values() if action and v.action == action), None)
        return verb

    def verb_needs_target(self, verb: str) -> bool:
        """Whether a custom-mode verb requires a numeric TARGET ID."""
        found = self._custom_verb(verb)
        return found is not None and found.needs_target

    def action_aliases(self) -> list[set[str]]:
        """Group true synonyms: the verbs declared with the SAME :class:`CustomVerb`.

        The action's own name joins a group only when that verb is the one way to
        reach it: reddit's ``upvote`` and ``upvote_comment`` both perform action
        ``upvote``, but a filter excluding one must not block the other.
        """
        groups: dict[int, tuple[CustomVerb, set[str]]] = {}
        for name, verb in self.custom_verbs().items():
            groups.setdefault(id(verb), (verb, set()))[1].add(name)
        per_action: dict[str, int] = {}
        for verb, _ in groups.values():
            per_action[verb.action] = per_action.get(verb.action, 0) + 1
        return [
            names | {verb.action} if per_action[verb.action] == 1 else names
            for verb, names in groups.values()
        ]

    def parse_and_resolve_action(self, user_name: str, action_data: dict) -> str | ActionResult:
        """Dispatch a parsed custom-mode action through the declared :meth:`custom_verbs`.

        ``action_data`` carries ``action_type``, ``target_id`` and ``content``.
        The call goes through :meth:`invoke_action_detailed`, so action filters,
        the state lock, rejection handling, error counting and committed-event
        logging are the same as for every other action path.
        """
        token = str(action_data.get("action_type", "")).strip().lower()
        if token in _FINISH_VERBS:
            return self.finish_action_episode()
        verb = self._custom_verb(token)
        if verb is None:
            return ActionResult(f"Unknown action type: {token}", committed=False)
        if self.canonical_action_name(verb.action) is None:  # the backend's filters exclude it
            return ActionResult(f"'{token}' is not enabled on this platform.", committed=False)
        target = str(action_data.get("target_id", "") or "").strip()
        if verb.needs_target and not target.isdecimal():
            return ActionResult(record_invalid_action_target(token, target), committed=False)
        payload = dict(verb.arguments(str(action_data.get("content", "") or ""), target))
        if self.action_accepts_param(verb.action, RUNTIME_AGENT_PARAM):
            payload[RUNTIME_AGENT_PARAM] = str(user_name)
        committed, message = self.invoke_action_detailed(verb.action, payload)
        return ActionResult(message, committed=committed)

    def post_action(self, author: str, text: str, **arguments: Any) -> ToolCall:
        """Return the call that publishes ``text`` as a new post (seed posts, ``inject_post``).

        Built from the ``post`` custom verb, with ``arguments`` merged over the
        verb's own. The actor argument is left out: resolve injects it for
        ``author``. Override when a post needs more than the verb provides.
        """
        del author
        verb = self.custom_verbs().get("post")
        if verb is None:
            raise NotImplementedError(
                f"{type(self).__name__} declares no 'post' custom verb, so it cannot turn "
                "text into a post; declare one in custom_verbs() or override post_action()."
            )
        return ToolCall(verb.action, {**verb.arguments(text, ""), **arguments})

    # ------------------------------------------------------------------ #
    # Timelines and recommendations
    # ------------------------------------------------------------------ #

    def supported_recsys_types(self) -> frozenset[str]:
        """Return the recommender types :meth:`init_recsys` accepts (default: none)."""
        return frozenset()

    def supported_timeline_modes(self) -> frozenset[str] | None:
        """Return the modes :meth:`get_timeline_mode` accepts (default ``None``: undeclared).

        ``None`` leaves the mode unchecked (a backend ignoring it, like Mastodon's).
        """
        return None

    def init_recsys(self, recsys_type: str, **options: Any) -> None:
        """Start computing recommender ``recsys_type`` with backend-specific ``options``."""
        del options
        raise NotImplementedError(
            f"{type(self).__name__} has no recommender, so recsys_type {recsys_type!r} "
            "cannot be initialized."
        )

    def recsys_active_types(self) -> set[str]:
        """Return recsys algorithm types currently live on the backend.

        The recommendation-update component reconciles configured types against
        this set, so a backend whose in-memory recsys engine was rebuilt empty on
        checkpoint restore reports an empty set and triggers a lazy re-init. The
        default has no live recsys state.
        """
        return set()

    def update_recommendations(
        self,
        max_posts: int = 10,
        active_agent_names: Sequence[str] | None = None,
    ) -> None:
        """Recompute recommendations for the named agents (``None``: everyone)."""
        del max_posts, active_agent_names
        raise NotImplementedError(f"{type(self).__name__} does not implement recommendations.")

    def setup_social_state(
        self,
        *,
        agent_names: list[str],
        sim_roles: dict[str, str] | None = None,
        graph_config: dict[str, Any] | None = None,
        following_graph: dict[str, list[str]] | None = None,
        agent_bios: dict[str, str] | None = None,
    ) -> None:
        """Set up social users and relationships for this backend."""
        del agent_names, sim_roles, graph_config, following_graph, agent_bios
        raise NotImplementedError(f"{type(self).__name__} does not implement social state setup.")

    def initialize(self, agent_names: list[str], **kwargs: Any) -> None:
        """Accounts for every agent, in the default follow network (``app_initialize``).

        The ``social_media`` initializer is the configurable one (graph, roles, bios).
        """
        names, sim_roles = list(agent_names), dict(kwargs.get("sim_roles") or {})
        self.setup_social_state(
            agent_names=names,
            sim_roles=sim_roles,
            following_graph=generate_follow_network(names, sim_roles, {}),
        )

    def observe(
        self,
        actor_name: str,
        *,
        step: int | None = None,
        flow_tag: str = "default",
        limit: int = 10,
    ) -> str:
        """The actor's follower-chronological timeline (``app_observation``).

        ``timeline_every_turn`` is the configurable one (timeline modes, recommenders,
        exposure logging).
        """
        del step, flow_tag
        timeline = self.get_timeline_mode("follower_chronological", actor_name, limit)
        return self.format_timeline_for_observation(timeline)

    def get_timeline(self, user_name: str, limit: int = 10) -> list[dict]:
        """Return raw timeline data for a user."""
        del user_name, limit
        raise NotImplementedError(f"{type(self).__name__} does not implement timelines.")

    def get_timeline_mode(
        self,
        timeline_mode: str,
        user_name: str,
        limit: int = 10,
        recsys_type: str | None = None,
        **timeline_config: dict,
    ) -> list[dict]:
        """Fetch timeline using a configured timeline mode.

        Args:
            timeline_mode: Timeline mode (follower_chronological, pure_recsys,
                hybrid_recsys_follower, etc.)
            user_name: Display name of the user.
            limit: Maximum number of posts.
            recsys_type: Optional recommendation algorithm override.
            **timeline_config: Mode-specific config (e.g., recsys_ratio).

        Returns
        -------
            List of post dicts for the timeline.
        """
        del timeline_mode, user_name, limit, recsys_type, timeline_config
        raise NotImplementedError(f"{type(self).__name__} does not implement timeline modes.")

    def format_timeline_for_observation(self, timeline: list[dict]) -> str:
        """Convert raw timeline data into text for an agent observation."""
        del timeline
        raise NotImplementedError(f"{type(self).__name__} does not format social timelines.")


# Serializes the lazy first open of any platform engine (rare, and never contended).
_PLATFORM_OPEN_LOCK = threading.Lock()


class PlatformBackedSocialApp(SocialBackendApp):
    """Shared :class:`SocialBackendApp` plumbing for local SQLite platform engines.

    Opt-in base for backends whose social state lives in a local platform
    engine (``self._platform``, a :class:`SqliteSocialEngineBase` subclass
    named by :attr:`platform_class`, over the database at ``db_path``). It owns
    the engine's lifecycle — construction (creating the database directory),
    ``shutdown``, and an authoritative checkpoint (the database snapshot plus
    the account mapping) — and the social plumbing around ``_platform`` calls:
    platform accounts (display name -> username), the timeline-mode fetch,
    recommender setup and refresh, and the recsys liveness probe. A subclass
    declares ``platform_class`` and ``db_path`` and checkpoints any extra
    attribute of its own through :meth:`_extra_state` / :meth:`_apply_extra_state`.
    The engine opens lazily, on first use of ``self._platform``, so a subclass may
    set ``db_path`` before or after calling ``super().__init__()``.
    Backends with their own social substrate (mastodon's live server) subclass
    :class:`SocialBackendApp` directly.

    Works for plain subclasses (``__init__``) and dataclass subclasses alike (the
    generated ``__init__`` runs the inherited ``__post_init__``).
    """

    # The SQLite database snapshot + account mapping are the whole world, and
    # restoring them into the run's own database is independent of any other run.
    provides_checkpoint_state = True
    supports_checkpoint_branching = True
    # The engine class built over ``db_path`` (``platform_class(db_path, use_queue=True)``).
    # None: the subclass assigns ``self._platform`` itself and owns its checkpoint.
    platform_class: ClassVar[type[SqliteSocialEngineBase] | None] = None
    # Path of the SQLite database the engine writes (a dataclass field on the built-ins).
    db_path: str = ""
    # The opened platform engine (see the ``_platform`` property).
    _platform_engine: Any = None
    # Account setup, timeline reads and recommender refreshes logged below
    # (``timeline_retrieval_error``: older runs).
    non_replayable_labels: ClassVar[frozenset[str]] = frozenset(
        {
            "init_create_user",
            "timeline_retrieval",
            "timeline_retrieval_error",
            "recsys_init",
            "recsys_update",
        }
    )

    def __init__(self) -> None:
        super().__init__()
        # Display name -> platform username; checkpointed with the database.
        self._user_mapping: dict[str, str] = {}

    def __post_init__(self) -> None:
        """Run the base constructor for dataclass subclasses."""
        PlatformBackedSocialApp.__init__(self)

    # ------------------------------------------------------------------ #
    # Platform lifecycle and checkpoint state
    # ------------------------------------------------------------------ #

    @property
    def _platform(self) -> Any:
        """The platform engine backing the shared implementations below.

        Opened on first access over ``db_path`` (so ``db_path`` may be assigned after
        ``super().__init__()``); a subclass without ``platform_class`` assigns it.
        """
        engine = self._platform_engine
        if engine is None and self.platform_class is not None:
            with _PLATFORM_OPEN_LOCK:
                engine = self._platform_engine
                if engine is None:
                    engine = self._platform_engine = self._open_platform()
        return engine

    @_platform.setter
    def _platform(self, engine: Any) -> None:
        self._platform_engine = engine

    def _open_platform(self) -> SqliteSocialEngineBase:
        """Build ``platform_class`` over ``db_path``, creating its directory first."""
        if self.platform_class is None:
            raise TypeError(f"{type(self).__name__} declares no platform_class to open.")
        if not self.db_path:
            raise ValueError(
                f"{type(self).__name__} declares platform_class but no db_path: set "
                "self.db_path (or the db_path field) to the SQLite database to open."
            )
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        return self.platform_class(self.db_path, use_queue=True)

    def shutdown(self) -> None:
        """Shut the platform engine down (its writer thread and connections); idempotent.

        Never opens an engine that was not used.
        """
        if self._platform_engine is not None:
            self._platform_engine.shutdown()

    def _extra_state(self) -> dict[str, Any]:
        """Return subclass state checkpointed beside the database (default: none)."""
        return {}

    def _apply_extra_state(self, state: Mapping[str, Any]) -> None:
        """Restore what :meth:`_extra_state` saved, from the whole checkpoint payload."""
        del state

    def get_state(self) -> dict[str, Any]:
        """Return the database snapshot, the account mapping and :meth:`_extra_state`."""
        if self.platform_class is None:
            raise NotImplementedError(
                f"{type(self).__name__} declares no platform_class, so the inherited SQLite "
                "checkpoint does not apply: declare platform_class or override "
                "get_state()/set_state()."
            )
        self._platform  # noqa: B018 - open (create) the database before snapshotting it
        return {
            SQLITE_SNAPSHOT_KEY: snapshot_sqlite_database(self.db_path),
            "user_mapping": dict(self._user_mapping),
            **self._extra_state(),
        }

    def set_state(self, state: dict[str, Any]) -> None:
        """Replace the database with the snapshot, reopen the engine, restore accounts."""
        name = type(self).__name__
        if not isinstance(state, Mapping):
            raise TypeError(f"{name} checkpoint state must be a mapping.")
        snapshot = state.get(SQLITE_SNAPSHOT_KEY)
        if not isinstance(snapshot, str) or not snapshot:
            raise ValueError(f"{name} checkpoint state requires {SQLITE_SNAPSHOT_KEY}.")
        user_mapping = state.get("user_mapping", {})
        if not isinstance(user_mapping, Mapping):
            raise TypeError(f"{name} checkpoint user_mapping must be a mapping.")
        self._close_platform_for_restore()
        restore_sqlite_database(self.db_path, snapshot)
        self._platform = self._open_platform()
        self._user_mapping = {str(k): str(v) for k, v in user_mapping.items()}
        self._apply_extra_state(state)

    def _close_platform_for_restore(self) -> None:
        # Best-effort: the DB file is replaced right after this, so a failed
        # shutdown must not abort the restore — but it must be visible, because
        # a connection left open is exactly what corrupts the replacement.
        try:
            self.shutdown()
        except Exception:
            _LOGGER.warning(
                "Failed to shut down the %s platform before checkpoint restore of %s; "
                "open connections may interfere with the database replacement.",
                type(self).__name__,
                self.db_path,
                exc_info=True,
            )

    # ------------------------------------------------------------------ #
    # Accounts
    # ------------------------------------------------------------------ #

    def _get_username(self, display_name: str) -> str:
        """Look up the platform username for a display name."""
        if display_name in self._user_mapping:
            return self._user_mapping[display_name]
        username = username_for(display_name)
        if username in set(self._user_mapping.values()):
            return username
        raise ValueError(f"No username found for display name: {display_name}")

    def ensure_account(self, display_name: str, bio: str = "") -> None:
        """Create a platform user for ``display_name`` unless it already has one.

        A new name whose username another display name already owns (``"alice"``
        beside agent ``"Alice"``) is refused: posting as it would silently act
        from that other account.
        """
        if display_name in self._user_mapping:
            return
        username = username_for(display_name)
        owner = next((name for name, user in self._user_mapping.items() if user == username), None)
        if owner is not None:
            raise ValueError(
                f"{display_name!r} maps to platform username {username!r}, which already "
                f"belongs to {owner!r}; use a distinguishable name."
            )
        self._create_accounts([display_name], {display_name: bio})

    def _create_accounts(self, display_names: Sequence[str], bios: Mapping[str, str]) -> None:
        """Register platform users in ONE bulk transaction, then log each one.

        N serialized create round-trips would otherwise dominate setup.
        """
        self._user_mapping.update(username_mapping(display_names))
        self._platform.create_users(
            [(self._user_mapping[name], str(bios.get(name, ""))) for name in display_names]
        )
        for name in display_names:
            self._log_action_event(name, "init_create_user", {"username": self._user_mapping[name]})

    # ------------------------------------------------------------------ #
    # Recommendations
    # ------------------------------------------------------------------ #

    def supported_recsys_types(self) -> frozenset[str]:
        """Return the recommender types the platform engine implements."""
        return frozenset(self._platform.SUPPORTED_RECSYS_TYPES)

    def supported_timeline_modes(self) -> frozenset[str]:
        """Return the timeline modes the platform engine's ``get_timeline`` dispatches."""
        return frozenset(self._platform.SUPPORTED_TIMELINE_MODES)

    def init_recsys(self, recsys_type: str, **options: Any) -> None:
        """Initialize a recommender on the platform, which owns (and validates) its options.

        An option the platform's ``init_recsys`` does not take raises instead of
        being dropped: a configured knob that does nothing is a config error. A
        platform taking ``**options`` receives them all and validates them itself.
        """
        params = inspect.signature(self._platform.init_recsys).parameters
        accepted = set(params) - {"recsys_type"}
        takes_any = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        unsupported = [] if takes_any else sorted(set(options) - accepted)
        if unsupported:
            raise ValueError(
                f"{type(self).__name__} recommenders do not take option(s) {unsupported}; "
                f"supported options: {sorted(accepted)}."
            )
        self._platform.init_recsys(recsys_type=recsys_type, **options)
        self._log_action_event(
            source_user=SYSTEM_ACTOR,
            label="recsys_init",
            data={"recsys_type": str(recsys_type), **options},
        )

    def recsys_active_types(self) -> set[str]:
        """Return recsys types currently live on the platform (empty after restore)."""
        return set(self._platform.active_recsys_types())

    def _resolve_active_user_ids(self, active_agent_names: Sequence[str]) -> list[int]:
        """Translate agent display names to platform user ids (unknowns skipped).

        The update component knows agents by display name while the platform
        recsys keys on numeric user ids. Names with no platform user (e.g. agents
        owned by another GM's backend) are dropped silently — a scoped update
        simply has nothing to refresh for them.
        """
        ids: list[int] = []
        seen: set[int] = set()
        for display_name in active_agent_names:
            try:
                username = self._get_username(str(display_name))
            except ValueError:
                continue
            user_id = self._platform.get_user_id(username)
            if isinstance(user_id, int) and user_id not in seen:
                seen.add(user_id)
                ids.append(user_id)
        return ids

    def get_timeline_mode(
        self,
        timeline_mode: str,
        user_name: str,
        limit: int = 10,
        recsys_type: str | None = None,
        **timeline_config: dict,
    ) -> list[dict]:
        """Fetch a timeline via the platform engine and log the retrieval."""
        # A failed read PROPAGATES to the engine's counted turn isolation: an empty
        # timeline here would be indistinguishable from a legitimately empty feed.
        timeline = list(
            self._platform.get_timeline(
                timeline_mode,
                self._get_username(user_name),
                limit,
                recsys_type=recsys_type,
                **timeline_config,
            )
            or []
        )
        self._log_action_event(
            source_user=str(user_name),
            label="timeline_retrieval",
            data={
                "timeline_mode": str(timeline_mode),
                "recsys_type": str(recsys_type or ""),
                "requested_limit": int(limit),
                "returned_posts": len(timeline),
            },
        )
        return timeline

    def update_recommendations(
        self,
        max_posts: int = 10,
        active_agent_names: Sequence[str] | None = None,
    ) -> None:
        """Update recommendation rows via the underlying platform and log counts.

        ``active_agent_names`` scopes the recompute to those agents' users (their
        rows are replaced; everyone else's are left as-is) — the O(active) path
        the recommendation-update component uses. ``None`` = full recompute.
        """
        active_user_ids: list[int] | None = None
        if active_agent_names is not None:
            active_user_ids = self._resolve_active_user_ids(active_agent_names)
            if not active_user_ids:
                # A scoped update matching no platform users refreshes nothing;
                # deliberately NOT a fall-through to a full-population recompute.
                self._log_action_event(
                    source_user=SYSTEM_ACTOR,
                    label="recsys_update",
                    data={
                        "active_user_ids_count": 0,
                        "max_posts": int(max_posts),
                        "recommendation_rows": 0,
                        "scoped": True,
                    },
                )
                return
        # The platform reports rows written this pass — no COUNT(*) scan needed.
        # (Scoped updates replace only the active users' rows, so this is the
        # refresh size, not the live table size.)
        rec_count = int(
            self._platform.update_recommendations(
                active_user_ids=active_user_ids, max_posts=max_posts
            )
        )
        self._log_action_event(
            source_user=SYSTEM_ACTOR,
            label="recsys_update",
            data={
                "active_user_ids_count": len(active_user_ids or []),
                "max_posts": int(max_posts),
                "recommendation_rows": rec_count,
                "scoped": active_user_ids is not None,
            },
        )
