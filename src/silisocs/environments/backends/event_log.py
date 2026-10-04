"""What a backend records: its event loggers, episode stamping, and the in-memory
committed-events mirror every committed action lands in.

``EventLog`` is mixed into :class:`~silisocs.environments.backends.base.BackendApp`;
backend authors use :meth:`EventLog.log_event` for a commit outside an action and
read history through :meth:`EventLog.iter_committed_events`. Nothing here needs
overriding.
"""

from __future__ import annotations

import contextlib
import functools
import typing
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextvars import ContextVar
from typing import Any

from silisocs.environments.backends.event_semantics import resolve_event_semantics

# Reserved checkpoint-payload key holding the committed-events mirror, written
# beside a backend's own get_state() by BackendApp.checkpoint_state().
COMMITTED_EVENTS_KEY = "committed_events"
# One ``(id(backend), [logged])`` entry per action in flight on this thread/task,
# outermost first: a log_event by that backend marks its innermost open action as
# logged, which suppresses the automatic row for that action only. A nested action
# (``outer`` invoking ``add``) and another backend's log_event leave the enclosing
# action's own row intact.
_ACTION_LOG_SCOPES: ContextVar[tuple[tuple[int, list[bool]], ...]] = ContextVar(
    "silisocs_action_log_scopes", default=()
)
# While replaying logged actions (checkpoint restore): ``(original_episode,)``.
_REPLAY_EPISODE: ContextVar[tuple[int | None] | None] = ContextVar(
    "silisocs_replay_episode", default=None
)


@functools.cache
def _authored_text_paths(cls: type) -> tuple[str, ...]:
    """Payload paths of the text a backend's actions author, from its event semantics.

    Every semantic field named ``<namespace>.text`` (``content.text``,
    ``communication.text``, ...) counts, so the committed-events text filter reads
    what the backend class declares rather than a list of payload keys here.
    """
    fields = resolve_event_semantics("", cls).fields
    return tuple(
        dict.fromkeys(
            path
            for name, paths in fields.items()
            if name.rpartition(".")[2] == "text"
            for path in paths
        )
    )


def _payload_text(data: Mapping[str, Any], paths: Sequence[str]) -> str:
    """Join the values found at dotted ``paths`` in an event payload."""
    found: list[str] = []
    for path in paths:
        value: Any = data
        for part in path.split("."):
            value = value.get(part) if isinstance(value, Mapping) else None
        if value not in (None, ""):
            found.append(str(value))
    return " ".join(found)


