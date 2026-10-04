"""The async JSONL writers: durable flush, loud failure, per-run close."""

from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path

import pytest

from silisocs.runtime.io import (
    close_jsonl_writers,
    flush_jsonl_writers,
    rewrite_jsonl,
    write_jsonl_item,
)


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_flush_returns_only_once_every_row_is_on_disk(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    for index in range(5000):
        write_jsonl_item({"i": index}, str(path))

    flush_jsonl_writers()

    assert [row["i"] for row in _lines(path)] == list(range(5000))
    close_jsonl_writers(tmp_path)


def test_close_under_a_run_dir_lets_the_next_run_write_a_fresh_file(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    write_jsonl_item({"run": 1}, str(path))
    close_jsonl_writers(tmp_path)

    path.unlink()  # the run dir is cleared between runs in one process
    write_jsonl_item({"run": 2}, str(path))
    close_jsonl_writers(tmp_path)

    assert _lines(path) == [{"run": 2}]


def test_a_failed_writer_raises_instead_of_silently_dropping_rows(tmp_path: Path) -> None:
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("", encoding="utf-8")
    path = blocker / "events.jsonl"  # its parent is a file, so the writer cannot open it

    with contextlib.suppress(RuntimeError):  # raises here if the thread already died
        write_jsonl_item({"row": 1}, str(path))
    with pytest.raises(RuntimeError, match="JSONL writer"):
        flush_jsonl_writers()
    with pytest.raises(RuntimeError, match="JSONL writer"):
        close_jsonl_writers(tmp_path)


def test_closing_a_run_dir_closes_every_writer_even_after_one_failed(tmp_path: Path) -> None:
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("", encoding="utf-8")
    with contextlib.suppress(RuntimeError):  # raises here if the thread already died
        write_jsonl_item({"row": 1}, str(blocker / "broken.jsonl"))
    healthy = tmp_path / "healthy.jsonl"
    write_jsonl_item({"row": 2}, str(healthy))

    with pytest.raises(RuntimeError, match="JSONL writer"):
        close_jsonl_writers(tmp_path)

    assert _lines(healthy) == [{"row": 2}]
    healthy.unlink()
    write_jsonl_item({"row": 3}, str(healthy))  # a fresh writer, not a leaked one
    close_jsonl_writers(tmp_path)
    assert _lines(healthy) == [{"row": 3}]


def test_rewrite_jsonl_keeps_only_accepted_rows(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_text('{"episode": 0}\n\n{"episode": 5}\n', encoding="utf-8")

    rewrite_jsonl(path, lambda row: row["episode"] < 1)

    assert _lines(path) == [{"episode": 0}]


def test_rewrite_jsonl_drops_a_torn_last_line_with_a_warning(tmp_path: Path) -> None:
    """A writer killed mid-append leaves a partial last line; the rewrite recovers from it."""
    path = tmp_path / "events.jsonl"
    path.write_text(
        '{"episode": 0}\n{"episode": 1}\n{"episode": 2, "label": "cre', encoding="utf-8"
    )

    with pytest.warns(UserWarning, match="torn last line"):
        rewrite_jsonl(path, lambda _row: True)

    assert _lines(path) == [{"episode": 0}, {"episode": 1}]


def test_rewrite_jsonl_still_raises_on_corruption_before_the_last_line(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    original = '{"episode": 0}\n{"episode": 1, "label": "cre\n{"episode": 2}\n'
    path.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match=re.escape(str(path))):
        rewrite_jsonl(path, lambda _row: True)

    assert path.read_text(encoding="utf-8") == original  # the file is left untouched
