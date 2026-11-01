"""Self-describing run manifest.

Every run writes a single ``run_manifest.json`` at its output root so tools
(Studio, evaluators, notebooks) can load a run from one file instead of
re-discovering the artifact layout. The manifest points at artifacts rather
than duplicating them — ``effective_config.yaml`` stays the config record and
``sim_metrics.json`` the telemetry record.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Mapping
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from silisocs.environments.backends.event_semantics import resolve_event_semantics
from silisocs.environments.gm.base_game_master import named_backends
from silisocs.evaluations.action_events import (
    EVENT_STREAMS,
    RUN_ARTIFACT_FILES,
    resolve_stream_files,
)
from silisocs.evaluations.action_events import RUN_MANIFEST_FILENAME as MANIFEST_FILENAME
from silisocs.evaluations.vocabulary import HEALTH_COUNTERS, EventSemantics, RunStatus
from silisocs.runtime.io.atomic import write_json_atomic
from silisocs.runtime.provenance import environment_provenance

logger = logging.getLogger(__name__)

MANIFEST_SCHEMA_VERSION = 1

# Degraded-run counters surfaced as run health: iterate the live registry
# (evaluations.vocabulary.register_health_counter) at use time, never snapshot.


def _portable_event_semantics(value: Any) -> dict[str, Any] | None:
    """Normalize optional backend visual metadata without risking the manifest."""
    if isinstance(value, EventSemantics):
        value = {
            "roles": value.roles,
            "fields": value.fields,
            "labels": value.label_tags,
        }
    if not isinstance(value, Mapping):
        return None
    result: dict[str, Any] = {}
    for section, entries in value.items():
        if not isinstance(entries, Mapping):
            continue
        normalized: dict[str, list[str]] = {}
        for name, values in entries.items():
            if not isinstance(values, Collection) or isinstance(values, (str, bytes)):
                continue
            items = [str(item) for item in values]
            normalized[str(name)] = sorted(items) if section == "roles" else items
        if normalized:
            result[str(section)] = normalized
    return result or None


def _game_master_record(
    name: str, backend_type: str, backend: Any, output_dir: Path
) -> dict[str, Any]:
    """One backend's run record (one per backend of a GM with several; see ``named_backends``)."""
    visualizer = getattr(type(backend), "visualizer", None) if backend is not None else None
    db_path = getattr(backend, "db_path", None)
    event_semantics = (
        resolve_event_semantics(backend_type, type(backend)) if backend is not None else None
    )
    try:
        relative_db = (
            str(Path(db_path).resolve().relative_to(output_dir.resolve())) if db_path else None
        )
    except (OSError, ValueError):
        relative_db = str(db_path) if db_path else None
    return {
        "name": name,
        "backend_type": backend_type or None,
        "backend_class_path": (
            f"{type(backend).__module__}.{type(backend).__qualname__}"
            if backend is not None
            else None
        ),
        "supports_checkpoint_branching": bool(
            getattr(backend, "supports_checkpoint_branching", False)
        ),
        "database": relative_db,
        "visualizer": asdict(visualizer)
        if visualizer is not None and is_dataclass(visualizer)
        else None,
        "event_semantics": _portable_event_semantics(event_semantics),
    }


def backend_committed_nothing(backend: Any) -> bool:
    """Whether a backend recorded no committed action events.

    The committed-events mirror is the authoritative "did anything happen" signal;
    a backend whose actions bypass invoke-layer auto-logging and never call
    ``BackendApp.log_event`` runs to completion and leaves every analysis panel blank.
    Shared by the run-end warning
    (``run_record.warn_silent_backends``) and the persisted health block below so both
    judge silence identically.
    """
    counter = getattr(backend, "count_committed_events", None)
    if backend is None or not callable(counter):
        return False
    # No guard: swallowing a failure here would suppress the very NO-ACTION-EVENTS
    # warning this function computes, reporting a silent backend as healthy.
    return not counter()


