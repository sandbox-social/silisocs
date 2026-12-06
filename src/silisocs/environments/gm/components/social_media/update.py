"""Social recommendation update component for the Game Master.

This component schedules recommendation updates via the backend's
recommendation system. Which recommenders exist is the backend's to declare
(``SocialBackendApp.supported_recsys_types``); an unsupported configured type
fails at build.

The component initializes the configured recommendation algorithm, then calls
backend.update_recommendations() on schedule; the backend handles computation,
caching, and lazy evaluation.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

from silisocs.environments.backends.social.app import SocialBackendApp
from silisocs.environments.gm.components.base import UpdateComponent
from silisocs.runtime.telemetry.collector import SimMetricsCollector

logger = logging.getLogger(__name__)

# One scheduled refresh failed; the run continues on the previous rows.
RECSYS_UPDATE_FAILURE_COUNTER = "recsys_update_failures"


def require_supported_recsys(backend: Any, recsys_type: str | None) -> None:
    """Refuse a recommender ``backend`` does not implement (asked of the backend itself).

    A non-social backend is left to the game master's compatibility check, which
    refuses a social component on it with an actionable error.
    """
    if not recsys_type or not isinstance(backend, SocialBackendApp):
        return
    supported = backend.supported_recsys_types()
    if recsys_type not in supported:
        raise ValueError(
            f"Unsupported recommendation algorithm {recsys_type!r} for backend "
            f"{type(backend).__name__}. Supported: {sorted(supported)}"
        )


class SocialRecommendationUpdateComponent(UpdateComponent):
    """Schedules recommendation updates via the backend.

    Requires a SocialBackendApp (recsys reconciliation); the GM refuses to build
    it on a backend without one.

    Calls backend.update_recommendations() on a schedule. The backend handles
    all computation, caching, and management of the recommendation system.

    Configuration options:
    - update_every_n_steps: How often to recompute (default: 1 = every step)
    - lazy: Only compute for active users (default: True)
    - max_posts: Max recommendations per user (default: 10)
    - user_context_recent_posts, include_like_trace, like_trace_window,
      like_trace_weight, include_like_trace_in_context: recommender options
      forwarded to ``backend.init_recsys`` only when set; the backend owns their
      defaults and refuses an option its recommenders do not take.

    For flow-specific recommendation behavior, configure multiple update
    component instances and route them from the game master.
    """

    required_backend: ClassVar[type | None] = SocialBackendApp

    # Mid-run tunable via the generic set_component_params intervention:
    # recsys_type goes through set_recsys_type below; the rest are plain
    # attributes read on each scheduled update, safe to reassign at the
    # single-threaded step boundary where interventions fire.
    runtime_tunable = frozenset({"recsys_type", "update_every_n_steps", "lazy", "max_posts"})

    def __init__(
        self,
        backend: Any | None = None,
        default_recsys_type: str | None = None,
        update_every_n_steps: int = 1,
        lazy: bool = True,
        max_posts: int = 10,
        user_context_recent_posts: int | None = None,
        include_like_trace: bool | None = None,
        like_trace_window: int | None = None,
        like_trace_weight: float | None = None,
        include_like_trace_in_context: bool | None = None,
    ):
        """Initialize the update component.

        Args:
            backend: Reference to the social media app backend
            default_recsys_type: The recommender to compute (None: no recommender)
            update_every_n_steps: Steps between recommendation updates
            lazy: If True, only compute for active users
            max_posts: Maximum recommended posts per user
        """
        super().__init__()
        self.backend = backend
        self.default_recsys_type = str(default_recsys_type).strip() if default_recsys_type else None
        self.update_every_n_steps = update_every_n_steps
        self.lazy = lazy
        self.max_posts = max_posts
        self.recsys_options = {
            name: value
            for name, value in {
                "user_context_recent_posts": user_context_recent_posts,
                "include_like_trace": include_like_trace,
                "like_trace_window": like_trace_window,
                "like_trace_weight": like_trace_weight,
                "include_like_trace_in_context": include_like_trace_in_context,
            }.items()
            if value is not None
        }
        self._step_count = 0
        self._last_update_episode: int | None = None
        self._initialized_recsys_types: set[str] = set()
        self._recsys_disabled = False
        # Active agents seen since the last refresh. With update_every_n_steps
        # > 1, a scoped refresh on the due step must cover everyone who acted
        # on the skipped steps too — refreshing only the due step's roster
        # would leave an agent who was active only on non-due steps with
        # permanently stale (or empty) recommendation rows.
        self._pending_scoped_names: set[str] = set()
        self._require_supported(self.default_recsys_type)
        self._require_current_update_signature()

    def _require_current_update_signature(self) -> None:
        """Refuse a backend whose ``update_recommendations`` predates ``active_agent_names``.

        The component scopes each refresh by agent display name; a backend still
        taking ``active_user_ids`` would fail on every scheduled refresh instead.
        """
        method = getattr(self.backend, "update_recommendations", None)
        if method is None:
            return
        params = inspect.signature(method).parameters
        takes_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        if "active_agent_names" not in params and not takes_kwargs:
            raise TypeError(
                f"{type(self.backend).__name__}.update_recommendations must accept "
                "`active_agent_names` (agent display names; None = everyone). The "
                "`active_user_ids` parameter was removed: map names to your platform ids "
                "inside the backend (see SocialBackendApp.update_recommendations)."
            )

    def _require_supported(self, recsys_type: str | None) -> None:
        require_supported_recsys(self.backend, recsys_type)

    def check_params(self, params: Mapping[str, Any]) -> set[str]:
        if "recsys_type" in params:
            self._require_supported(str(params["recsys_type"] or "").strip() or None)
        for name in ("update_every_n_steps", "max_posts"):
            value = params.get(name, 1)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer, got {value!r}.")
        if not isinstance(params.get("lazy", True), bool):
            raise ValueError(f"lazy must be true or false, got {params['lazy']!r}.")
        return super().check_params(params)

    def _diagnose(self, event: str, **data: Any) -> None:
        """Log a recommendation-scheduling diagnostic (not a committed action)."""
        logger.debug("recsys %s (step_count=%s): %s", event, self._step_count, data)

    def _current_episode(self) -> int | None:
        """Return the backend's stamped episode index (``None`` before stamping)."""
        episode: int | None = getattr(self.backend, "episode_index", None)
        return episode

    def update(
        self,
        *,
        step: int,
        agents: Sequence[Any],
        context: Any | None = None,
    ) -> None:
        del step, context
        # ``agents`` is the step's ACTIVE roster (the engine applies participation
        # before GM updates). Under lazy scoping (the default) only these users'
        # recommendation rows are recomputed each step — O(active), not
        # O(population); ``lazy: false`` keeps the full-population recompute.
        active_names = (
            [str(getattr(agent, "name", "") or "") for agent in agents] if self.lazy else None
        )
        self.update_recommendations(active_agent_names=active_names)

    def update_recommendations(self, active_agent_names: Sequence[str] | None = None) -> None:
        """Run the scheduled recommendation update if due.

        ``active_agent_names`` scopes the recompute to those agents' users (rows
        for everyone else are left as-is); ``None`` recomputes the full
        population.
        """
        self._step_count += 1

        if self._recsys_disabled:
            return

        # Accumulate this step's active roster BEFORE any scheduling early
        # return, so agents active on skipped (non-due) steps are covered by
        # the next due refresh.
        if active_agent_names is not None:
            self._pending_scoped_names.update(
                name for name in (str(n or "") for n in active_agent_names) if name
            )

        current_episode = self._current_episode()
        if not self._update_due(current_episode) or not self._has_work(active_agent_names):
            return

        if not self._reconcile_recsys_types(self.backend):
            return

        scoped = active_agent_names is not None
        if not self._refresh_backend(self.backend, scoped=scoped, current_episode=current_episode):
            return

        # Either branch covered every pending agent (a full recompute
        # trivially so); start accumulating fresh for the next window.
        self._pending_scoped_names.clear()

        if current_episode is not None:
            self._last_update_episode = current_episode

        self._diagnose(
            "update_complete",
            recsys_types=sorted(self._initialized_recsys_types),
            max_posts=int(self.max_posts),
            episode_idx=current_episode,
        )

    def _update_due(self, current_episode: int | None) -> bool:
        """Whether this call falls on the update schedule (and is not a same-episode repeat)."""
        update_interval = max(1, int(self.update_every_n_steps or 1))

        # Deduplicate repeated component calls within the same engine episode.
        if current_episode is not None and self._last_update_episode == current_episode:
            return False

        # Prefer episode-based scheduling; fallback to call-count when episode metadata
        # is unavailable (e.g., isolated unit contexts).
        schedule_index = current_episode if current_episode is not None else self._step_count
        return schedule_index % update_interval == 0

    def _has_work(self, active_agent_names: Sequence[str] | None) -> bool:
        """Whether a due update has a backend and someone to refresh."""
        if not self.backend:
            logger.warning("SocialRecommendationUpdateComponent has no backend; skipping update")
            return False

        if active_agent_names is not None and not self._pending_scoped_names:
            # Nobody has acted since the last refresh; existing rows stay
            # as-is (deliberately NOT a full-population recompute).
            self._diagnose("update_skipped", reason="no_active_agents")
            return False
        return True

    def _reconcile_recsys_types(self, backend: Any) -> bool:
        """Initialize configured recsys types the backend lacks; ``False`` disables updates.

        Reconciles against what the backend reports as live (not our own flag):
        after a checkpoint restore the backend is rebuilt empty, so any
        configured-but-missing type is re-initialized here as a lazy self-heal.
        Otherwise a stale flag would suppress re-init and update_recommendations
        would silently no-op.
        """
        recsys_types = {self.default_recsys_type} if self.default_recsys_type else set()
        if not recsys_types:
            logger.debug(
                "No recommendation algorithm configured for backend %s; "
                "skipping recommendation updates.",
                type(backend).__name__,
            )
            self._initialized_recsys_types = set()
            self._recsys_disabled = True
            return False
        active_types = {str(value).strip() for value in backend.recsys_active_types()}
        missing_types = recsys_types - active_types
        # NOT guarded: a recsys the scenario explicitly configured that cannot be
        # initialized (unsupported type or option, missing embedding dependency)
        # is a config error. Swallowing it ran the whole scenario with no
        # recommender at all — the one thing it asked for.
        for recsys_type in sorted(missing_types):
            backend.init_recsys(recsys_type=recsys_type, **self.recsys_options)
            logger.info("Initialized recsys type: %s", recsys_type)
        if missing_types and (active_types or self._initialized_recsys_types):
            logger.info(
                "Re-initialized recsys type(s) %s after a checkpoint restore.",
                sorted(missing_types),
            )
        self._initialized_recsys_types = recsys_types
        return True

    def _refresh_backend(self, backend: Any, *, scoped: bool, current_episode: int | None) -> bool:
        """Call the backend's recommendation refresh; ``False`` when it failed (counted)."""
        self._diagnose(
            "update_attempt",
            recsys_types=sorted(self._initialized_recsys_types),
            max_posts=int(self.max_posts),
            episode_idx=current_episode,
            active_agents=len(self._pending_scoped_names) if scoped else None,
        )
        try:
            # A scoped refresh covers everyone active since the last refresh
            # (this step's roster plus any skipped steps' rosters).
            backend.update_recommendations(
                max_posts=self.max_posts,
                active_agent_names=sorted(self._pending_scoped_names) if scoped else None,
            )
        except Exception as e:
            # ONE scheduled refresh failed; the run continues on the previous
            # recommendation rows, so this is COUNTED, not raised. The pending
            # roster is deliberately kept so the next due refresh retries it.
            SimMetricsCollector.get().increment_counter(RECSYS_UPDATE_FAILURE_COUNTER)
            logger.error(f"Error updating recommendations: {e}", exc_info=True)
            return False
        return True

    def set_recsys_type(self, recsys_type: str) -> None:
        """Swap the recommender that is COMPUTED (mid-run ``set_recsys`` intervention).

        The reconcile loop in ``update_recommendations`` initializes the new type
        on the next due update; the paired observe component's ``set_recsys_type``
        swaps what agents actually see. A type the backend does not implement is
        refused here, at the intervention, not at the next update.
        """
        new_type = str(recsys_type).strip() or None
        self._require_supported(new_type)
        self.default_recsys_type = new_type
        # Un-latch: a run that started with no recsys configured latched
        # _recsys_disabled=True; re-enabling one mid-run must clear it or the
        # reconcile/init path is short-circuited and nothing is ever computed.
        if self.default_recsys_type:
            self._recsys_disabled = False

    def get_state(self) -> dict[str, Any]:
        """Return serializable component state for checkpoints."""
        return {
            "step_count": self._step_count,
            "last_update_episode": self._last_update_episode,
            "initialized_recsys_types": sorted(self._initialized_recsys_types),
            "recsys_disabled": self._recsys_disabled,
            "pending_scoped_names": sorted(self._pending_scoped_names),
        }

    def set_state(self, state: Mapping[str, Any]) -> None:
        """Restore serializable component state."""
        state = dict(state or {})
        self._step_count = int(state.get("step_count", self._step_count))
        last_update_episode = state.get("last_update_episode", self._last_update_episode)
        self._last_update_episode = (
            int(last_update_episode) if last_update_episode is not None else None
        )
        restored_types = state.get("initialized_recsys_types", [])
        self._initialized_recsys_types = {str(v).strip() for v in restored_types if str(v).strip()}
        self._recsys_disabled = bool(state.get("recsys_disabled", self._recsys_disabled))
        restored_pending = state.get("pending_scoped_names", [])
        self._pending_scoped_names = {str(v) for v in restored_pending if str(v)}
