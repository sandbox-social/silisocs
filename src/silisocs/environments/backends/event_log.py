"""The record of what happens in a game master, and how a backend reports into it.

An :class:`EventRecorder` belongs to a game master: it owns the run's event logs
(``action_events``, ``exposure_events``, ``harness_events``), the episode clock, and
the in-memory committed-events record. A backend reports into the recorder its game
master attaches (:meth:`EventRecorder.attach`) through the :class:`EventLog` methods
mixed into :class:`~silisocs.environments.backends.base.BackendApp`: committed actions
are reported for it, :meth:`EventLog.log_event` reports a commit outside an action, and
:meth:`EventLog.current_episode` / :meth:`EventLog.iter_committed_events` read the
recorder. A backend with no recorder attached cannot act: actions run through a game
master. Nothing here needs overriding.
"""

from __future__ import annotations

import contextlib
import functools
import os
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextvars import ContextVar
from typing import Any

from silisocs.environments.backends.event_semantics import resolve_event_semantics

# Where a checkpoint keeps the committed-events record (a game master's state; older
# checkpoints kept it inside each backend's state under the same key).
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


class EventRecorder:
    """A game master's record: its event logs, its episode clock, its committed events.

    One per game master. Each backend the game master owns is attached under a name
    (``""`` for a game master's single backend); with several, rows carry the
    ``backend`` name and ``backend_type`` of the backend that committed them, so the
    game master keeps one log. Loggers are anything with ``log(row)`` and an ``episode_idx``
    attribute (the run's :class:`~silisocs.runtime.io.EventLogger`, or a test double);
    a missing logger means that stream is not written.
    """

    def __init__(
        self,
        *,
        action_logger: Any = None,
        exposure_logger: Any = None,
        harness_logger: Any = None,
    ) -> None:
        self.action_logger = action_logger
        self.exposure_logger = exposure_logger
        self.harness_logger = harness_logger
        self._events: list[dict[str, Any]] = []
        # Attached backends: id -> (name, backend_type, backend); names are unique.
        self._sources: dict[int, tuple[str, str, Any]] = {}
        # The clock starts at episode 0, so setup rows recorded before the first step
        # belong to it.
        self.set_episode(0)

    @classmethod
    def in_directory(cls, output_dir: str, static_fields: Mapping[str, str]) -> EventRecorder:
        """A recorder writing ``<output_dir>/<kind>_events.jsonl`` (lazily, on first row)."""
        from silisocs.runtime.io import EventLogger  # runtime.io pulls in omegaconf

        def logger(kind: str) -> Any:
            return EventLogger(
                kind,
                os.path.join(output_dir, f"{kind}_events.jsonl"),
                static_fields=dict(static_fields),
            )

        return cls(
            action_logger=logger("action"),
            exposure_logger=logger("exposure"),
            harness_logger=logger("harness"),
        )

    def attach(self, backend: Any, name: str = "", *, backend_type: str = "") -> Any:
        """Record ``backend``'s commits here, under ``name``; return the backend.

        ``backend_type`` (the type the run selected it by) is stamped on a named
        backend's rows, beside its ``name``. Attaching an attached backend again is a
        no-op; a backend another recorder owns is refused (a backend belongs to one
        game master).
        """
        if self._sources.get(id(backend), (None,))[0] == name:
            return backend
        owner = attached_recorder(backend)
        if owner is not None and owner is not self:
            raise ValueError(
                f"{type(backend).__name__} already reports to another game master: a "
                "backend belongs to one game master (to share it, put both game masters' "
                "backends in one game master instead)."
            )
        if any(existing == name for existing, _, _ in self._sources.values()):
            raise ValueError(f"A backend named {name!r} is already attached to this recorder.")
        self._sources[id(backend)] = (str(name), str(backend_type), backend)
        backend._recorder = self
        return backend

    # ---- the clock -------------------------------------------------------- #

    def set_episode(self, step: int) -> None:
        """Stamp the engine's episode ``step`` on every row recorded from now on."""
        self._episode = int(step)
        for event_logger in (self.action_logger, self.exposure_logger, self.harness_logger):
            if event_logger is not None:
                event_logger.episode_idx = int(step)

    @property
    def episode(self) -> int:
        """The current episode (0 until the engine stamps one).

        While replaying a logged action whose episode is known, that action's
        original episode.
        """
        replay = _REPLAY_EPISODE.get()
        if replay is not None and replay[0] is not None:
            return int(replay[0])
        return self._episode

    # ---- recording -------------------------------------------------------- #

    def record(self, backend: Any, source_user: str, label: str, data: Mapping[str, Any]) -> None:
        """Record one committed event of ``backend``: in memory, and in the action log.

        A replayed action (checkpoint restore) keeps its original episode and is not
        written again: it is already in the log.
        """
        name, backend_type, _ = self._sources[id(backend)]
        replay = _REPLAY_EPISODE.get()
        self._events.append(
            {
                "label": label,
                "source_user": source_user,
                "episode": replay[0] if replay else self._episode,
                "data": dict(data),
                "backend": name,
            }
        )
        if self.action_logger is not None and replay is None:
            row: dict[str, Any] = {"source_user": source_user, "label": label, "data": dict(data)}
            if name:
                row.update(backend=name, backend_type=backend_type)
            self.action_logger.log(row)

    def record_exposure(self, backend: Any, row: Mapping[str, Any]) -> None:
        """Record what an agent was shown from ``backend`` (an exposure row)."""
        if self.exposure_logger is None:
            return
        name, backend_type, _ = self._sources[id(backend)]
        self.exposure_logger.log(
            {**row, "backend": name, "backend_type": backend_type} if name else dict(row)
        )

    @contextlib.contextmanager
    def replaying(self, episode: int | None) -> Iterator[None]:
        """Re-execute already-logged actions (checkpoint replay) without re-logging them.

        Inside the block, committed actions update the in-memory record, stamped
        with their original ``episode`` (which :attr:`episode` also reports, so an
        action reading the clock sees the one it first ran in), but write nothing to
        the action log.
        """
        token = _REPLAY_EPISODE.set((episode,))
        try:
            yield
        finally:
            _REPLAY_EPISODE.reset(token)

    # ---- reading ---------------------------------------------------------- #

    def iter_events(
        self,
        *,
        backend: Any = None,
        labels: Collection[str] | None = None,
        agent: str | None = None,
        since_episode: int | None = None,
        before_episode: int | None = None,
        text_contains_any: Collection[str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Committed events (commit order) matching every given filter; see
        :meth:`EventLog.iter_committed_events`. ``backend`` keeps one attached backend's.
        Records are yielded without copying; callers that expose them copy.
        """
        only = None if backend is None else self._sources[id(backend)][0]
        label_set = None if labels is None else {str(x) for x in labels}
        needles = None if not text_contains_any else [str(x).lower() for x in text_contains_any]
        classes: dict[str, type] = {
            name: type(source) for name, _, source in self._sources.values()
        }
        for event in tuple(self._events):
            name = str(event.get("backend") or "")
            if only is not None and name != only:
                continue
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
                source_cls = classes.get(name)
                paths = _authored_text_paths(source_cls) if source_cls is not None else ()
                text = _payload_text(event.get("data") or {}, paths).lower()
                if not any(needle in text for needle in needles):
                    continue
            yield event

    # ---- checkpoint ------------------------------------------------------- #

    def state(self) -> list[dict[str, Any]]:
        """The committed-events record, for a checkpoint."""
        return [{**event, "data": dict(event.get("data") or {})} for event in self._events]

    def restore(self, events: Any) -> None:
        """Replace the committed-events record from a checkpoint (or ``None``: empty)."""
        self._events.clear()
        if events:
            self._events.extend(
                {"backend": "", **dict(event)} for event in events if isinstance(event, Mapping)
            )


def attached_recorder(backend: Any) -> EventRecorder | None:
    """The recorder ``backend`` reports to, or ``None`` when no game master owns it."""
    return getattr(backend, "_recorder", None)


class EventLog:
    """How a backend reports into its game master's :class:`EventRecorder`."""

    # Set by EventRecorder.attach; a backend without one cannot act.
    _recorder: EventRecorder | None = None

    @property
    def recorder(self) -> EventRecorder:
        """The game master's recorder this backend reports to (raises when it has none)."""
        return self._require_recorder()

    def _require_recorder(self) -> EventRecorder:
        if self._recorder is None:
            raise RuntimeError(
                f"{type(self).__name__} has no game master: backend actions run through "
                "a game master, which records them (attach a backend to an "
                "EventRecorder to use it on its own, e.g. in a test)."
            )
        return self._recorder

    @property
    def episode_index(self) -> int | None:
        """The engine's stamped episode, or ``None`` before stamping (or with no recorder)."""
        return None if self._recorder is None else self._recorder.episode

    def current_episode(self) -> int:
        """The engine's current episode index, 0 when unstamped.

        The seam turn-structured backends and observe components use to key
        per-round state without holding their own step counter.
        """
        return self.episode_index or 0

    def log_event(self, source_user: str, label: str, data: Mapping[str, Any]) -> None:
        """Record a committed event outside an ``@app_action`` (setup, seeding, a direct commit).

        Invoked actions are recorded for you; this is the public seam for every
        other commit point (an initializer's setup rows, a dispatcher that
        bypasses invoke, a round resolved at a step boundary).
        """
        self._log_action_event(source_user, label, dict(data))

    def _log_action_event(self, source_user: str, label: str, data: dict[str, Any]) -> None:
        """Report one committed event to the recorder (the single commit point).

        Call it (or the public :meth:`log_event`) only on a success path. ``label``
        names the action and ``source_user`` the actor: the structure every generic
        panel groups and attributes by. Marks this backend's innermost action in
        flight as recorded, so that action's automatic row is not written as well.
        """
        recorder = self._require_recorder()
        for owner, scope in reversed(_ACTION_LOG_SCOPES.get()):
            if owner == id(self):
                scope[0] = True
                break
        recorder.record(self, source_user, label, data)

    def replaying(self, episode: int | None) -> contextlib.AbstractContextManager[None]:
        """Re-execute already-logged actions without re-logging them (see the recorder)."""
        return self._require_recorder().replaying(episode)

    def iter_committed_events(
        self,
        *,
        labels: Collection[str] | None = None,
        agent: str | None = None,
        since_episode: int | None = None,
        before_episode: int | None = None,
        text_contains_any: Collection[str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Iterate this backend's committed events (commit order) matching every filter.

        Each record is ``{label, source_user, episode, data, backend}`` — one per
        committed action, matching the action log, so system/bookkeeping labels
        (``init_*``, recsys events) appear too; pass ``labels`` to scope to agent
        actions. Filters are conjunctive: ``labels`` keeps listed labels; ``agent``
        keeps one ``source_user``; ``since_episode``/``before_episode`` bound the
        episode (inclusive lower, exclusive upper — an unstamped event is excluded
        whenever either bound is set); ``text_contains_any`` keeps events whose
        authored text contains a needle (case-insensitive) — the payload paths of
        every ``*.text`` semantic field the class declares. Yielded records are
        copies. Commit order is scheduling-dependent under concurrent turns.
        """
        if self._recorder is None:
            return
        for event in self._recorder.iter_events(
            backend=self,
            labels=labels,
            agent=agent,
            since_episode=since_episode,
            before_episode=before_episode,
            text_contains_any=text_contains_any,
        ):
            yield {**event, "data": dict(event.get("data") or {})}

    def count_committed_events(
        self,
        *,
        labels: Collection[str] | None = None,
        agent: str | None = None,
        since_episode: int | None = None,
        before_episode: int | None = None,
        text_contains_any: Collection[str] | None = None,
    ) -> int:
        """Count this backend's committed events matching :meth:`iter_committed_events`'s filters."""
        if self._recorder is None:
            return 0
        return sum(
            1
            for _ in self._recorder.iter_events(
                backend=self,
                labels=labels,
                agent=agent,
                since_episode=since_episode,
                before_episode=before_episode,
                text_contains_any=text_contains_any,
            )
        )
