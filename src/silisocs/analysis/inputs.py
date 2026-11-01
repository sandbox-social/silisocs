"""Normalized, backend-neutral inputs for Python analysis panels."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, cast, overload

from silisocs.evaluations import content_refs
from silisocs.evaluations.content_refs import ContentRef
from silisocs.evaluations.normalize import is_agent_event
from silisocs.evaluations.run_artifact import RunArtifact
from silisocs.evaluations.vocabulary import EventSemantics

_UNSET = object()


@dataclass(frozen=True)
class Event:
    """One normalized committed backend action.

    ``is_agent`` is false for rows the runtime logged as the system actor (seed
    content, scheduled updates): world content panels keep them, activity counts
    read :meth:`EventFrame.agent_events` instead.
    """

    label: str
    actor: str
    episode: int
    data: Mapping[str, Any]
    backend_type: str
    gm_name: str
    tags: tuple[str, ...]
    _semantics: EventSemantics = field(repr=False, compare=False)
    is_agent: bool = True
    # The backend whose ids ``data`` holds (``content_refs.id_space``).
    id_space: str = ""

    def in_backend(self, wanted: str) -> bool:
        """Whether this event is in Environment ``wanted`` (a ``backend_select`` value).

        ``wanted`` is a backend type or, when two backends share one, a run-record
        name (``<gm>`` / ``<gm>.<backend>``); empty means every backend.
        """
        return not wanted or wanted in (self.backend_type, self._space)

    def field(self, name: str) -> Any:
        """Resolve a semantic field from this event's backend payload."""
        return self._semantics.value(self.data, name)

    def labels_for(self, name: str) -> frozenset[str]:
        """Return action labels assigned to a semantic tag."""
        return self._semantics.labels(name)

    @property
    def _space(self) -> str:
        return self.id_space or self.backend_type

    def created_ref(self) -> ContentRef | None:
        """The namespaced content this root/reply event created (see ``content_refs``)."""
        return content_refs.created_ref(self._semantics, self._space, self.label, self.data)

    def engaged_refs(self) -> tuple[ContentRef, ...]:
        """Candidate refs for the content this reply answers or reaction targets.

        :meth:`ContentIndex.engaged` resolves them against the run's content.
        """
        return content_refs.engaged_refs(self._semantics, self._space, self.label, self.data)


def backend_choices(artifact: Any) -> list[str]:
    """Return the run's backends as an Environment control offers them.

    Their types, unless two backends share one (two feeds of one game master, or
    two arms' game masters): then each backend's run-record name (``<gm>`` or
    ``<gm>.<backend>``, the rows' ``content_refs.id_space``), so each can be chosen.
    """
    if not isinstance(artifact, RunArtifact):
        return []
    records = [gm for gm in artifact.game_masters if gm.backend_type]
    types = [gm.backend_type for gm in records]
    if len(set(types)) == len(types):
        return types
    return [gm.name for gm in records]


def _key_value(event: Event, key: str | Callable[[Event], Hashable]) -> Hashable:
    if callable(key):
        return key(event)
    value = getattr(event, key) if hasattr(event, key) else event.field(key)
    if not isinstance(value, Hashable):
        raise TypeError(f"Event grouping key {key!r} produced an unhashable value")
    return value


class EventFrame:
    """Small immutable collection with the common event analysis operations."""

    def __init__(self, events: Iterable[Event] = ()) -> None:
        self._events = tuple(events)

    def __iter__(self) -> Iterator[Event]:
        return iter(self._events)

    def __len__(self) -> int:
        return len(self._events)

    @overload
    def __getitem__(self, item: int) -> Event: ...

    @overload
    def __getitem__(self, item: slice) -> EventFrame: ...

    def __getitem__(self, item: int | slice) -> Event | EventFrame:
        if isinstance(item, slice):
            return EventFrame(self._events[item])
        return self._events[item]

    def where(
        self,
        *,
        label: str | None | object = _UNSET,
        tag: str | None | object = _UNSET,
        actor: str | None | object = _UNSET,
        episode: int | None | object = _UNSET,
        pred: Callable[[Event], bool] | None | object = _UNSET,
    ) -> EventFrame:
        """Return matching events; omitted or explicit ``None`` means no filter."""

        def matches(event: Event) -> bool:
            if label not in (_UNSET, None) and event.label != str(label):
                return False
            if tag not in (_UNSET, None) and str(tag) not in event.tags:
                return False
            if actor not in (_UNSET, None) and event.actor != str(actor):
                return False
            if episode not in (_UNSET, None) and event.episode != cast(int, episode):
                return False
            if pred in (_UNSET, None):
                return True
            return bool(cast(Callable[[Event], bool], pred)(event))

        return EventFrame(event for event in self if matches(event))

    def agent_events(self) -> EventFrame:
        """Return only the events an agent performed (no system rows)."""
        return EventFrame(event for event in self if event.is_agent)

    def group_by(self, key: str | Callable[[Event], Hashable]) -> dict[Hashable, EventFrame]:
        """Group events by an attribute, semantic field, or callable."""
        grouped: dict[Hashable, list[Event]] = {}
        for event in self:
            grouped.setdefault(_key_value(event, key), []).append(event)
        return {value: EventFrame(events) for value, events in grouped.items()}

    def by_episode(self) -> dict[int, EventFrame]:
        """Group events by episode in ascending order."""
        grouped: dict[int, list[Event]] = {}
        for event in self:
            grouped.setdefault(event.episode, []).append(event)
        return {episode: EventFrame(grouped[episode]) for episode in sorted(grouped)}

    def count_by(self, key: str | Callable[[Event], Hashable]) -> Counter[Hashable]:
        """Count events by an attribute, semantic field, or callable."""
        return Counter(_key_value(event, key) for event in self)

    def values(self, field_name: str) -> list[Any]:
        """Resolve one semantic field for every event, preserving frame order."""
        return [event.field(field_name) for event in self]

    def to_pandas(self) -> Any:
        """Return a pandas DataFrame, importing pandas only when requested."""
        import pandas as pd  # noqa: PLC0415 - deliberately optional and lazy

        return pd.DataFrame(
            [
                {
                    "label": event.label,
                    "actor": event.actor,
                    "episode": event.episode,
                    "data": dict(event.data),
                    "backend_type": event.backend_type,
                    "gm_name": event.gm_name,
                    "tags": event.tags,
                    "is_agent": event.is_agent,
                }
                for event in self
            ]
        )


