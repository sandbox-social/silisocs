"""Process-level setup and teardown around a run: project root, import path,
banner, and the SIGTERM and cwd/stdout handling an in-process caller gets back.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import threading
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any

PACKAGE_ROOT = Path(__file__).resolve().parents[2]

CONF_DIR = PACKAGE_ROOT / "conf"

RUNTIME_LAYER_NAME = "silisocs-native"


class RunInterrupted(KeyboardInterrupt):
    """SIGTERM (e.g. Studio's Stop) delivered to a running simulation.

    A ``KeyboardInterrupt`` so it takes the same path as Ctrl-C: teardown runs,
    buffered event rows are flushed, and the run is recorded as ``interrupted``.
    """


def initialize_runtime_environment() -> Path:
    """Apply runtime setup only when the simulation entrypoint is executed.

    Resolves the project root by walking up from the package location until a
    ``pyproject.toml`` is found (works both from a repo checkout and when the
    package is installed in editable mode). Falls back to ``cwd`` when running
    from an installed wheel.
    """
    print(r"""
     _ _ _
 ___(_) (_)___  ___   ___ ___
/ __| | | / __|/ _ \ / __/ __|
\__ \ | | \__ \ (_) | (__\__ \
|___/_|_|_|___/\___/ \___|___/
""")
    print("=" * 80)
    print(f"Runtime layer: {RUNTIME_LAYER_NAME}")
    warnings.filterwarnings(action="ignore", category=FutureWarning, module="concordia")
    print("=" * 80)

    project_root = resolve_project_root()
    print(f"Project root: {project_root}")
    print("=" * 80)

    if project_root != Path.cwd():
        os.chdir(project_root)

    # Make BOTH the src layout and scenario-local code importable: with the
    # project root on sys.path, `scenarios/<name>/builders.py` resolves as
    # `scenarios.<name>.builders` (implicit namespace packages) from a plain
    # CLI invocation — not only under Studio, which patches the path itself.
    for extra in (project_root / "src", project_root):
        if extra.is_dir() and str(extra) not in sys.path:
            sys.path.insert(0, str(extra))

    print(f"Config directory: {CONF_DIR}")
    return project_root


def resolve_project_root() -> Path:
    """Walk up from the package to find the project root (contains pyproject.toml).

    Falls back to cwd when running from an installed package without a repo
    checkout above the install location.
    """
    candidate = Path(__file__).resolve().parent
    for _ in range(8):
        if (candidate / "pyproject.toml").is_file():
            return candidate
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return Path.cwd()


@contextlib.contextmanager
def restored_process_state() -> Iterator[None]:
    """Undo a run's process-wide side effects when it ends, however it ends.

    The run chdirs to the project root and redirects stdout to its logger; both
    are restored so an in-process caller (notebook, orchestrator) gets its own
    back. SIGTERM is translated into :class:`RunInterrupted` for the run's
    duration (main thread only — signal handlers cannot be set elsewhere), and a
    second SIGTERM falls through to the previous handler.
    """
    cwd, stdout = os.getcwd(), sys.stdout
    in_main_thread = threading.current_thread() is threading.main_thread()
    # ``getsignal`` is None for a handler installed from C: restore the default then.
    previous_handler = (
        (signal.getsignal(signal.SIGTERM) or signal.SIG_DFL) if in_main_thread else None
    )
    if in_main_thread:

        def _interrupt(_signum: int, _frame: Any) -> None:
            signal.signal(signal.SIGTERM, previous_handler)
            raise RunInterrupted("SIGTERM")

        signal.signal(signal.SIGTERM, _interrupt)
    try:
        yield
    finally:
        if in_main_thread:
            signal.signal(signal.SIGTERM, previous_handler)
        sys.stdout = stdout
        os.chdir(cwd)


@contextlib.contextmanager
def sigterm_deferred() -> Iterator[None]:
    """Ignore SIGTERM while a run writes its final record (so it is never half-written)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    handler = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, handler or signal.SIG_DFL)
