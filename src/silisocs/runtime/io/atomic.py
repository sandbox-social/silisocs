"""Atomic file writes: a same-directory temp file, then ``os.replace``.

A reader (resume discovery, Studio's catalog watching ``run_manifest.json``, a
concurrent study process) must never see half a file, and a process killed mid-write
must not leave a truncated one where the real file belongs. Every whole-file rewrite
in the framework goes through :func:`open_atomic`. Standard library only.
"""

from __future__ import annotations

import contextlib
import json
import os
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TextIO


@contextlib.contextmanager
def open_atomic(path: str | Path, *, fsync: bool = False) -> Iterator[TextIO]:
    """Yield a text handle whose content replaces ``path`` only if the block succeeds.

    The temp file sits beside ``path`` (so the rename is atomic on one filesystem) and
    carries a unique suffix, so concurrent writers of the same path never share one;
    the last complete write wins. On any exception the temp file is removed and
    ``path`` is untouched. ``fsync=True`` flushes the bytes to disk before the rename
    (for files a crash must not lose, such as checkpoints). The parent directory must
    exist.
    """
    target = Path(path)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("x", encoding="utf-8") as handle:
            yield handle
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def write_text_atomic(path: str | Path, text: str, *, fsync: bool = False) -> None:
    """Atomically replace ``path`` with ``text`` (see :func:`open_atomic`)."""
    with open_atomic(path, fsync=fsync) as handle:
        handle.write(text)


def write_json_atomic(
    path: str | Path,
    payload: Any,
    *,
    indent: int | None = 2,
    default: Callable[[Any], Any] | None = None,
    fsync: bool = False,
) -> None:
    """Atomically replace ``path`` with ``payload`` as JSON plus a trailing newline.

    The payload is streamed into the temp file, so a large one (a checkpoint with an
    embedded database snapshot) is never materialized as one string.
    """
    with open_atomic(path, fsync=fsync) as handle:
        json.dump(payload, handle, indent=indent, default=default)
        handle.write("\n")
