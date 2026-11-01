"""Event, entity, series, relationship and evidence queries."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from silisocs.analysis.exploration.cache import _cached_query, _recorded_streams
from silisocs.analysis.exploration.state import (
    _STREAMS,
    ExplorationQuery,
    _cursor,
    _cursor_offset,
)
from silisocs.analysis.panels._shared import (
    environment_of,
    event_semantics_for_event,
    in_backend,
)
from silisocs.evaluations.content_refs import id_space
from silisocs.evaluations.run_artifact import RunArtifact


def _episode(row: Mapping[str, Any]) -> int:
    try:
        return int(row.get("episode", 0))
    except (TypeError, ValueError):
        return 0


def _event_tags(stream: str, row: Mapping[str, Any], artifact: RunArtifact) -> tuple[str, ...]:
    if stream != "action":
        raw = row.get("tags")
        return tuple(str(value) for value in raw) if isinstance(raw, (list, tuple)) else ()
    label = str(row.get("label") or "")
    return event_semantics_for_event(dict(row), artifact).tags_of(label)


def _matches(
    stream: str,
    row: Mapping[str, Any],
    artifact: RunArtifact,
    query: ExplorationQuery,
) -> bool:
    episode = _episode(row)
    label = str(row.get("label") or "")
    actor = str(row.get("source_user") or "")
    backend_type = str(row.get("backend_type") or "")
    tags = _event_tags(stream, row, artifact)
    return not (
        (query.start is not None and episode < query.start)
        or (query.end is not None and episode > query.end)
        or (query.labels and label not in query.labels)
        or (query.actors and actor not in query.actors)
        or (
            query.backend_types
            and not any(in_backend(backend_type, id_space(row), w) for w in query.backend_types)
        )
        or (query.tags and not set(query.tags) <= set(tags))
    )


def _iter_events(
    artifact: RunArtifact, query: ExplorationQuery
) -> Iterable[tuple[str, int, Mapping[str, Any]]]:
    streams = query.streams or _recorded_streams(artifact)
    for stream in streams:
        for index, row in enumerate(artifact.iter_events(_STREAMS[stream])):
            if _matches(stream, row, artifact, query):
                yield stream, index, row


def query_events(artifact: RunArtifact, query: ExplorationQuery) -> dict[str, Any]:
    """Return a stable cursor page without materializing every event stream."""
    return _cached_query(artifact, "events", query, lambda: _query_events(artifact, query))


def _query_events(artifact: RunArtifact, query: ExplorationQuery) -> dict[str, Any]:
    offset = _cursor_offset(query.cursor)
    selected: list[dict[str, Any]] = []
    matched = 0
    has_more = False
    for stream, index, row in _iter_events(artifact, query):
        if matched < offset:
            matched += 1
            continue
        if len(selected) >= query.limit:
            has_more = True
            break
        tags = _event_tags(stream, row, artifact)
        selected.append(
            {
                "id": f"{stream}:{index}",
                "stream": stream,
                "episode": _episode(row),
                "label": str(row.get("label") or stream),
                "actor": str(row.get("source_user") or ""),
                "backend_type": str(row.get("backend_type") or ""),
                "gm_name": str(row.get("gm_name") or ""),
                # What the Environment filter calls this row's backend.
                "environment": environment_of(
                    artifact, str(row.get("backend_type") or ""), id_space(row)
                ),
                "tags": list(tags),
                "data": row.get("data") if isinstance(row.get("data"), Mapping) else {},
            }
        )
        matched += 1
    next_offset = offset + len(selected)
    return {
        "items": selected,
        "next_cursor": _cursor(next_offset) if has_more else None,
        "has_more": has_more,
    }


def query_entities(artifact: RunArtifact, query: ExplorationQuery) -> dict[str, Any]:
    """Aggregate actors from the selected event streams into a cursor page."""
    return _cached_query(artifact, "entities", query, lambda: _query_entities(artifact, query))


def _query_entities(artifact: RunArtifact, query: ExplorationQuery) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    labels: dict[str, Counter[str]] = defaultdict(Counter)
    for stream, _, row in _iter_events(artifact, query):
        actor = str(row.get("source_user") or "")
        if not actor:
            continue
        counts[actor] += 1
        labels[actor][str(row.get("label") or stream)] += 1
    entities = [
        {
            "id": actor,
            "name": actor,
            "event_count": count,
            "top_labels": [label for label, _ in labels[actor].most_common(3)],
        }
        for actor, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]
    offset = _cursor_offset(query.cursor)
    page = entities[offset : offset + query.limit]
    has_more = offset + len(page) < len(entities)
    return {
        "items": page,
        "next_cursor": _cursor(offset + len(page)) if has_more else None,
        "has_more": has_more,
        "total": len(entities),
    }


def query_series(artifact: RunArtifact, query: ExplorationQuery) -> dict[str, Any]:
    """Count matching events by episode and open label for the Pulse scene."""
    return _cached_query(artifact, "series", query, lambda: _query_series(artifact, query))


def _query_series(artifact: RunArtifact, query: ExplorationQuery) -> dict[str, Any]:
    counts: dict[str, Counter[int]] = defaultdict(Counter)
    episodes: set[int] = set()
    for stream, _, row in _iter_events(artifact, query):
        episode = _episode(row)
        label = str(row.get("label") or stream)
        counts[label][episode] += 1
        episodes.add(episode)
    domain = sorted(episodes)
    return {
        "episodes": domain,
        "series": [
            {
                "id": label,
                "label": label,
                "values": [episode_counts[episode] for episode in domain],
            }
            for label, episode_counts in sorted(counts.items())
        ],
    }


# Roles a backend declares outright when an event names its target actor. Using
# only these (never reply/reaction thread reconstruction) keeps the relationship
# query backend-neutral: any backend mapping its labels to these open roles gets a
# graph, with no content-owner bookkeeping.
_DIRECT_EDGE_ROLES = frozenset({"network.follow", "interaction.directed"})


def _direct_edges(
    artifact: RunArtifact, query: ExplorationQuery
) -> tuple[Counter[str], Counter[tuple[str, str, str]]]:
    nodes: Counter[str] = Counter()
    edges: Counter[tuple[str, str, str]] = Counter()
    for stream, _, row in _iter_events(artifact, query):
        if stream != "action":
            continue
        source = str(row.get("source_user") or "")
        if not source:
            continue
        nodes[source] += 1
        semantics = event_semantics_for_event(dict(row), artifact)
        tags = set(semantics.tags_of(str(row.get("label") or "")))
        if not (_DIRECT_EDGE_ROLES & tags):
            continue
        kind = "follow" if "network.follow" in tags else "interaction"
        raw_data = row.get("data")
        data = raw_data if isinstance(raw_data, Mapping) else {}
        target = semantics.value(data, "network.target_actor")
        if target is None:
            continue
        nodes[str(target)] += 0  # ensure the target is a node even if it never acts
        edges[(source, str(target), kind)] += 1
    return nodes, edges


def has_relationships(roles: Iterable[str]) -> bool:
    """Whether a run's declared semantic roles can form a directed actor graph."""
    return bool(_DIRECT_EDGE_ROLES & frozenset(roles))


