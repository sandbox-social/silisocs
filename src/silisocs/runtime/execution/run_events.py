"""Purpose-built run event log: the runner's live signal to observers.

The runner appends one JSON row per lifecycle event to ``run_events.jsonl``
at the run root — step boundaries from the loop strategy, status transitions
from the session. Observers (Studio's SSE loop, scripts) TAIL this one file
instead of inferring liveness from artifact side effects (checkpoint
filenames, event-log globs, PID probes).

Rows are versioned (``{"v": 1, "ts": ..., "kind": ..., ...}``) and
append-only; a resumed run keeps appending to the same file, so consumers
track their own byte offsets. Emission is best-effort: observability must
never fail a run.
"""

from __future__ import annotations

import contextlib
import json
import time
from pathlib import Path
from typing import Any

RUN_EVENTS_FILENAME = "run_events.jsonl"
RUN_EVENTS_SCHEMA_VERSION = 1


# Enough of the feed's end to hold its newest (small) row.
_TAIL_BYTES = 4096


def last_run_event(output_dir: str | Path) -> dict[str, Any] | None:
    """The newest row of a run's ``run_events.jsonl``; None before the runner wrote one.

    Readers key on this (``kind == "held"`` while the step gate blocks) instead of
    inferring run state from control files or checkpoints.
    """
    path = Path(output_dir) / RUN_EVENTS_FILENAME
    try:
        with path.open("rb") as handle:
            handle.seek(max(0, path.stat().st_size - _TAIL_BYTES))
            lines = handle.read().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue  # a torn last line, or the cut-off first one
        if isinstance(row, dict):
            return row
    return None


class RunEventLog:
    """Append-only JSONL feed of run lifecycle events (never raises).

    ``fresh_start=True`` truncates any stale feed at the path: stale step rows
    would otherwise replay into observers whose monotonic guards then suppress
    the new run's real events. A resumed run appends.
    """

    def __init__(self, output_dir: str | Path, *, fresh_start: bool = False) -> None:
        self._path = Path(output_dir) / RUN_EVENTS_FILENAME
        if fresh_start:
            with contextlib.suppress(OSError):
                self._path.unlink(missing_ok=True)

    @property
    def path(self) -> Path:
        return self._path

    def emit(self, kind: str, **fields: Any) -> None:
        row = {"v": RUN_EVENTS_SCHEMA_VERSION, "ts": round(time.time(), 3), "kind": kind, **fields}
        try:
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row) + "\n")
        except OSError:
            pass
