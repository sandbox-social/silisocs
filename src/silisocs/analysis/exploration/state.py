"""Query and navigation state shared by every exploration surface."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from silisocs.evaluations.action_events import EVENT_STREAMS, stream_name

ScopeKind = Literal["run", "study"]

# Short stream name ("action") -> EVENT_STREAMS key ("action_events"). Files are
# resolved through the artifact, never the manifest's artifact list: a running
# run's provisional manifest predates the streams it creates later.
_STREAMS = {stream_name(key): key for key in EVENT_STREAMS}


def _values(params: Mapping[str, Any], key: str) -> tuple[str, ...]:
    getter = getattr(params, "getlist", None)
    raw = getter(key) if callable(getter) else params.get(key, ())
    values = raw if isinstance(raw, (list, tuple)) else (raw,)
    return tuple(str(value).strip() for value in values if str(value or "").strip())


def _scalar(params: Mapping[str, Any], key: str) -> Any:
    raw = params.get(key)
    return raw[-1] if isinstance(raw, (list, tuple)) and raw else raw


def _integer(params: Mapping[str, Any], key: str) -> int | None:
    raw = _scalar(params, key)
    if raw in (None, ""):
        return None
    try:
        return int(str(raw))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be an integer") from exc


@dataclass(frozen=True)
class ExplorationState:
    """One serializable navigation state shared by every exploration surface."""

    scope_kind: ScopeKind
    scope_ids: tuple[str, ...]
    lens: str = "pulse"
    scene: str | None = None
    time_start: int | None = None
    time_end: int | None = None
    entity_ids: tuple[str, ...] = ()
    event_ids: tuple[str, ...] = ()
    cohort_ids: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    actors: tuple[str, ...] = ()
    backend_types: tuple[str, ...] = ()
    comparison_dimension: str | None = None
    comparison_baseline: str | None = None

    @classmethod
    def from_query(
        cls,
        scope_kind: ScopeKind,
        scope_ids: Sequence[str],
        params: Mapping[str, Any],
    ) -> ExplorationState:
        """Parse state from URL query parameters without knowing any backend."""
        lens = str(_scalar(params, "lens") or "pulse").strip()
        return cls(
            scope_kind=scope_kind,
            scope_ids=tuple(str(value) for value in scope_ids),
            lens=lens,
            scene=str(_scalar(params, "scene") or "").strip() or None,
            time_start=_integer(params, "start"),
            time_end=_integer(params, "end"),
            entity_ids=_values(params, "entity"),
            event_ids=_values(params, "event"),
            cohort_ids=_values(params, "cohort"),
            labels=_values(params, "label"),
            tags=_values(params, "tag"),
            actors=_values(params, "actor"),
            backend_types=_values(params, "backend_type"),
            comparison_dimension=str(_scalar(params, "compare") or "").strip() or None,
            comparison_baseline=str(_scalar(params, "baseline") or "").strip() or None,
        )

    def query_items(self) -> list[tuple[str, str]]:
        """Return canonical URL query items, omitting default and empty values."""
        items: list[tuple[str, str]] = []
        if self.lens != "pulse":
            items.append(("lens", self.lens))
        scalar_values = (
            ("scene", self.scene),
            ("start", self.time_start),
            ("end", self.time_end),
            ("compare", self.comparison_dimension),
            ("baseline", self.comparison_baseline),
        )
        items.extend((key, str(value)) for key, value in scalar_values if value is not None)
        list_values = (
            ("entity", self.entity_ids),
            ("event", self.event_ids),
            ("cohort", self.cohort_ids),
            ("label", self.labels),
            ("tag", self.tags),
            ("actor", self.actors),
            ("backend_type", self.backend_types),
        )
        for key, values in list_values:
            items.extend((key, value) for value in values)
        return items

    def to_dict(self) -> dict[str, Any]:
        """Return the nested public state contract consumed by browser clients."""
        return {
            "scope": {"kind": self.scope_kind, "ids": list(self.scope_ids)},
            "time": {"start": self.time_start, "end": self.time_end},
            "selection": {
                "entity_ids": list(self.entity_ids),
                "event_ids": list(self.event_ids),
                "cohort_ids": list(self.cohort_ids),
            },
            "filters": {
                "labels": list(self.labels),
                "tags": list(self.tags),
                "actors": list(self.actors),
                "backend_types": list(self.backend_types),
            },
            "comparison": {
                "dimension": self.comparison_dimension,
                "baseline": self.comparison_baseline,
            },
            "lens": {"name": self.lens, "scene": self.scene},
        }


@dataclass(frozen=True)
class ExplorationQuery:
    """Filters and paging shared by event, entity, and series queries."""

    start: int | None = None
    end: int | None = None
    labels: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    actors: tuple[str, ...] = ()
    backend_types: tuple[str, ...] = ()
    streams: tuple[str, ...] = ()
    cursor: str | None = None
    limit: int = 100

    @classmethod
    def from_mapping(cls, params: Mapping[str, Any]) -> ExplorationQuery:
        """Parse an HTTP-style mapping and bound its page size."""
        streams = _values(params, "stream")
        unknown = set(streams) - set(_STREAMS)
        if unknown:
            raise ValueError(f"Unknown event streams: {', '.join(sorted(unknown))}")
        try:
            limit = int(str(_scalar(params, "limit") or 100))
        except (TypeError, ValueError) as exc:
            raise ValueError("limit must be an integer") from exc
        return cls(
            start=_integer(params, "start"),
            end=_integer(params, "end"),
            labels=_values(params, "label"),
            tags=_values(params, "tag"),
            actors=_values(params, "actor"),
            backend_types=_values(params, "backend_type"),
            streams=streams,
            cursor=str(_scalar(params, "cursor") or "").strip() or None,
            limit=max(1, min(limit, 500)),
        )


def _cursor_offset(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode())
        offset = int(payload["offset"])
    except (
        binascii.Error,
        KeyError,
        TypeError,
        UnicodeDecodeError,
        ValueError,
        json.JSONDecodeError,
    ) as exc:
        raise ValueError("Invalid exploration cursor") from exc
    if offset < 0:
        raise ValueError("Invalid exploration cursor")
    return offset


def _cursor(offset: int) -> str:
    raw = json.dumps({"offset": offset}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")
