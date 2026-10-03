"""Backend-neutral platform-viewer discovery, mounting, and launch planning for Studio.

A run's manifest NAMES its backends and databases (``RunArtifact.game_masters``). How a
backend is viewed (``VisualizerSpec``: the ASGI factory, loaded by
``environments.backends.viewer.load_viewer_factory``, or the ``python -m`` module) is read from a
backend class the operator installed — a built-in type, or a class discovered in
a connected repository — never from run data: a shared or downloaded run
directory must not be able to make Studio import or execute anything.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import secrets
import sys
import threading
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from silisocs.environments.backends.base import VisualizerSpec
from silisocs.environments.backends.factory import registered_backend_types, resolve_backend_class
from silisocs.environments.backends.viewer_source import (
    GAME_MASTER_ENV,
    RUN_DIR_ENV,
    ViewerFactoryError,
    ViewerSource,
    load_viewer_factory,
)
from silisocs.evaluations.action_events import is_run_dir
from silisocs.evaluations.run_artifact import load_run

_log = logging.getLogger("silisocs.studio")


@dataclass(frozen=True)
class RunViewer:
    """One viewable game master of a run and its installed backend's declaration."""

    source: ViewerSource
    spec: VisualizerSpec

    @property
    def backend_type(self) -> str:
        return self.source.backend_type

    @property
    def database(self) -> Path | None:
        return self.source.database

    @property
    def game_master(self) -> str:
        return self.source.game_master


def viewer_keys(viewers: list[RunViewer]) -> list[str]:
    """The route key of each viewer: its backend type, or its GM name when shared.

    A run with one viewer per backend type keeps the ``/api/viewers/<run>/<type>``
    URLs; two game masters of the same type are addressed by game-master name so
    the second one stays reachable.
    """
    counts: dict[str, int] = {}
    for viewer in viewers:
        counts[viewer.backend_type] = counts.get(viewer.backend_type, 0) + 1
    return [
        viewer.game_master
        if counts[viewer.backend_type] > 1 and viewer.game_master
        else viewer.backend_type
        for viewer in viewers
    ]


def find_viewer(viewers: list[RunViewer], key: str) -> RunViewer | None:
    """The viewer a route key names: a game-master name first, else a unique backend type."""
    by_gm = next((viewer for viewer in viewers if viewer.game_master == key), None)
    if by_gm is not None:
        return by_gm
    by_type = [viewer for viewer in viewers if viewer.backend_type == key]
    return by_type[0] if len(by_type) == 1 else None


def _installed_visualizer(
    backend_type: str, class_path: Any = None, installed_classes: Collection[str] = ()
) -> VisualizerSpec | None:
    """The ``visualizer`` declared on an installed backend class, if any.

    A manifest's class path is only honored when it names a class the operator
    installed (``installed_classes``: those discovered in connected repositories);
    anything else is never imported.
    """
    if backend_type in registered_backend_types():
        class_path = None  # the built-in class, whatever the manifest says
    elif not (isinstance(class_path, str) and class_path in installed_classes):
        return None
    try:
        backend_class = resolve_backend_class(backend_type, class_path=class_path)
    except (ImportError, AttributeError, TypeError, ValueError) as exc:
        _log.warning("No platform viewer for backend %s: %s", class_path or backend_type, exc)
        return None
    spec = getattr(backend_class, "visualizer", None)
    return spec if isinstance(spec, VisualizerSpec) else None


def _legacy_database(root: Path, gm_name: str, backend_type: str) -> Path | None:
    """``<backend_type>.db`` of a run whose manifest predates recorded databases.

    Manifests written before game masters recorded ``database`` (mid-2026) name no
    file; the SQLite backends wrote ``<backend_type>.db`` in the game master's
    directory (multi-GM layouts) or the run directory. Only that one conventional
    name is tried — never a glob.
    """
    for folder in (root / gm_name, root) if gm_name else (root,):
        candidate = folder / f"{backend_type}.db"
        if candidate.is_file():
            return candidate
    return None


def run_viewers(run_dir: str | Path, installed_classes: Collection[str] = ()) -> list[RunViewer]:
    """Viewable game masters of a run, as its manifest declares them.

    A recorded database must exist inside the run directory; a game master
    without one is viewable only when its visualizer does not require one. A
    manifest predating recorded databases (no ``database`` key at all) falls back
    to the conventional ``<backend_type>.db`` (:func:`_legacy_database`).
    """
    root = Path(run_dir).resolve()
    if not is_run_dir(root):
        return []
    found: dict[tuple[str, Path | str], RunViewer] = {}
    for gm in load_run(root).game_masters:
        if not gm.backend_type:
            continue
        database = gm.database
        if database is None and not gm.database_recorded:
            database = _legacy_database(root, gm.name, gm.backend_type)
        database = database.resolve() if database is not None else None
        if database is not None and not (database.is_relative_to(root) and database.is_file()):
            continue
        spec = _installed_visualizer(gm.backend_type, gm.backend_class_path, installed_classes)
        if spec is None:
            continue
        if spec.requires_database and database is None:
            _log.info(
                "Game master %r (%s) recorded no database; its visualizer requires one "
                "(declare VisualizerSpec(requires_database=False) for a database-less "
                "backend), so no platform viewer is offered.",
                gm.name,
                gm.backend_type,
            )
            continue
        source = ViewerSource(root, gm.name, gm.backend_type, database)
        found.setdefault((gm.backend_type, database or gm.name), RunViewer(source, spec))
    return list(found.values())


