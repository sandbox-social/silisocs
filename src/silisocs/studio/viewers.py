"""Backend-neutral platform-viewer discovery, mounting, and launch planning for Studio.

A run's manifest only NAMES its backends and databases. How a backend is viewed
(``VisualizerSpec``: the ASGI factory or the ``python -m`` module) is read from
the backend class installed here — the ``visualizer`` its author declared —
never from run data, because a shared or downloaded run directory must not be
able to make Studio call or execute something of its choosing.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import logging
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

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


def _installed_visualizer(backend_type: str, class_path: Any = None) -> VisualizerSpec | None:
    """The ``visualizer`` declared on an installed backend class, if any.

    A manifest may name the class, but it must import here as a ``BackendApp``
    subclass, so the declaration read is always the backend author's own code.
    """
    try:
        if backend_type in registered_backend_types():
            backend_class = resolve_backend_class(backend_type)
        elif isinstance(class_path, str) and class_path:
            backend_class = resolve_backend_class(backend_type, class_path=class_path)
        else:
            return None
    except (ImportError, AttributeError, TypeError, ValueError) as exc:
        _log.warning("No platform viewer for backend %s: %s", class_path or backend_type, exc)
        return None
    spec = getattr(backend_class, "visualizer", None)
    return spec if isinstance(spec, VisualizerSpec) else None


def run_viewers(run_dir: str | Path) -> list[RunViewer]:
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
            spec = _installed_visualizer(backend_type, gm.get("backend_class_path"))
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


def viewer_capability(token: str, run_id: str, backend_type: str) -> str:
    """The unguessable path segment that authorizes reading one run's viewer."""
    message = f"{run_id}\0{backend_type}".encode()
    return hmac.new(token.encode(), message, hashlib.sha256).hexdigest()[:32]


def viewer_mount_path(run_id: str, backend_type: str, token: str) -> str:
    """The URL Studio serves a backend's in-process viewer at."""
    run_segments = "/".join(quote(part) for part in run_id.split("/") if part)
    capability = viewer_capability(token, run_id, backend_type)
    return f"/viewers/{capability}/{run_segments}/{quote(backend_type)}/"


async def _send_plain(send, status: int, body: bytes, headers: list[tuple[bytes, bytes]]) -> None:
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _route_path(scope) -> str:
    """The request path relative to what has already been mounted.

    ASGI keeps ``path`` absolute and tracks consumed prefixes in ``root_path``;
    this is the same subtraction Starlette's own routing performs.
    """
    path = scope.get("path", "")
    root_path = scope.get("root_path", "")
    if not root_path or not path.startswith(root_path):
        return path
    if path == root_path:
        return ""
    return path[len(root_path) :] if path[len(root_path)] == "/" else path


class ViewerDispatch:
    """ASGI sub-app serving backend platform viewers inside the Studio process.

    Mounted once at ``/viewers``; a request is ``<capability>/<run id...>/
    <backend>/<rest...>``. The viewer's ASGI app is built on first use and the
    scope forwarded to it. Studio shows the viewer in a sandboxed (opaque-origin)
    iframe, so a viewer page never shares Studio's origin or session: the
    capability segment, not the session cookie, authorizes its read-only
    requests, and responses carry a CORS header so that opaque origin can read
    them.
    """

    def __init__(self, output_root: str | Path, token: str) -> None:
        self._root = Path(output_root)
        self._token = token
        self._lock = threading.Lock()
        self._apps: dict[tuple[str, str], Any] = {}
        # Run-prefix segments -> (viewer app, run id, backend type). Every
        # forwarded request — including each iframe asset — would otherwise
        # re-run find_run + run_viewers; keyed by the run prefix alone, so the
        # memo grows with viewers opened, not with URLs requested.
        self._resolutions: dict[tuple[str, ...], tuple[Any, str, str]] = {}

    def _viewer_for(self, viewer: RunViewer):
        """Return the cached viewer app for one database, building it once."""
        key = (viewer.backend_type, str(viewer.database))
        with self._lock:
            app = self._apps.get(key)
            if app is None:
                factory = viewer_app_factory(viewer.spec)
                if factory is None:
                    return None
                app = self._apps[key] = factory(str(viewer.database))
            return app

    def _resolve(self, segments: list[str]) -> tuple[tuple[Any, str, str], int] | None:
        """Split ``<run_id...>/<backend_type>/<rest...>`` into (viewer, prefix length).

        Run ids contain slashes, so the boundary is found by scanning for the
        first run prefix that has a viewer for the next segment.
        """
        from silisocs.studio.catalog import find_run  # noqa: PLC0415

        for end in range(2, len(segments) + 1):
            cached = self._resolutions.get(tuple(segments[:end]))
            if cached is not None:
                return cached, end
        for index in range(1, len(segments)):
            run_id, backend_type = "/".join(segments[:index]), segments[index]
            try:
                record = find_run(self._root, run_id)
            except (KeyError, OSError, ValueError):
                continue
            viewer = next(
                (item for item in run_viewers(record.path) if item.backend_type == backend_type),
                None,
            )
            app = self._viewer_for(viewer) if viewer is not None else None
            if app is not None:
                resolved = (app, run_id, backend_type)
                self._resolutions[tuple(segments[: index + 1])] = resolved
                return resolved, index + 1
        return None

    def close(self) -> None:
        """Release every mounted viewer's database connection."""
        with self._lock:
            for app in self._apps.values():
                closer = getattr(getattr(app, "state", None), "close_viewer", None)
                if callable(closer):
                    closer()
            self._apps.clear()
            self._resolutions.clear()

    async def __call__(self, scope, receive, send) -> None:
        """Forward a request to its viewer, rebased under the mount prefix."""
        if scope["type"] != "http":
            return
        segments = [segment for segment in _route_path(scope).split("/") if segment]
        # Resolution touches the filesystem (and builds the app once): off the loop.
        found = await asyncio.to_thread(self._resolve, segments[1:]) if segments else None
        if found is None or not hmac.compare_digest(
            segments[0], viewer_capability(self._token, found[0][1], found[0][2])
        ):
            await _send_plain(
                send, 404, b"No platform viewer for this run", [(b"content-type", b"text/plain")]
            )
            return
        if scope.get("method") not in ("GET", "HEAD"):
            await _send_plain(send, 405, b"Platform viewers are read-only", [])
            return
        (viewer, _, _), consumed = found
        route_path = _route_path(scope)
        prefix = "/" + "/".join(segments[: consumed + 1])
        if route_path.rstrip("/") == prefix.rstrip("/") and not route_path.endswith("/"):
            # The viewer's pages address their assets relatively, so without the
            # trailing slash every one of them would resolve a level too high.
            query = scope.get("query_string", b"")
            location = scope.get("path", "") + "/"
            if query:
                location = f"{location}?{query.decode('latin-1')}"
            await _send_plain(send, 307, b"", [(b"location", location.encode("latin-1"))])
            return

        async def send_with_cors(message) -> None:
            if message["type"] == "http.response.start":
                headers = [*message.get("headers", []), (b"access-control-allow-origin", b"*")]
                message = {**message, "headers": headers}
            await send(message)

        # ASGI convention: the path stays absolute and the consumed prefix moves
        # into root_path, which is what the viewer's own routing subtracts.
        child = dict(scope)
        child["root_path"] = scope.get("root_path", "") + prefix
        await viewer(child, receive, send_with_cors)
