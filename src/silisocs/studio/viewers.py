"""Backend-neutral platform-viewer discovery, mounting, and launch planning for Studio.

A run's manifest only NAMES its backends and databases. How a backend is viewed
(``VisualizerSpec``: the ASGI factory or the ``python -m`` module) is read from a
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
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from silisocs.environments.backends.base import VisualizerSpec
from silisocs.environments.backends.factory import registered_backend_types, resolve_backend_class
from silisocs.evaluations.run_artifact import load_run
from silisocs.runtime.class_loading import load_attr

_log = logging.getLogger("silisocs.studio")


@dataclass(frozen=True)
class RunViewer:
    """One visualizable database of a run and its installed backend's declaration."""

    backend_type: str
    database: Path
    spec: VisualizerSpec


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


def run_viewers(run_dir: str | Path, installed_classes: Collection[str] = ()) -> list[RunViewer]:
    """Visualizable databases of a run: manifest-declared, then named after a backend type.

    A database path must resolve inside the run directory.
    """
    root = Path(run_dir).resolve()
    if not root.is_dir():
        return []
    found: dict[tuple[str, Path], RunViewer] = {}
    if (root / "run_manifest.json").is_file():
        for gm in load_run(root).game_masters:
            backend_type = str(gm.get("backend_type") or "").strip()
            database = gm.get("database")
            if not backend_type or not isinstance(database, str) or not database:
                continue
            path = (root / database).resolve()
            if not (path.is_relative_to(root) and path.is_file()):
                continue
            spec = _installed_visualizer(
                backend_type, gm.get("backend_class_path"), installed_classes
            )
            if spec:
                found.setdefault((backend_type, path), RunViewer(backend_type, path, spec))
    for pattern in ("*.db", "*/*.db"):
        for path in sorted(root.glob(pattern)):
            spec = _installed_visualizer(path.stem)
            if spec:
                found.setdefault((path.stem, path), RunViewer(path.stem, path, spec))
    return list(found.values())


def viewer_app_factory(spec: VisualizerSpec) -> Callable[[str], Any] | None:
    """Return a visualizer's in-process ASGI factory, or None for subprocess-only."""
    reference = spec.app_factory
    if not reference or ":" not in reference:
        return None
    module_name, _, attribute = reference.partition(":")
    try:
        factory = load_attr(f"{module_name}.{attribute}")
    except (ImportError, AttributeError):
        return None  # Fall back to the subprocess launch plan.
    return factory if callable(factory) else None


@dataclass(frozen=True)
class LaunchPlan:
    """Everything the generic job manager needs to start a platform viewer."""

    cmd: list[str]
    env: dict[str, str]
    url: str
    missing_extra: str | None = None


def visualizer_plan(viewer: RunViewer, *, port: int | None = None) -> LaunchPlan:
    """Build a subprocess launch plan from a backend's declared visualizer."""
    spec = viewer.spec
    env = {spec.env_var: str(viewer.database)}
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
                factory = viewer_app_factory(viewer.spec)
                if factory is None:
                    return None
                app = self._apps[viewer] = factory(str(viewer.database))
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
        app = await asyncio.to_thread(self._app_for, viewer)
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
