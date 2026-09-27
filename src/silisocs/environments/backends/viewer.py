"""Public helpers for backend platform viewers.

A platform viewer is a read-only web view of one game master's world, declared
on its backend class as ``visualizer = VisualizerSpec(app_factory="pkg.viewer:create")``.
The factory takes a :class:`ViewerSource` and returns an ASGI app; Studio mounts
it in-process and ``python -m <your viewer module>`` can serve it standalone
through :func:`run_standalone`. :func:`build_viewer_app` supplies everything a
viewer shares — the page shell, the shared stylesheet/script/font assets, and
connection cleanup — so a viewer is only its own read-only routes::

    from silisocs.environments.backends.viewer import ViewerSource, build_viewer_app

    def create(source: ViewerSource) -> FastAPI:
        store = open_my_store(source.require_database())

        def routes(app: FastAPI) -> None:
            @app.get("/api/stats")
            def stats():
                return store.stats()

        return build_viewer_app(
            title="My world", template_dir=TEMPLATES, register_routes=routes, on_close=store.close
        )

A backend with no database (``VisualizerSpec(requires_database=False)``) renders
from ``source.run_dir`` instead — its checkpoints or event logs, e.g. through
``silisocs.evaluations.run_artifact.load_run(source.run_dir)``.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from silisocs.design.assets import CachedAsset
from silisocs.design.css import viewer_script, viewer_stylesheet
from silisocs.environments.backends.base import VisualizerSpec
from silisocs.environments.backends.viewer_source import (
    GAME_MASTER_ENV,
    RUN_DIR_ENV,
    ViewerFactory,
    ViewerFactoryError,
    ViewerSource,
    load_viewer_factory,
    viewer_source_for_run,
)

__all__ = [
    "GAME_MASTER_ENV",
    "RUN_DIR_ENV",
    "ViewerFactory",
    "ViewerFactoryError",
    "ViewerSource",
    "VisualizerSpec",
    "build_viewer_app",
    "load_viewer_factory",
    "run_standalone",
]
_FONT = Path(__file__).parents[2] / "design" / "fonts" / "manrope-latin-variable.woff2"


def _cached_asset_route(app: FastAPI, path: str, asset: CachedAsset) -> None:
    """Register a GET route serving one immutable body with ETag revalidation."""

    @app.get(path, response_class=Response)
    def serve(request: Request) -> Response:
        status, body, headers = asset.response(request.headers.get("if-none-match"))
        if body is None:
            return Response(status_code=status, headers=headers)
        return Response(body, status_code=status, media_type=asset.media_type, headers=headers)


def build_viewer_app(
    *,
    title: str,
    template_dir: str | Path,
    register_routes: Callable[[FastAPI], None],
    on_close: Callable[[], None] | None = None,
) -> FastAPI:
    """Build a read-only viewer app: ``template_dir/index.html`` at ``/`` plus shared assets.

    The page loads ``assets/design.css``, ``assets/viewer.js`` (theme bootstrap,
    escaping helpers, click delegation, the view stack) and
    ``assets/manrope.woff2`` by relative URL, so it serves identically at ``/``
    and under Studio's mount prefix. ``register_routes(app)`` adds the viewer's own
    API routes; declare handlers that do blocking I/O as plain ``def`` so they run
    off the event loop the viewer shares with Studio. ``on_close`` releases what
    the viewer opened — at shutdown standalone, or when Studio unmounts it.
    """
    templates = Jinja2Templates(directory=str(template_dir))
    close = on_close or (lambda: None)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        close()

    app = FastAPI(title=title, lifespan=lifespan)
    # A mounted sub-app never receives lifespan events, so the host (Studio)
    # closes it through this handle instead.
    app.state.close_viewer = close

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        return templates.TemplateResponse(request, "index.html")

    _cached_asset_route(
        app, "/assets/design.css", CachedAsset.build(viewer_stylesheet(), "text/css")
    )
    _cached_asset_route(
        app, "/assets/viewer.js", CachedAsset.build(viewer_script(), "text/javascript")
    )
    _cached_asset_route(
        app, "/assets/manrope.woff2", CachedAsset.build_bytes(_FONT.read_bytes(), "font/woff2")
    )
    register_routes(app)
    return app


def _standalone_source(spec: VisualizerSpec) -> ViewerSource:
    database = os.environ.get(spec.env_var) if spec.env_var else None
    run_dir = os.environ.get(RUN_DIR_ENV)
    if not database and spec.requires_database:
        if not spec.env_var:
            raise SystemExit(
                "This backend's viewer needs a database but declares no "
                "VisualizerSpec.env_var to name it."
            )
        raise SystemExit(f"Set {spec.env_var} to the run database to view.")
    if not database and not run_dir:
        raise SystemExit(f"Set {RUN_DIR_ENV} to the run directory to view.")
    try:
        return viewer_source_for_run(
            database=Path(database) if database else None,
            run_dir=Path(run_dir) if run_dir else None,
            game_master=os.environ.get(GAME_MASTER_ENV, ""),
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


def run_standalone(spec: VisualizerSpec | None) -> None:
    """Serve a backend's viewer without Studio (a viewer module's ``__main__``).

    Renders the database named by the ``spec.env_var`` environment variable (its
    run directory and game master are read from the run manifest beside it), or —
    for a ``requires_database=False`` viewer — the run directory named by
    ``SILISOCS_VIEWER_RUN_DIR`` (``SILISOCS_VIEWER_GAME_MASTER`` picks the game
    master when the run has several). Listens on ``spec.port_env`` (else
    ``spec.default_port``). Binds loopback by default — the viewer is an
    unauthenticated read view of the run — unless ``SILISOCS_VIEWER_HOST`` says
    otherwise.
    """
    try:
        factory = load_viewer_factory(spec) if spec is not None else None
    except ViewerFactoryError as exc:
        raise SystemExit(str(exc)) from exc
    if spec is None or factory is None:
        raise SystemExit("This backend declares no viewer app_factory to serve standalone.")
    source = _standalone_source(spec)
    port = os.environ.get(spec.port_env) or spec.default_port
    if not port:
        raise SystemExit(f"Set {spec.port_env} to the port to serve on.")

    import uvicorn  # noqa: PLC0415 - only standalone serving needs a server

    uvicorn.run(
        factory(source),
        host=os.environ.get("SILISOCS_VIEWER_HOST", "127.0.0.1"),
        port=int(port),
    )
