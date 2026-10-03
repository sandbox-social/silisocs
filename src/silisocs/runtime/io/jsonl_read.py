"""Reading JSONL files: the one strict row reader (dependency-free, cheap to import)."""

from __future__ import annotations

import json
import os
import warnings
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any


def iter_jsonl(
    paths: str | os.PathLike[str] | Iterable[str | os.PathLike[str]],
    *,
    tolerate_torn_tail: bool = False,
) -> Iterator[dict[str, Any]]:
    """Yield every JSON-object row of ``paths`` in order, skipping blank lines.

    A malformed or non-object row raises ``ValueError`` naming ``file:line``. With
    ``tolerate_torn_tail`` an unparseable *last* row (a writer killed mid-append, or
    one still appending to a live run) is skipped with a warning instead; corruption
    anywhere else still raises.
    """
    for entry in [paths] if isinstance(paths, (str, os.PathLike)) else paths:
        path = Path(entry)
        with path.open(encoding="utf-8") as handle:
            pending: tuple[int, str] | None = None
            for line_no, raw in enumerate(handle, start=1):
                text = raw.strip()
                if not text:
                    continue
                if pending is not None:
                    yield _jsonl_row(path, *pending)
                pending = (line_no, text)
        if pending is None:
            continue
        try:
            row = _jsonl_row(path, *pending)
        except ValueError:
            if not tolerate_torn_tail:
                raise
            warnings.warn(f"Skipping a torn last line in {path}", stacklevel=2)
            continue
        yield row


def _jsonl_row(path: Path, line_no: int, text: str) -> dict[str, Any]:
    try:
        row = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSONL row at {path}:{line_no}") from exc
    if not isinstance(row, dict):
        raise ValueError(f"JSONL row at {path}:{line_no} must be a JSON object.")
    return row
