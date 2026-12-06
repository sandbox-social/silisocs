"""A run's on-disk layout: its named artifact files and event-log streams.

:data:`RUN_ARTIFACT_FILES` and :data:`EVENT_STREAMS` are the one declaration of
what a run directory holds, keyed by the ``run_manifest.json`` artifact keys.
The manifest writer indexes from them and :class:`~silisocs.evaluations.run_artifact.RunArtifact`
reads through them, so no consumer spells a filename itself.

Single-GM runs keep a flat ``<run>/action_events.jsonl``. Multi-GM runs isolate
each game master's log under ``<run>/<gm_name>/action_events.jsonl`` so same-type
game masters do not clobber one another (see the checkpoint isolation logic in
``runtime.construction.game_masters``). Evaluation and analysis must therefore
read every per-GM log, not just the flat root file.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path

# A run root is the directory holding its manifest (per-GM subfolders never do).
RUN_MANIFEST_FILENAME = "run_manifest.json"
# Written by the study runner beside a run it finished (resume skips it).
RUN_COMPLETE_MARKER = "RUN_COMPLETE.json"
ACTION_EVENTS_FILENAME = "action_events.jsonl"
EXPOSURE_EVENTS_FILENAME = "exposure_events.jsonl"
PROBE_EVENTS_FILENAME = "probe_events.jsonl"
HARNESS_EVENTS_FILENAME = "harness_events.jsonl"

# Manifest artifact key -> the single file (or directory) it names at the run root.
RUN_ARTIFACT_FILES: dict[str, str] = {
    "effective_config": "effective_config.yaml",
    "sim_metrics": "sim_metrics.json",
    "run_stats": "run_stats.log",
    "prompts_and_responses": "prompts_and_responses.jsonl",
    "checkpoints": "checkpoints",
    # The live interventions the run applied (Studio's Intervene panel), in order.
    # The record the run writes (simulation_engines.control.LIVE_INTERVENTIONS_FILE),
    # spelled here so run readers never import the engine package.
    "live_interventions": "live_interventions.jsonl",
    # What in-place resumes moved out of the working files: one folder per resume,
    # ``step_<N>_<UTC time>/``, holding the removed rows at their run-relative paths
    # (two levels down, so no stream resolver takes it for a game master's folder).
    "abandoned_timelines": "abandoned_timelines",
}


def resolve_event_files(run_dir: str | Path, filename: str) -> list[Path]:
    """Return the per-run event-log file(s) named ``filename`` for a run directory.

    Returns the flat ``<run>/<filename>`` when present (single-GM), else the
    per-GM ``<run>/<gm_name>/<filename>`` files (sorted by name) for multi-GM
    runs. Returns an empty list when no such log exists.
    """
    run = Path(run_dir)
    root = run / filename
    if root.is_file():
        return [root]
    return sorted(p for p in run.glob(f"*/{filename}") if p.is_file())


def resolve_action_event_files(run_dir: str | Path) -> list[Path]:
    """Return the action-event log file(s) for a run directory (see resolve_event_files)."""
    return resolve_event_files(run_dir, ACTION_EVENTS_FILENAME)


def resolve_exposure_event_files(run_dir: str | Path) -> list[Path]:
    """Return the exposure-event log file(s) for a run directory (see resolve_event_files)."""
    return resolve_event_files(run_dir, EXPOSURE_EVENTS_FILENAME)


def resolve_probe_event_files(run_dir: str | Path) -> list[Path]:
    """Return the probe-event log file(s) for a run directory (see resolve_event_files).

    Probe logs are written at the run root (the probe runner is engine-level,
    not per-GM), so this normally returns the flat file; the resolver keeps
    probe discovery uniform with the action/exposure logs.
    """
    return resolve_event_files(run_dir, PROBE_EVENTS_FILENAME)


def resolve_harness_event_files(run_dir: str | Path) -> list[Path]:
    """Return the harness-event log file(s) for a run directory (see resolve_event_files).

    Harness events are written at the backend layer, so they follow the same flat
    (single-GM) vs per-GM ``<gm_name>/`` layout as action/exposure logs.
    """
    return resolve_event_files(run_dir, HARNESS_EVENTS_FILENAME)


# The run's event streams, in one place: manifest artifact key -> log filename.
# Every consumer derives from this — the manifest's artifact index, RunArtifact's
# stream accessors, the live-run resolvers below, Panel ``requires`` validation,
# and the exploration stream tables — so adding a stream is one entry here.
EVENT_STREAMS: dict[str, str] = {
    "action_events": ACTION_EVENTS_FILENAME,
    "exposure_events": EXPOSURE_EVENTS_FILENAME,
    "probe_events": PROBE_EVENTS_FILENAME,
    "harness_events": HARNESS_EVENTS_FILENAME,
}


def stream_name(key: str) -> str:
    """The short stream name of an EVENT_STREAMS key (``action_events`` -> ``action``)."""
    return key.removesuffix("_events")


def resolve_stream_files(run_dir: str | Path, key: str) -> list[Path]:
    """Return the live log file(s) of the EVENT_STREAMS stream ``key`` for a run."""
    return resolve_event_files(run_dir, EVENT_STREAMS[key])


# Manifest artifact key -> live resolver: the map RunArtifact uses to discover
# a RUNNING run's stream files (its provisional manifest's artifact list is a
# stale launch-time snapshot). Derived from EVENT_STREAMS.
LIVE_STREAM_RESOLVERS: dict[str, Callable[[str | Path], list[Path]]] = {
    key: partial(resolve_event_files, filename=filename) for key, filename in EVENT_STREAMS.items()
}


def is_run_dir(path: str | Path) -> bool:
    """Whether ``path`` is a run root (it holds ``run_manifest.json``)."""
    return (Path(path) / RUN_MANIFEST_FILENAME).is_file()