def query_relationships(artifact: RunArtifact, query: ExplorationQuery) -> dict[str, Any]:
    """Return the directed actor→actor graph a backend declares through open roles."""
    return _cached_query(
        artifact, "relationships", query, lambda: _query_relationships(artifact, query)
    )


def _query_relationships(artifact: RunArtifact, query: ExplorationQuery) -> dict[str, Any]:
    nodes, edges = _direct_edges(artifact, query)
    return {
        "directed": True,
        "nodes": [
            {"id": name, "event_count": count}
            for name, count in sorted(nodes.items(), key=lambda item: (-item[1], item[0]))
        ],
        "edges": [
            {"source": source, "target": target, "kind": kind, "weight": weight}
            for (source, target, kind), weight in sorted(edges.items())
        ],
    }


def _entity_neighbors(
    artifact: RunArtifact, query: ExplorationQuery, entity: str
) -> dict[str, Any]:
    _, edges = _direct_edges(artifact, query)
    out = Counter[str]()
    incoming = Counter[str]()
    for (source, target, _), weight in edges.items():
        if source == entity:
            out[target] += weight
        if target == entity:
            incoming[source] += weight
    top = lambda counter: [name for name, _ in counter.most_common(5)]  # noqa: E731
    return {"out": top(out), "in": top(incoming)}


