"""Fingerprint-keyed query cache."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from silisocs.analysis.exploration.state import _STREAMS
from silisocs.analysis.panels._shared import (
    run_semantic_roles,
)
from silisocs.evaluations.run_artifact import RunArtifact


def _stream_files(artifact: RunArtifact, stream: str) -> list[Path]:
    return artifact.event_files(_STREAMS[stream])


def _recorded_streams(artifact: RunArtifact) -> tuple[str, ...]:
    return tuple(stream for stream in _STREAMS if _stream_files(artifact, stream))


def _paths_fingerprint(paths: Iterable[Path]) -> str:
    parts = []
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        parts.append((str(path), stat.st_size, stat.st_mtime_ns))
    payload = json.dumps(parts, separators=(",", ":")).encode()
    return hashlib.blake2b(payload, digest_size=12).hexdigest()


def _artifact_fingerprint(artifact: RunArtifact) -> str:
    """Fingerprint the event files the queries read (live-resolved; see _STREAMS)."""
    return _paths_fingerprint(
        sorted(path for stream in _STREAMS for path in _stream_files(artifact, stream))
    )


# One shared, bounded memo for the heavy artifact queries. The key includes the
# artifact fingerprint (event-file sizes + mtimes) AND the run's semantic-role set,
# so a completed run answers a repeated cross-filter from cache while a live run
# growing on disk — or a change to the manifest's label→role mapping — invalidates
# itself. ``ExplorationQuery`` is a frozen dataclass, hence hashable as part of the
# key. Cached results are SHARED across callers and MUST be treated as read-only.
_QUERY_CACHE: dict[tuple[Any, ...], Any] = {}
_QUERY_CACHE_ORDER: list[tuple[Any, ...]] = []
_QUERY_CACHE_LOCK = threading.Lock()
_QUERY_CACHE_MAX = 256


def _cached_query(artifact: RunArtifact, kind: str, query: Any, compute: Any) -> Any:
    key = (
        artifact.run_dir.as_posix(),
        _artifact_fingerprint(artifact),
        run_semantic_roles(artifact),
        kind,
        query,
    )
    with _QUERY_CACHE_LOCK:
        if key in _QUERY_CACHE:
            return _QUERY_CACHE[key]
    result = compute()
    with _QUERY_CACHE_LOCK:
        if key not in _QUERY_CACHE:
            _QUERY_CACHE[key] = result
            _QUERY_CACHE_ORDER.append(key)
            while len(_QUERY_CACHE_ORDER) > _QUERY_CACHE_MAX:
                _QUERY_CACHE.pop(_QUERY_CACHE_ORDER.pop(0), None)
    return result