class EventLog:
    """Event loggers, episode stamping and the committed-events mirror of a backend."""

    action_logger: Any = None
    # Optional EventLogger for exposure_events.jsonl (what each agent SAW). Wired
    # by build_game_master_backend next to action_logger; None if the run isn't logging
    # exposures. See environments/gm/components/social_media/observe.py.
    exposure_logger: Any = None
    # Optional EventLogger for harness_events.jsonl (per-call detail of harness-agent
    # tool loops). Wired by build_game_master_backend next to action_logger; read by the harness
    # Tool Bridge and the harness resolve component. None for runs without harness agents.
    harness_logger: Any = None
    # Every event logger the backend owns, by attribute: set_episode_index stamps
    # each one, so every row the backend writes carries the engine's episode. A
    # backend adding a logger extends this tuple; nothing else stamps loggers.
    episode_loggers: typing.ClassVar[tuple[str, ...]] = (
        "action_logger",
        "exposure_logger",
        "harness_logger",
    )

    def set_episode_index(self, step: int) -> None:
        """Stamp the engine's episode ``step`` on every logger in :attr:`episode_loggers`.

        The one episode-stamping seam: the engine calls it at each step boundary
        and interventions (which fire before the step) through
        ``InterventionContext.stamp_episode``.
        """
        for attr in self.episode_loggers:
            event_logger = getattr(self, attr, None)
            if event_logger is not None:
                event_logger.episode_idx = int(step)

    @property
    def episode_index(self) -> int | None:
        """The stamped episode index, or ``None`` before stamping (or with no logger)."""
        episode = getattr(self.action_logger, "episode_idx", None)
        return None if episode is None else int(episode)

    def current_episode(self) -> int:
        """The engine's current episode index (:attr:`episode_index`), 0 when unstamped.

        The seam turn-structured backends and observe components use to key
        per-round state without holding their own step counter.
        """
        return self.episode_index or 0

    def _emit_event_log(self, message: str, *, event_type: str) -> None:
        """Emit a typed backend event to the action logger, when one is configured.

        Message-shaped and unstructured: use it for narration a human reads. An
        action an agent took is a committed event — log it with
        :meth:`log_event` so analysis can attribute and group it.
        """
        log_fn = getattr(self.action_logger, "log", None)
        if callable(log_fn):
            log_fn({"event_type": event_type, "message": message})

    def log_event(self, source_user: str, label: str, data: Mapping[str, Any]) -> None:
        """Record a committed event outside an ``@app_action`` (setup, seeding, a direct commit).

        Invoked actions are logged for you; this is the public seam for every
        other commit point (an initializer's setup rows, a dispatcher that
        bypasses invoke). Same semantics as the internal :meth:`_log_action_event`.
        """
        self._log_action_event(source_user, label, dict(data))

    def _log_action_event(self, source_user: str, label: str, data: dict[str, Any]) -> None:
        """Record a committed action event: mirror it in memory and persist to disk.

        This is the single commit point for the committed-only action log — call it
        (or the public :meth:`log_event`) only on an action's success path (never
        after a swallowed error or an idempotent no-op). Both the on-disk ``action_events.jsonl`` and the in-memory
        mirror (:meth:`iter_committed_events`) get exactly one record per committed
        action, so the mirror is a lock-free runtime read path over the same events
        scenario code (routers, interventions, committed-counting policies) would
        otherwise have to scrape from the log file.

        ``label`` names the action (match the ``@app_action`` name) and
        ``source_user`` the actor: the structure every generic panel groups and
        attributes by, which is why this lives on the domain-neutral base rather
        than on the social subclass.
        """
        for owner, scope in reversed(_ACTION_LOG_SCOPES.get()):
            if owner == id(self):
                scope[0] = True
                break
        replay = _REPLAY_EPISODE.get()
        self._committed_event_log().append(
            {
                "label": label,
                "source_user": source_user,
                "episode": replay[0] if replay else self.episode_index,
                "data": dict(data),
            }
        )
        # A replayed action is already in action_events.jsonl: writing it again
        # would duplicate the row on every resume.
        if self.action_logger and replay is None:
            self.action_logger.log({"source_user": source_user, "label": label, "data": data})

    @contextlib.contextmanager
    def replaying(self, episode: int | None) -> Iterator[None]:
        """Re-execute already-logged actions (checkpoint replay) without re-logging them.

        Inside the block, committed actions update the in-memory mirror, stamped
        with their original ``episode``, but write nothing to the action log.
        """
        token = _REPLAY_EPISODE.set((episode,))
        try:
            yield
        finally:
            _REPLAY_EPISODE.reset(token)

    def _committed_event_log(self) -> list[dict[str, Any]]:
        """Return the in-memory committed-events mirror, created lazily on first use.

        Lazy so no subclass constructor has to change. The fast path is a plain
        attribute read; first use falls back to ``dict.setdefault``, which is atomic
        under the GIL, so two concurrent first-ever turns share one list instead of
        racing to install (and lose) separate ones. After init, ``list.append`` is
        atomic and readers iterate a snapshot, so the mirror needs no lock.
        """
        log = self.__dict__.get("_committed_events")
        if log is None:
            log = self.__dict__.setdefault("_committed_events", [])
        return log

    def iter_committed_events(
        self,
        *,
        labels: Collection[str] | None = None,
        agent: str | None = None,
        since_episode: int | None = None,
        before_episode: int | None = None,
        text_contains_any: Collection[str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Iterate committed action events (commit order) matching every given filter.

        Each record is ``{label, source_user, episode, data}`` — one per committed
        action. The mirror reflects the on-disk log exactly, so system/bookkeeping
        labels (``init_*``, recsys events) appear too; pass ``labels`` to scope to
        agent actions. In multi-GM runs the mirror is per-backend (per game master),
        matching the per-GM ``action_events.jsonl`` isolation.

        Filters are conjunctive: ``labels`` keeps listed labels; ``agent`` keeps one
        ``source_user``; ``since_episode``/``before_episode`` bound the episode
        (inclusive lower, exclusive upper — an unstamped ``episode is None`` event is
        excluded whenever either bound is set); ``text_contains_any`` keeps events
        whose authored text contains a needle (case-insensitive) — the payload paths
        of every ``*.text`` semantic field the class declares (``content.text``,
        ``communication.text``, ...), so a backend declaring none never matches. Yielded records are copies (mutating one — including
        its ``data`` — does not touch the mirror). Iteration is commit order, which is
        scheduling-dependent under concurrent turns, so don't rely on it for ordering.
        """
        for event in self._iter_matching_committed_events(
            labels=labels,
            agent=agent,
            since_episode=since_episode,
            before_episode=before_episode,
            text_contains_any=text_contains_any,
        ):
            yield {**event, "data": dict(event.get("data") or {})}

    def _iter_matching_committed_events(
        self,
        *,
        labels: Collection[str] | None,
        agent: str | None,
        since_episode: int | None,
        before_episode: int | None,
        text_contains_any: Collection[str] | None,
    ) -> Iterator[dict[str, Any]]:
        """Yield mirror events (no per-row copy) matching every given filter.

        Shared filter core for :meth:`iter_committed_events` (which copies each
        yielded record) and :meth:`count_committed_events` (which only counts, so it
        skips the copy). Iterates the same lock-free snapshot (``tuple(...)``).
        """
        label_set = None if labels is None else {str(x) for x in labels}
        needles = None if not text_contains_any else [str(x).lower() for x in text_contains_any]
        text_paths = _authored_text_paths(typing.cast(type, type(self))) if needles else ()
        for event in tuple(self._committed_event_log()):
            if label_set is not None and str(event.get("label", "")) not in label_set:
                continue
            if agent is not None and str(event.get("source_user", "")) != str(agent):
                continue
            episode = event.get("episode")
            if since_episode is not None and (episode is None or episode < since_episode):
                continue
            if before_episode is not None and (episode is None or episode >= before_episode):
                continue
            if needles is not None:
                text = _payload_text(event.get("data") or {}, text_paths).lower()
                if not any(needle in text for needle in needles):
                    continue
            yield event

    def count_committed_events(
        self,
        *,
        labels: Collection[str] | None = None,
        agent: str | None = None,
        since_episode: int | None = None,
        before_episode: int | None = None,
        text_contains_any: Collection[str] | None = None,
    ) -> int:
        """Count committed events matching the filters of :meth:`iter_committed_events`.

        With no ``labels`` filter this includes every committed row, including
        control-tagged actions such as ``finish_action_episode``.
        Fast path: shares the filter core but skips the per-row copy
        ``iter_committed_events`` makes, since a count never exposes the records.
        """
        return sum(
            1
            for _ in self._iter_matching_committed_events(
                labels=labels,
                agent=agent,
                since_episode=since_episode,
                before_episode=before_episode,
                text_contains_any=text_contains_any,
            )
        )

    def _committed_events_state(self) -> list[dict[str, Any]]:
        """Snapshot the committed-events mirror (written by :meth:`checkpoint_state`).

        The snapshot round-trip is the only way to restore an EXACT mirror (correct
        labels + episodes), so every snapshot backend gets it from the checkpoint
        wrapper. A backend restored purely by action-event replay instead rebuilds
        mirror *content* as the log path re-fires, but only for replayable labels and
        with episodes reflecting the replay.
        """
        return [
            {**event, "data": dict(event.get("data") or {})}
            for event in self._committed_event_log()
        ]

    def _restore_committed_events(self, events: Any) -> None:
        """Replace the committed-events mirror from a checkpoint payload."""
        log = self._committed_event_log()
        log.clear()
        if events:
            log.extend(dict(event) for event in events if isinstance(event, Mapping))
