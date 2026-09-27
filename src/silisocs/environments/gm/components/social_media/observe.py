"""Social-media observation components."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from silisocs.environments.backends.social.app import SocialBackendApp
from silisocs.environments.gm.components.observe import ObservationComponent
from silisocs.runtime.telemetry.collector import SimMetricsCollector

_LOGGER = logging.getLogger(__name__)

# An exposure row could not be written; exposure_events.jsonl is incomplete for
# that turn, so analysis built on it is partial in a named way.
EXPOSURE_LOG_FAILURE_COUNTER = "exposure_log_failures"


class TimelineMakeObservation(ObservationComponent):
    """Fetch a formatted social-media timeline for the active agent."""

    # Reads a timeline through SocialBackendApp-only methods; the GM refuses to
    # build this component on a backend that has none.
    required_backend = SocialBackendApp

    # Safe without the GM lock: the timeline is read under the backend's own state
    # lock, which also serializes every action on that backend.
    read_only = True

    # Mid-run tunable via the generic set_component_params intervention (and its
    # set_recsys sugar); applied through the set_* methods below. Both values are
    # read per make_observation call and the component is stateless, so retuning
    # is replay-safe.
    runtime_tunable = frozenset({"recsys_type", "timeline_mode"})

    def __init__(  # noqa: PLR0913 - one config-backed component slot
        self,
        *,
        backend: Any,
        model: Any = None,
        agent_names: Sequence[str] = (),
        agent_flow_tags: Mapping[str, str] | None = None,
        episode_observation_flows: Sequence[str] | None = None,
        episode_observation_flow: str | None = None,
        timeline_mode: str | None = None,
        recsys_type: str | None = None,
        timeline_posts: int = 10,
        timeline_config: dict[str, Any] | None = None,
        log_exposures: bool = True,
    ):
        super().__init__(
            backend=backend,
            agent_flow_tags=agent_flow_tags,
            episode_observation_flows=episode_observation_flows,
            episode_observation_flow=episode_observation_flow,
            model=model,
            agent_names=agent_names,
        )
        self._timeline_mode = str(timeline_mode or "follower_chronological").strip()
        self._default_recsys_type = str(recsys_type or "").strip() or None
        self._timeline_posts = int(timeline_posts)
        self._timeline_config = dict(timeline_config or {})
        # Record what each agent SAW (post ids + source) to exposure_events.jsonl.
        self._log_exposures = bool(log_exposures)

    def set_recsys_type(self, recsys_type: str) -> None:
        """Swap the recommender agents SEE (mid-run ``set_recsys`` intervention)."""
        self._default_recsys_type = str(recsys_type or "").strip() or None

    def set_timeline_mode(self, timeline_mode: str) -> None:
        """Swap the timeline composition mode (mid-run ``set_component_params``)."""
        self._timeline_mode = str(timeline_mode or "follower_chronological").strip()

    def observe_agent(self, agent_name: str, flow: str) -> str:
        del flow
        active_agent_name = agent_name
        # Under the backend's state lock, like every action and generic observe(),
        # so a custom in-memory social backend needs no locking of its own.
        with self._backend.state_lock:
            timeline = self._backend.get_timeline_mode(
                self._timeline_mode,
                active_agent_name,
                self._timeline_posts,
                recsys_type=self._default_recsys_type,
                **self._timeline_config,
            )
            formatted = self._backend.format_timeline_for_observation(timeline)
        if self._log_exposures:
            self._record_exposure(active_agent_name, timeline)
        result = "STARTING SOCIAL MEDIA SESSION\n\n TIMELINE:\n\n" + formatted
        return result if result.strip() else "## Timeline\n\nNo posts available in your feed yet."

    def _record_exposure(self, agent_name: str, timeline: Any) -> None:
        """Log the ids + source of the posts shown to ``agent_name`` this turn.

        Records what was SHOWN (the post-dedup, post-limit timeline). Best-effort:
        exposure logging must never fail an observe, and it no-ops for backends
        whose timeline isn't a list of post dicts (e.g. Mastodon). A row that
        could not be written is COUNTED (``exposure_log_failures``), never
        silently dropped — ``exposure_events.jsonl`` is a first-class analysis input.
        """
        exposure_logger = getattr(self._backend, "exposure_logger", None)
        if exposure_logger is None or not isinstance(timeline, list):
            return
        try:
            posts = [
                {
                    "id": post.get("id", post.get("post_id")),
                    "author": post.get("username"),
                    "source": post.get("source"),
                    "rank": rank,
                }
                for rank, post in enumerate(timeline)
                if isinstance(post, dict)
            ]
            exposure_logger.log(
                {
                    "agent": agent_name,
                    "timeline_mode": self._timeline_mode,
                    "recsys_type": self._default_recsys_type or "",
                    "posts": posts,
                }
            )
        except Exception:
            SimMetricsCollector.get().increment_counter(EXPOSURE_LOG_FAILURE_COUNTER)
            _LOGGER.warning(
                "Failed to record an exposure row for agent '%s'; exposure_events.jsonl "
                "is incomplete for this turn.",
                agent_name,
                exc_info=True,
            )