def query_evidence(
    artifact: RunArtifact,
    query: ExplorationQuery,
    *,
    entity: str | None = None,
    episode: int | None = None,
) -> dict[str, Any]:
    """Return deterministic, deep-linkable evidence for the current selection.

    Every item names its own ``refs`` — exploration query params a client turns
    into a shareable URL — so an observation always points back at the episode,
    actor, or filter that produced it. No item is ever LLM-generated.
    """
    items: list[dict[str, Any]] = []
    for name, value in (artifact.health or {}).items():
        if value:
            items.append(
                {
                    "kind": "health",
                    "title": name.replace("_", " "),
                    "detail": f"{value} recorded",
                    "refs": [],
                }
            )
    if entity:
        activity = sum(1 for _, _, row in _iter_events(artifact, query) if _actor(row) == entity)
        items.append(
            {
                "kind": "entity",
                "title": entity,
                "detail": f"{activity} attributed events in view",
                "refs": [{"label": "Focus this actor", "params": {"actor": [entity]}}],
            }
        )
        responses = [
            {"probe": str(row.get("label") or ""), "value": _probe_value(row)}
            for row in artifact.iter_probes()
            if _actor(row) == entity and _within_window(row, query)
        ]
        if responses:
            latest = {row["probe"]: row["value"] for row in responses}  # last write per probe
            items.append(
                {
                    "kind": "probe",
                    "title": f"{len(responses)} probe responses",
                    "detail": "; ".join(f"{name}: {value}" for name, value in latest.items())[:200],
                    "refs": [],
                }
            )
        neighbors = _entity_neighbors(artifact, query, entity)
        if neighbors["out"] or neighbors["in"]:
            items.append(
                {
                    "kind": "relationship",
                    "title": "Connections",
                    "detail": _neighbor_detail(neighbors),
                    "refs": [
                        {"label": name, "params": {"actor": [name]}}
                        for name in dict.fromkeys(neighbors["out"] + neighbors["in"])
                    ],
                }
            )
    if episode is not None:
        window = ExplorationQuery(
            start=episode,
            end=episode,
            labels=query.labels,
            tags=query.tags,
            actors=query.actors,
            backend_types=query.backend_types,
            streams=query.streams,
        )
        labels = Counter[str]()
        volume = 0
        for stream, _, row in _iter_events(artifact, window):
            labels[str(row.get("label") or stream)] += 1
            volume += 1
        items.append(
            {
                "kind": "interval",
                "title": f"Episode {episode}",
                "detail": f"{volume} events · "
                + ", ".join(f"{name}: {count}" for name, count in labels.most_common(4)),
                "refs": [
                    {"label": "Isolate episode", "params": {"start": episode, "end": episode}}
                ],
            }
        )
    return {"items": items, "focus": {"entity": entity, "episode": episode}}


def _within_window(row: Mapping[str, Any], query: ExplorationQuery) -> bool:
    """Whether a row's episode falls inside the query's time window."""
    episode = _episode(row)
    if query.start is not None and episode < query.start:
        return False
    return not (query.end is not None and episode > query.end)


def _actor(row: Mapping[str, Any]) -> str:
    return str(row.get("source_user") or "")


def _probe_value(row: Mapping[str, Any]) -> Any:
    data = row.get("data")
    if isinstance(data, Mapping) and "probe_return" in data:
        return data["probe_return"]
    return data


def _neighbor_detail(neighbors: Mapping[str, list[str]]) -> str:
    parts = []
    if neighbors["out"]:
        parts.append("→ " + ", ".join(neighbors["out"]))
    if neighbors["in"]:
        parts.append("← " + ", ".join(neighbors["in"]))
    return " · ".join(parts)