def _silent_backend_names(game_masters: Collection[Any]) -> list[str]:
    """Names of game masters whose backend committed no structured action events.

    Persisting this into the health block means Studio's Run-health panel surfaces
    a run whose panels are blank because its backend produced no structured
    committed events — otherwise the panel reads all-green.
    """
    return [
        name or backend_type or "?"
        for gm in game_masters or []
        for name, backend_type, backend in named_backends(gm)
        if backend_committed_nothing(backend)
    ]


def build_run_manifest(
    *,
    output_dir: str | Path,
    status: RunStatus | str,
    error: str = "",
    meta: dict[str, Any] | None = None,
    counters: dict[str, int] | None = None,
    game_masters: list[Any] | None = None,
    project_root: str | Path | None = None,
    lineage: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the manifest payload for a finished (or failed) run.

    ``meta``/``counters`` are the run's telemetry meta and counter maps (the
    same data written to ``sim_metrics.json``); ``game_masters`` are the live
    GM objects, used only for their ``name``/``backend_type`` layout. ``status``
    must be a :class:`RunStatus` value (an unknown spelling raises).
    """
    out = Path(output_dir)
    meta = meta or {}
    counters = counters or {}
    # The index is derived from the one layout declaration (evaluations.action_events):
    # a root artifact is recorded when present; an event stream may be flat or
    # per-GM (<run>/<gm>/...), so the real files are recorded.
    artifacts: dict[str, Any] = {
        key: filename if (out / filename).exists() else None
        for key, filename in RUN_ARTIFACT_FILES.items()
    }
    for key in EVENT_STREAMS:
        artifacts[key] = [str(path.relative_to(out)) for path in resolve_stream_files(out, key)]

    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "status": RunStatus(status).value,
        "error": error or None,
        "scenario": meta.get("scenario"),
        "seed": meta.get("seed"),
        "num_agents": meta.get("num_agents"),
        "num_steps": meta.get("num_steps"),
        "llm_name": meta.get("llm_name"),
        # The resolved provider, not just the model name: a `provider=scripted`
        # (or `disabled`) run keeps the scenario's `sim.llm.name`, so llm_name
        # alone reads as if a real model answered.
        "llm_provider": meta.get("llm_provider"),
        # One record per backend, several for a GM with several.
        "game_masters": [
            _game_master_record(name, backend_type, backend, out)
            for gm in game_masters or []
            for name, backend_type, backend in named_backends(gm)
        ],
        "llm_usage": meta.get("llm_usage"),
        "health": {
            **{name: int(counters.get(name, 0)) for name in HEALTH_COUNTERS},
            "silent_backends": _silent_backend_names(game_masters or []),
        },
        "artifacts": artifacts,
        "provenance": environment_provenance(Path(project_root) if project_root else out),
        "lineage": dict(lineage) if lineage else None,
    }


def write_run_manifest(**kwargs: Any) -> Path | None:
    """Write ``run_manifest.json`` into the run's output directory.

    Never raises: the manifest is a convenience index and must not fail a run
    that already completed (or mask the real error of one that failed).
    """
    path = Path(kwargs["output_dir"]) / MANIFEST_FILENAME
    try:
        # Atomic: readers (Studio's catalog re-loads the run the moment this file's
        # stat changes) must never see a half-written manifest, especially at the
        # provisional->final rewrite.
        write_json_atomic(path, build_run_manifest(**kwargs), indent=2, default=str)
    except Exception:
        logger.warning("failed to write %s", MANIFEST_FILENAME, exc_info=True)
        return None
    return path


def mark_run_failed(output_dir: str | Path, reason: str) -> bool:
    """Rewrite a still-``running`` manifest as ``failed`` with ``reason`` as its error.

    For supervisors (Studio's job queue) whose run process died without writing
    its final record: without this the run lists as running forever. Returns
    ``False`` when there is no manifest or it is already terminal. An unreadable
    or malformed manifest raises (``OSError`` / ``ValueError``).
    """
    path = Path(output_dir) / MANIFEST_FILENAME
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    if not isinstance(manifest, dict):
        raise ValueError(f"{path} is not a JSON object")
    if manifest.get("status") != RunStatus.RUNNING:
        return False
    write_json_atomic(
        path, {**manifest, "status": RunStatus.FAILED.value, "error": reason}, indent=2
    )
    return True
