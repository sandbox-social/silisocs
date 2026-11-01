"""Dependency-free viewer primitives: what a viewer renders and how its factory loads.

Kept apart from :mod:`silisocs.environments.backends.viewer` (which needs the
``studio`` extra: FastAPI + Jinja) so a backend can import :class:`ViewerSource`
for its ``app_factory`` signature on a core install; ``viewer`` re-exports both.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from silisocs.environments.backends.base import VisualizerSpec
from silisocs.runtime.class_loading import load_attr

__all__ = [
    "GAME_MASTER_ENV",
    "RUN_DIR_ENV",
    "ViewerFactory",
    "ViewerFactoryError",
    "ViewerSource",
    "load_viewer_factory",
    "viewer_source_for_run",
]

# Optional standalone-viewer inputs (Studio's subprocess launch sets both): the run
# directory and the game master to render. Without them they are derived from the
# database named by ``VisualizerSpec.env_var`` and the run manifest beside it.
RUN_DIR_ENV = "SILISOCS_VIEWER_RUN_DIR"
GAME_MASTER_ENV = "SILISOCS_VIEWER_GAME_MASTER"


@dataclass(frozen=True)
class ViewerSource:
    """What a viewer renders: one game master of one run.

    ``database`` is the game master's recorded database, already checked to lie
    inside ``run_dir``; it is None for a backend that keeps no database.
    """

    run_dir: Path
    game_master: str = ""
    backend_type: str = ""
    database: Path | None = None

    def require_database(self) -> Path:
        """The database, for viewers that read one; raises when none was recorded."""
        if self.database is None:
            raise ValueError(
                f"The {self.backend_type or 'backend'} viewer needs a database, but game "
                f"master {self.game_master!r} of {self.run_dir} recorded none."
            )
        return self.database


ViewerFactory = Callable[[ViewerSource], Any]


class ViewerFactoryError(ImportError):
    """A declared ``VisualizerSpec.app_factory`` cannot be loaded (never silent)."""


def load_viewer_factory(spec: VisualizerSpec) -> ViewerFactory | None:
    """Import a spec's ``app_factory``.

    Returns None only when the spec declares no factory (a subprocess-only
    viewer). A DECLARED factory that is malformed, cannot be imported, or is not
    callable raises :class:`ViewerFactoryError` naming it — a broken viewer fails
    loudly instead of looking like a backend that has none.
    """
    reference = spec.app_factory
    if not reference:
        return None
    module_name, sep, attribute = reference.partition(":")
    if not sep or not module_name or not attribute:
        raise ViewerFactoryError(f"Viewer app_factory {reference!r} must be 'module:function'.")
    try:
        factory = load_attr(f"{module_name}.{attribute}")
    except (ImportError, AttributeError) as exc:
        raise ViewerFactoryError(
            f"Viewer app_factory {reference!r} could not be imported: {exc}"
        ) from exc
    if not callable(factory):
        raise ViewerFactoryError(f"Viewer app_factory {reference!r} is not callable.")
    return factory


# The run manifest's file name (evaluations.action_events.RUN_MANIFEST_FILENAME);
# restated because this module is deliberately dependency-free.
_RUN_MANIFEST = "run_manifest.json"


def _manifest_game_masters(run_dir: Path) -> list[dict[str, Any]]:
    try:
        manifest = json.loads((run_dir / _RUN_MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    records = manifest.get("game_masters") if isinstance(manifest, dict) else None
    return [record for record in records or [] if isinstance(record, dict)]


def _find_run_dir(database: Path) -> Path:
    """The nearest ancestor holding ``run_manifest.json``.

    Per-GM layouts nest a database one level below the run, and a GM with several
    backends nests each one level further.
    """
    for folder in (database.parent, database.parent.parent, database.parent.parent.parent):
        if (folder / _RUN_MANIFEST).is_file():
            return folder
    return database.parent


def viewer_source_for_run(
    *,
    database: Path | None = None,
    run_dir: Path | None = None,
    game_master: str = "",
) -> ViewerSource:
    """Build the :class:`ViewerSource` a standalone viewer renders.

    ``run_dir`` defaults to the nearest ancestor of ``database`` holding a run
    manifest. The game master (and its backend type) come from that manifest: the
    record whose database is ``database``, else the one named ``game_master``, else
    the run's only game master. Raises when a database-less source names no run.
    """
    if database is not None:
        database = database.resolve()
    if run_dir is None:
        if database is None:
            raise ValueError("A viewer without a database needs the run directory to render.")
        run_dir = _find_run_dir(database)
    run_dir = run_dir.resolve()
    records = _manifest_game_masters(run_dir)

    def recorded_db(record: dict[str, Any]) -> Path | None:
        raw = record.get("database")
        if not isinstance(raw, str) or not raw:
            return None
        path = Path(raw)
        return (path if path.is_absolute() else run_dir / path).resolve()

    match = next((r for r in records if database is not None and recorded_db(r) == database), None)
    if match is None and game_master:
        match = next((r for r in records if str(r.get("name") or "") == game_master), None)
        if match is None:
            raise ValueError(f"Run {run_dir} records no game master named {game_master!r}.")
    if match is None and len(records) == 1:
        match = records[0]
    record = match or {}
    return ViewerSource(
        run_dir=run_dir,
        game_master=str(record.get("name") or game_master or ""),
        backend_type=str(record.get("backend_type") or ""),
        database=database if database is not None else recorded_db(record),
    )
