"""Incremental reads of a job's live files, turned into Studio's SSE events.

One :class:`JobEventTail` follows one job: each :meth:`JobEventTail.poll` reads
only what was appended since the previous poll (process log, per-stream event
logs, the runner's ``run_events.jsonl``) and returns the events that changed.
The labels those events carry are the same functions the server-rendered Watch
ribbon uses, so the page and the live stream never disagree on wording.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from silisocs.evaluations.action_events import EVENT_STREAMS as _STREAM_KEYS
from silisocs.evaluations.action_events import resolve_stream_files, stream_name
from silisocs.evaluations.run_artifact import load_run
from silisocs.runtime.execution.run_events import RUN_EVENTS_FILENAME
from silisocs.studio.jobs.store import TERMINAL_STATUSES, JobStore

# Short stream name the SSE events carry ("action", ...) -> its EVENT_STREAMS key.
_STREAMS = {stream_name(key): key for key in _STREAM_KEYS}
EVENT_STREAMS = tuple(_STREAMS)

# Re-discovering event-log files stats the filesystem far more than the
# incremental byte reads do, so it runs on this cadence, not every poll.
_EVENT_DISCOVERY_INTERVAL_SECONDS = 3.0
# At most this much process log per poll, so a client resuming far behind (or
# from the start of a huge log) catches up over several polls, never at once.
_LOG_CHUNK_BYTES = 256 * 1024


def episode_label(step: int, total: int | None, *, finished: bool) -> str:
    """Watch wording for a 0-based episode index (shown 1-based)."""
    count = f"{step + 1}/{total}" if total else f"{step + 1}"
    return f"Episode {count} {'complete' if finished else 'running'}"


def growth_label(stream: str, count: int, sources: dict[str, int] | None = None) -> str:
    """Watch wording for an event count, with the per-GM breakdown when there is one."""
    noun = "action" if stream == "action" else f"{stream} event"
    label = f"{count:,} {noun}{'' if count == 1 else 's'}"
    named = [(name, value) for name, value in (sources or {}).items() if name]
    if len(named) > 1:
        label += " (" + " · ".join(f"{name} {value}" for name, value in named) + ")"
    return label


def tail_text(path: str | Path, max_bytes: int = 256 * 1024) -> tuple[list[str], int]:
    """The last complete lines of a text log (at most ``max_bytes``) and its size.

    The size is the byte offset a live stream resumes from, so a page that
    renders this tail and then attaches the stream shows every line once.
    """
    try:
        with Path(path).open("rb") as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - max_bytes))
            data = handle.read()
    except OSError:
        return [], 0
    lines = data.decode("utf-8", errors="replace").splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]  # the first line was cut mid-way
    return lines, size


def _tail_jsonl(path: Path, position: int) -> tuple[list[dict[str, Any]], int]:
    """Read the complete JSONL records appended to ``path`` past byte ``position``.

    Stops at the first partial line so a half-written record is re-read whole
    next time, and restarts from zero when the file shrank. An unreadable file
    yields no rows and the offset unchanged.
    """
    rows: list[dict[str, Any]] = []
    try:
        if path.stat().st_size < position:
            position = 0
        with path.open("rb") as handle:
            handle.seek(position)
            while raw_line := handle.readline():
                if not raw_line.endswith(b"\n"):
                    break
                position = handle.tell()
                try:
                    row = json.loads(raw_line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        pass
    return rows, position


def _read_event_growth(
    paths: list[Path], positions: dict[Path, int], root: Path
) -> tuple[dict[str, int], int]:
    """Count records appended to ``paths`` since the previous call.

    Returns growth keyed by source — the log's directory name below ``root``
    (a GM, or a study replicate), "" for a root-level log — plus the latest
    episode index seen.
    """
    growth: dict[str, int] = {}
    latest_step = -1
    for path in paths:
        source = "" if path.parent == root else path.parent.relative_to(root).as_posix()
        rows, positions[path] = _tail_jsonl(path, positions.get(path, 0))
        for row in rows:
            growth[source] = growth.get(source, 0) + 1
            episode = row.get("episode")
            if isinstance(episode, int):
                latest_step = max(latest_step, episode)
    return growth, latest_step


def _event_stream_files(root: Path, stream: str, *, nested_runs: bool = False) -> list[Path]:
    """A run's live logs of one stream; every replicate's for a study root."""
    key = _STREAMS[stream]
    if not nested_runs:
        return resolve_stream_files(root, key)
    from silisocs.studio.catalog import run_directories  # noqa: PLC0415

    return [
        path for run in sorted(run_directories(root)) for path in resolve_stream_files(run, key)
    ]


def checkpoint_finished_step(root: Path) -> int:
    """Highest episode index proven complete by a saved per-step checkpoint.

    Legacy fallback for runs predating ``run_events.jsonl``: a saved
    ``step_N_checkpoint.json`` proves episode ``N-1`` finished, which the event
    streams alone cannot show for a run HOLDING at an episode boundary.
    """
    from silisocs.runtime.checkpointing import latest_checkpoint_step  # noqa: PLC0415

    latest = latest_checkpoint_step(root)
    return latest - 1 if latest >= 0 else -1


class JobEventTail:
    """Follow one job's log and artifacts; ``poll`` returns the events since last time."""

    def __init__(self, store: JobStore, job_id: str, *, log_offset: int = 0) -> None:
        self._store = store
        self._job = store.get(job_id)  # KeyError for an unknown job
        self._log_offset = max(0, log_offset)
        self._status: str | None = None
        self._output: str | None = None
        self._total_steps: int | None = None
        self._counts: dict[str, dict[str, int]] = {}
        self._positions: dict[Path, int] = {}
        self._files: dict[str, list[Path]] = {}
        self._last_discovery = float("-inf")
        self._latest_step = -1
        self._run_events_position = 0
        self._has_runner_steps = False
        self._started = -1
        self._finished = -1
        self.done = False

    def poll(self) -> list[dict[str, Any]]:
        """The events since the previous poll, each with an ``id``: the log offset it follows.

        Resuming a stream at an event's id (``log_offset``) replays no log line
        before it and skips none after it.
        """
        job = self._job = self._store.get(self._job.id)
        terminal = job.status in TERMINAL_STATUSES
        events: list[dict[str, Any]] = []
        if job.status != self._status:
            self._status = job.status
            events.append({"event": "status_changed", "data": {"status": job.status}})
        if job.output_dir and job.output_dir != self._output:
            self._output = job.output_dir
            events.append({"event": "output_discovered", "data": {"output_dir": job.output_dir}})
        for item in events:
            item["id"] = self._log_offset
        log_events, log_drained = self._log_lines(flush=terminal)
        events.extend(log_events)
        tail_start = len(events)
        if job.output_dir:
            root = Path(job.output_dir)
            events.extend(self._artifact_growth(root, force_discovery=terminal))
            if job.kind == "run":
                events.extend(self._step_boundaries(root))
        if terminal and log_drained:
            if self._started >= 0 and self._finished < self._started:
                events.append(self._step("step_finished", self._started))
            events.append(
                {"event": "done", "data": {"status": job.status, "exit_code": job.exit_code}}
            )
            self.done = True
        for item in events[tail_start:]:
            item["id"] = self._log_offset
        return events

    def _log_lines(self, *, flush: bool) -> tuple[list[dict[str, Any]], bool]:
        """Log lines past the offset, and whether the log has been read to its end.

        A trailing partial line is held back until it completes, or the final flush.
        """
        try:
            with Path(self._job.log_path).open("rb") as handle:
                size = handle.seek(0, 2)
                handle.seek(self._log_offset)
                data = handle.read(_LOG_CHUNK_BYTES)
        except OSError:
            return [], True
        final = flush and self._log_offset + len(data) >= size
        if b"\n" in data and not final:
            data = data[: data.rfind(b"\n") + 1]
        elif not final and len(data) < _LOG_CHUNK_BYTES:
            data = b""  # only a partial line so far
        events = []
        for raw in data.splitlines(keepends=True):
            self._log_offset += len(raw)
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            events.append({"event": "log_line", "data": {"line": line}, "id": self._log_offset})
        return events, self._log_offset >= size

    def _artifact_growth(self, root: Path, *, force_discovery: bool) -> list[dict[str, Any]]:
        now = time.monotonic()
        if force_discovery or now - self._last_discovery >= _EVENT_DISCOVERY_INTERVAL_SECONDS:
            nested = self._job.kind == "study_run"
            self._files = {
                stream: _event_stream_files(root, stream, nested_runs=nested)
                for stream in EVENT_STREAMS
            }
            self._last_discovery = now
        events = []
        for stream in EVENT_STREAMS:
            growth, stream_step = _read_event_growth(
                self._files.get(stream, []), self._positions, root
            )
            self._latest_step = max(self._latest_step, stream_step)
            if not growth:
                continue
            sources = self._counts.setdefault(stream, {})
            for source, count in growth.items():
                sources[source] = sources.get(source, 0) + count
            total = sum(sources.values())
            events.append(
                {
                    "event": "artifact_grown",
                    "data": {
                        "stream": stream,
                        "new_count": total,
                        "sources": dict(sources),
                        "label": growth_label(stream, total, sources),
                    },
                }
            )
        return events

    def _step(self, kind: str, step: int) -> dict[str, Any]:
        if self._total_steps is None and self._output:
            try:
                self._total_steps = load_run(self._output).num_steps
            except (OSError, ValueError):
                self._total_steps = None
        label = episode_label(step, self._total_steps, finished=kind == "step_finished")
        return {"event": kind, "data": {"step": step, "label": label}}

    def _step_boundaries(self, root: Path) -> list[dict[str, Any]]:
        """Episode boundaries: from the runner's feed, else inferred for older runs."""
        rows, self._run_events_position = _tail_jsonl(
            root / RUN_EVENTS_FILENAME, self._run_events_position
        )
        # Gate on STEP rows, not any row: a custom LoopStrategy that never
        # emits step boundaries still gets status rows from the session.
        self._has_runner_steps = self._has_runner_steps or any(
            row.get("kind") in ("step_started", "step_finished") for row in rows
        )
        events = []
        for row in rows:
            step = row.get("step")
            if not isinstance(step, int):
                continue
            if row.get("kind") == "step_started" and step > self._started:
                self._started = step
                events.append(self._step("step_started", step))
            elif row.get("kind") == "step_finished" and step > self._finished:
                self._finished = step
                self._started = max(self._started, step)
                events.append(self._step("step_finished", step))
        if self._has_runner_steps:
            return events
        if self._latest_step > self._started:
            if self._started >= 0 and self._finished < self._started:
                self._finished = self._started
                events.append(self._step("step_finished", self._finished))
            self._started = self._latest_step
            events.append(self._step("step_started", self._started))
        # A saved per-step checkpoint completes an episode even when no later
        # episode has started — an interactive run holding at the boundary.
        completed = checkpoint_finished_step(root)
        if completed > self._finished:
            self._finished = completed
            self._started = max(self._started, completed)
            events.append(self._step("step_finished", self._finished))
        return events
