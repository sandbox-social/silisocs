"""JSONL event logging helpers."""

from __future__ import annotations

import atexit
import json
import os
import queue
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from itertools import count
from pathlib import Path
from typing import Any

from silisocs.runtime.io.atomic import open_atomic
from silisocs.runtime.io.json_safe import json_safe
from silisocs.runtime.io.jsonl_read import iter_jsonl


class _AsyncJsonlWriter:
    """Single-file ordered JSONL writer with bounded queue and batched flushes.

    A write failure (e.g. a full disk) stops the writer thread; the error is
    re-raised on the next ``write``/``flush``/``close`` instead of the queue
    silently filling up and blocking the run forever.
    """

    def __init__(self, output_filename: str, max_queue_size: int = 200_000) -> None:
        self._output_filename = output_filename
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=max_queue_size)
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._output_filename) or ".", exist_ok=True)
            with open(self._output_filename, "a", encoding="utf-8") as f:
                while True:
                    batch = [self._queue.get()]
                    while len(batch) < 4096:
                        try:
                            batch.append(self._queue.get_nowait())
                        except queue.Empty:
                            break
                    rows = [payload for payload in batch if payload is not None]
                    f.writelines(json.dumps(payload, ensure_ascii=True) + "\n" for payload in rows)
                    f.flush()
                    for _ in batch:
                        self._queue.task_done()
                    if len(rows) < len(batch):  # a None sentinel: close requested
                        return
        except BaseException as exc:
            self._error = exc

    def _raise_if_failed(self) -> None:
        if self._error is not None:
            raise RuntimeError(f"JSONL writer for {self._output_filename} failed") from self._error

    def write(self, payload: Mapping[str, Any]) -> None:
        item = dict(payload)
        while True:
            self._raise_if_failed()
            try:
                self._queue.put(item, timeout=1.0)
                return
            except queue.Full:
                continue

    def flush(self, timeout_s: float | None = None) -> None:
        """Block until every queued row is on disk; raise if the writer died or timed out."""
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        while self._queue.unfinished_tasks:
            self._raise_if_failed()
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError(f"JSONL writer for {self._output_filename} did not drain")
            time.sleep(0.01)
        self._raise_if_failed()

    def close(self) -> None:
        if self._thread.is_alive():
            self._queue.put(None)
            self._thread.join()
        self._raise_if_failed()


class _AsyncJsonlWriterRegistry:
    def __init__(self) -> None:
        self._writers: dict[str, _AsyncJsonlWriter] = {}
        self._lock = threading.Lock()

    def get(self, output_filename: str) -> _AsyncJsonlWriter:
        with self._lock:
            writer = self._writers.get(output_filename)
            if writer is None:
                writer = _AsyncJsonlWriter(output_filename)
                self._writers[output_filename] = writer
            return writer

    def close(self, under: str | os.PathLike[str] | None = None) -> None:
        """Drain and close the writers for files under ``under`` (all when None)."""
        root = None if under is None else Path(under).resolve()
        with self._lock:
            names = [
                name
                for name in self._writers
                if root is None or Path(name).resolve().is_relative_to(root)
            ]
            writers = [self._writers.pop(name) for name in names]
        errors: list[BaseException] = []
        for writer in writers:  # close every writer, even after one failed
            try:
                writer.close()
            except RuntimeError as exc:
                errors.append(exc)
        if errors:
            raise errors[0]

    def flush_all(self, timeout_s: float | None = None) -> None:
        with self._lock:
            writers = list(self._writers.values())
        for writer in writers:
            writer.flush(timeout_s=timeout_s)


_JSONL_WRITERS = _AsyncJsonlWriterRegistry()
atexit.register(_JSONL_WRITERS.close)


def write_jsonl_item(out_item: Mapping[str, Any], output_filename: str) -> None:
    """Write one JSONL payload through the shared async writer registry."""
    _JSONL_WRITERS.get(output_filename).write(json_safe(out_item))


def flush_jsonl_writers(timeout_s: float | None = None) -> None:
    """Block until every buffered JSONL row is on disk (raises if a writer failed)."""
    _JSONL_WRITERS.flush_all(timeout_s=timeout_s)


def close_jsonl_writers(under: str | os.PathLike[str] | None = None) -> None:
    """Drain and close the writers for files under ``under`` (a run's output dir).

    A run closes its own writers at the end, so a later run in the same process
    reopens its files fresh instead of appending through a stale handle.
    """
    _JSONL_WRITERS.close(under)


def rewrite_jsonl(path: Path, keep: Callable[[dict[str, Any]], bool]) -> None:
    """Atomically rewrite ``path`` keeping only the rows ``keep`` accepts.

    The caller guarantees no writer holds ``path`` open (see
    :func:`close_jsonl_writers`); a writer would keep appending to the replaced file.
    A torn last line (the writer was killed mid-append) is dropped with a warning,
    since the file is rewritten exactly to recover from such an exit.
    """
    with open_atomic(path) as dst:
        for row in iter_jsonl(path, tolerate_torn_tail=True):
            if keep(row):
                dst.write(json.dumps(row, ensure_ascii=True) + "\n")


def append_jsonl_line(path: Path, item: Any, lock: threading.Lock | None = None) -> None:
    """Append one JSONL record synchronously, creating parent directories.

    The durable twin of :func:`write_jsonl_item`: the row is on disk when this
    returns, at the cost of an open/append/close per call. Use it for low-rate
    records that must survive an abrupt exit (a study's reproducibility lock,
    a summary log) rather than for hot event streams. ``lock`` serialises writers
    that share a path across threads.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(item, sort_keys=False)
    if lock is None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(payload + "\n")
        return
    with lock, path.open("a", encoding="utf-8") as handle:
        handle.write(payload + "\n")


class EventLogger:
    """Structured event logger for action/probe JSONL files."""

    def __init__(
        self,
        event_type: str,
        output_filename: str,
        *,
        static_fields: Mapping[str, Any] | None = None,
    ) -> None:
        self.episode_idx: int | None = None
        self.output_filename = output_filename
        self.type = event_type
        self.static_fields = dict(static_fields or {})
        self._sequence = count()
        self._seq_lock = threading.Lock()

    def _next_seq(self) -> int:
        with self._seq_lock:
            return next(self._sequence)

    def _prepare_item(self, log_item: Mapping[str, Any]) -> dict[str, Any]:
        item = dict(log_item)
        item.update(self.static_fields)
        item["episode"] = self.episode_idx
        item["event_type"] = self.type
        item["event_index"] = self._next_seq()
        return item

    def log(self, log_data: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> None:
        if not isinstance(log_data, Mapping):
            for log_item in log_data:
                write_jsonl_item(self._prepare_item(log_item), self.output_filename)
            return
        write_jsonl_item(self._prepare_item(log_data), self.output_filename)