def event_frame(artifact: Any) -> EventFrame:
    """Return the artifact's cached normalized committed-action frame."""
    from silisocs.analysis.panels._shared import (
        _artifact_cache,
        backend_type_for_event,
        episode_of,
        event_semantics_for_event,
    )

    cache = _artifact_cache(artifact)
    cache_key = ("event_frame",)
    if cache_key in cache:
        return cache[cache_key]

    events: list[Event] = []
    for row in getattr(artifact, "actions", ()) or ():
        semantics = event_semantics_for_event(row, artifact)
        label = str(row.get("label") or "unknown")
        raw_data = row.get("data")
        data = dict(raw_data) if isinstance(raw_data, Mapping) else {}
        events.append(
            Event(
                label=label,
                actor=str(row.get("source_user") or "Unknown"),
                episode=episode_of(row),
                data=MappingProxyType(data),
                backend_type=backend_type_for_event(row, artifact),
                gm_name=str(row.get("gm_name") or ""),
                tags=semantics.tags_of(label),
                _semantics=semantics,
                is_agent=is_agent_event(row),
                id_space=content_refs.id_space(row),
            )
        )
    frame = EventFrame(events)
    cache[cache_key] = frame
    return frame


@dataclass(frozen=True)
class ContentIndex:
    """Who authored each piece of content, and the replies answering it.

    Keys are namespaced :data:`~silisocs.evaluations.content_refs.ContentRef`
    tuples, so backends with separate post/comment id spaces never collide.
    """

    owner: Mapping[ContentRef, str]
    replies: Mapping[ContentRef, tuple[Event, ...]]

    def engaged(self, event: Event) -> ContentRef | None:
        """The content this reply answers or reaction targets, resolved against the run."""
        return content_refs.resolve_ref(event.engaged_refs(), self.owner)


def content_index(frame: EventFrame) -> ContentIndex:
    """Index a frame's authored content (owners) and reply threads (in frame order)."""
    owner = {ref: event.actor for event in frame if (ref := event.created_ref()) is not None}
    replies: dict[ContentRef, list[Event]] = {}
    for event in frame:
        if "content.reply" in event.tags:
            parent = content_refs.resolve_ref(event.engaged_refs(), owner)
            if parent is not None:
                replies.setdefault(parent, []).append(event)
    return ContentIndex(
        owner=MappingProxyType(owner),
        replies=MappingProxyType({ref: tuple(events) for ref, events in replies.items()}),
    )


@dataclass(frozen=True)
class ProbeEvent:
    """One normalized response from the canonical probe event row."""

    probe: str
    agent: str
    episode: int
    anchor: str
    value: Any
    raw: Mapping[str, Any]


def probe_frame(artifact: Any) -> tuple[ProbeEvent, ...]:
    """Return cached normalized probe responses in artifact order."""
    from silisocs.analysis.panels._shared import _artifact_cache

    cache = _artifact_cache(artifact)
    cache_key = ("probe_frame",)
    if cache_key in cache:
        return cache[cache_key]

    events: list[ProbeEvent] = []
    for row in getattr(artifact, "probes", ()) or ():
        payload = row["data"]
        if not isinstance(payload, Mapping):
            raise TypeError("Probe event data must be a mapping.")
        events.append(
            ProbeEvent(
                probe=str(row["label"]),
                agent=str(row["source_user"]),
                episode=int(row["episode"]),
                anchor=str(row["anchor"]),
                value=payload["probe_return"],
                raw=MappingProxyType(dict(row)),
            )
        )
    result = tuple(events)
    cache[cache_key] = result
    return result