@dataclass(frozen=True)
class LaunchPlan:
    """Everything the generic job manager needs to start a platform viewer."""

    cmd: list[str]
    env: dict[str, str]
    url: str
    missing_extra: str | None = None


def visualizer_plan(viewer: RunViewer, *, port: int | None = None) -> LaunchPlan:
    """Build a subprocess launch plan from a backend's declared standalone viewer."""
    spec = viewer.spec
    if not (spec.module and spec.env_var and viewer.database and (port or spec.default_port)):
        raise ValueError("This backend's viewer declares no standalone server")
    env = {
        spec.env_var: str(viewer.database),
        RUN_DIR_ENV: str(viewer.source.run_dir),
        GAME_MASTER_ENV: viewer.game_master,
    }
    if port is not None:
        env[spec.port_env] = str(port)
    missing = None
    if any(importlib.util.find_spec(name) is None for name in ("fastapi", "uvicorn")):
        missing = "studio"
    return LaunchPlan(
        cmd=[sys.executable, "-m", spec.module],
        env=env,
        url=f"http://127.0.0.1:{port or spec.default_port}",
        missing_extra=missing,
    )


async def _send_plain(send, status: int, body: bytes, headers: list[tuple[bytes, bytes]]) -> None:
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class ViewerDispatch:
    """ASGI sub-app serving backend platform viewers inside the Studio process.

    Mounted once at ``/viewers``; a request is ``<capability>/<rest...>``. The
    token-gated start-viewer route mints a random capability naming exactly one
    run viewer (:meth:`grant`); a request with any other first segment is refused
    before any filesystem or import work. The viewer's ASGI app is built on first
    use. Studio shows it in a sandboxed (opaque-origin) iframe, so the capability,
    not the session cookie, authorizes its read-only requests, and responses
    carry a CORS header so that opaque origin can read them.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._grants: dict[str, RunViewer] = {}
        self._apps: dict[RunViewer, Any] = {}

    def grant(self, viewer: RunViewer) -> str:
        """Return the mount URL for ``viewer``, minting its capability once."""
        with self._lock:
            capability = next((key for key, value in self._grants.items() if value == viewer), None)
            if capability is None:
                capability = secrets.token_urlsafe(24)
                self._grants[capability] = viewer
        return f"/viewers/{capability}/"

    def _app_for(self, viewer: RunViewer):
        """Return the cached viewer app for one database, building it once."""
        with self._lock:
            app = self._apps.get(viewer)
            if app is None:
                factory = load_viewer_factory(viewer.spec)
                if factory is None:
                    return None
                app = self._apps[viewer] = factory(viewer.source)
            return app

    def close(self) -> None:
        """Release every mounted viewer's database connection."""
        with self._lock:
            for app in self._apps.values():
                closer = getattr(getattr(app, "state", None), "close_viewer", None)
                if callable(closer):
                    closer()
            self._apps.clear()
            self._grants.clear()

    async def __call__(self, scope, receive, send) -> None:
        """Forward a request to its viewer, rebased under the capability prefix."""
        if scope["type"] != "http":
            return
        root_path = scope.get("root_path", "")
        route_path = scope["path"].removeprefix(root_path)
        capability, _, rest = route_path.lstrip("/").partition("/")
        viewer = self._grants.get(capability)
        if viewer is None:
            await _send_plain(
                send, 404, b"No platform viewer here", [(b"content-type", b"text/plain")]
            )
            return
        if scope.get("method") not in ("GET", "HEAD"):
            await _send_plain(send, 405, b"Platform viewers are read-only", [])
            return
        if not rest and not route_path.endswith("/"):
            # The viewer's pages address their assets relatively, so without the
            # trailing slash every one of them would resolve a level too high.
            query = scope.get("query_string", b"")
            location = scope["path"] + "/" + (f"?{query.decode('latin-1')}" if query else "")
            await _send_plain(send, 307, b"", [(b"location", location.encode("latin-1"))])
            return
        # Building the app imports the factory and opens the database: off the loop.
        try:
            app = await asyncio.to_thread(self._app_for, viewer)
        except ViewerFactoryError as exc:
            await _send_plain(
                send, 500, str(exc).encode("utf-8"), [(b"content-type", b"text/plain")]
            )
            return
        if app is None:
            await _send_plain(send, 404, b"This viewer is not an ASGI app", [])
            return

        async def send_with_cors(message) -> None:
            if message["type"] == "http.response.start":
                headers = [*message.get("headers", []), (b"access-control-allow-origin", b"*")]
                message = {**message, "headers": headers}
            await send(message)

        # ASGI convention: the path stays absolute and the consumed prefix moves
        # into root_path, which is what the viewer's own routing subtracts.
        await app({**scope, "root_path": f"{root_path}/{capability}"}, receive, send_with_cors)
