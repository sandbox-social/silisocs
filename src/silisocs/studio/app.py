"""API-first FastAPI shell for Silisocs Studio.

Routes live in ``silisocs.studio.routes`` (one module per domain) and read the
shared repositories/managers off the typed
:class:`~silisocs.studio.state.StudioState` this module builds and stores as
``app.state.studio``.
"""

import asyncio
import hmac
import importlib
import logging
import os
import secrets
import threading
from collections.abc import Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from silisocs.analysis.report import ASSETS_DIR
from silisocs.design.assets import CachedAsset
from silisocs.design.css import css_variables
from silisocs.studio.jobs import JobManager
from silisocs.studio.plugins import load_studio_pages
from silisocs.studio.state import StudioState
from silisocs.studio.studies import StudyRepository
from silisocs.studio.viewers import ViewerDispatch
from silisocs.studio.workspace import WorkspaceCatalog

# How long a browser navigation waits for the warm-up before it is answered with
# the warming screen instead. A workspace small enough to index inside the grace
# (a test fixture, a small project) never shows the screen at all.
_WARMUP_GRACE_SECONDS = 0.5

_log = logging.getLogger("silisocs.studio")

# Host names Studio answers to regardless of configuration. Anything else must be
# allowed explicitly: a Host allowlist is what defeats DNS rebinding, where a
# hostile page re-points its own name at 127.0.0.1 to become "same origin".
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
TOKEN_COOKIE = "studio_token"


def _host_name(netloc: str) -> str:
    """The lower-cased host of a ``host[:port]`` value (brackets stripped for IPv6)."""
    return (urlsplit(f"//{netloc}").hostname or "").lower()


def _token_matches(candidate: str, token: str) -> bool:
    return bool(candidate) and hmac.compare_digest(candidate.encode(), token.encode())


class StudioWarmup:
    """The first-launch work a page load would otherwise block on.

    Three things happen exactly once: installed plugins are imported (so their
    registrations reach Studio as they reach a run), indexing the workspace's
    extensions reads every project module, and the scenario composer drags in
    the engine import tree. Each is sub-second on a local disk and can take a
    minute or more on a networked filesystem, so they run here on a background
    thread while the server binds and answers.
    """

    def __init__(self, workspace: WorkspaceCatalog) -> None:
        self._workspace = workspace
        self._done = threading.Event()
        self.phase = "Starting"

    @property
    def ready(self) -> bool:
        """Whether the warm-up has finished (successfully or not)."""
        return self._done.is_set()

    def wait(self, timeout: float) -> bool:
        """Block up to ``timeout`` seconds; ``True`` once the warm-up finished."""
        return self._done.wait(timeout)

    def start(self) -> None:
        """Run the warm-up on a daemon thread."""
        threading.Thread(target=self._run, daemon=True, name="studio-warmup").start()

    def _run(self) -> None:
        # Nothing is swallowed: a failure prints the thread's traceback, and the
        # request that needs the work re-runs it and raises to the caller. The
        # gate opens either way, so a broken workspace never hangs the server.
        try:
            # Installed `silisocs.plugins` entry points register their panels,
            # event semantics, providers, ... exactly as a run would see them.
            self.phase = "Loading plugins"
            from silisocs.runtime.plugins import load_plugins  # noqa: PLC0415

            load_plugins(None)
            self.phase = "Loading the scenario composer"
            importlib.import_module("silisocs.studio.preflight")
            self.phase = "Indexing workspace extensions"
            self._workspace.extension_catalog()
        finally:
            self.phase = "Ready"
            self._done.set()


def _is_page_load(request) -> bool:
    """Whether a request is a browser navigation — the only thing the gate holds.

    API clients and the assets a page pulls in are never held: they either do
    not need the warm workspace or block on the same lock they always did.
    """
    return (
        request.method == "GET"
        and not request.url.path.startswith("/api")
        and "text/html" in request.headers.get("accept", "")
    )


def _unhandled_error_handler():
    """Build the app-wide handler for an exception no route turned into a response."""
    from fastapi.responses import JSONResponse

    async def unhandled_error(request, exc: Exception):
        """Answer an unhandled failure with the error, not with a blank wall.

        Starlette's default is the bare string "Internal Server Error", which
        tells a user nothing and a client nothing it can display. This surfaces
        the failure in the same ``{"detail": ...}`` envelope every deliberate
        HTTPException uses (so the browser's toast renders it like any other
        error) and logs the traceback server-side. It classifies nothing and
        recovers nothing: a 500 stays a 500.

        The body carries the exception TYPE and points at the log, not
        ``str(exc)``: an unhandled message is arbitrary text (absolute paths,
        config values, a provider's response) and a token-holding reader is not
        necessarily the operator. The full message stays in the server log,
        which the operator already has.
        """
        _log.exception("Unhandled Studio error: %s %s", request.method, request.url.path)
        return JSONResponse(
            {"detail": f"{type(exc).__name__} — see the Studio server log for the traceback"},
            status_code=500,
        )

    return unhandled_error


def _build_assets(package: Path) -> dict[str, CachedAsset]:
    """Read the static bodies Studio serves, once at startup.

    These bodies only change when the package does. Brand custom properties
    (light + dark) come from silisocs.design — Python stays the single source of
    truth; studio.css holds layout only.
    """
    return {
        "tokens.css": CachedAsset.build(
            css_variables() + (package / "static" / "studio.css").read_text(encoding="utf-8"),
            "text/css",
        ),
        # The analysis layer's shared rendering assets (see analysis.report):
        # the vendored chart runtimes under stable names, and panels.js.
        "plotly.js": CachedAsset.build(
            (ASSETS_DIR / "plotly.min.js").read_text(encoding="utf-8"), "text/javascript"
        ),
        "cytoscape.js": CachedAsset.build(
            (ASSETS_DIR / "cytoscape.min.js").read_text(encoding="utf-8"), "text/javascript"
        ),
        # panels.js plus Studio's own scripts: boot/shell and one module per page area.
        **{
            path.name: CachedAsset.build(path.read_text(encoding="utf-8"), "text/javascript")
            for path in (ASSETS_DIR / "panels.js", *sorted((package / "static").glob("*.js")))
        },
        "manrope.woff2": CachedAsset.build_bytes(
            (package.parent / "design" / "fonts" / "manrope-latin-variable.woff2").read_bytes(),
            "font/woff2",
        ),
    }


def _install_warmup_gate(app, warmup: StudioWarmup, templates) -> None:
    """Answer page loads with the warming screen until the warm-up finishes."""

    @app.middleware("http")
    async def hold_pages_until_warm(request, call_next):
        if warmup.ready or not _is_page_load(request):
            return await call_next(request)
        if await asyncio.to_thread(warmup.wait, _WARMUP_GRACE_SECONDS):
            return await call_next(request)
        return templates.TemplateResponse(
            request,
            "warming.html",
            {"phase": warmup.phase},
            status_code=503,
            headers={"Retry-After": "1", "Cache-Control": "no-store"},
        )


def _token_cookie_redirect(request, cookie: str, token: str):
    """Trade a ``?token=`` query for the session cookie, redirecting without it.

    The redirect targets the same URL WITHOUT the token so the secret never
    lands in history or copied links. One leading slash keeps the target on
    this origin (`//x` would not).
    """
    from fastapi.responses import RedirectResponse, Response

    stripped = urlencode([(k, v) for k, v in request.query_params.multi_items() if k != "token"])
    target = "/" + request.url.path.lstrip("/") + (f"?{stripped}" if stripped else "")
    response: Response = RedirectResponse(target, status_code=303)
    response.set_cookie(cookie, token, httponly=True, samesite="lax")
    return response


def _install_control_plane_guard(app, hosts: frozenset[str], token: str) -> None:
    """Require an allowed Host, a same-origin caller, and the control-plane token."""
    from fastapi.responses import Response

    @app.middleware("http")
    async def protect_control_plane(request, call_next):
        # Nothing here trusts the client's address: on a shared host every other
        # user is "localhost" too, so reads and writes alike need the token.
        host = request.headers.get("host", "")
        if _host_name(host) not in hosts:
            return Response(
                f"Studio does not answer to host {host!r}; start it with "
                f"--allow-host {_host_name(host) or '<name>'} to allow it",
                status_code=400,
            )
        if request.url.path.startswith("/viewers/") and request.method in ("GET", "HEAD"):
            # A viewer page runs in a sandboxed iframe: opaque origin (it sends
            # `Origin: null`) and no Studio cookie. The dispatcher authorizes it
            # by its capability path, minted by the token-gated start route.
            return await call_next(request)
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != host:
            # A browser attaches Origin to cross-origin requests (another site,
            # or another port on this host); only Studio's own pages may call it.
            return Response("Cross-origin Studio request rejected", status_code=403)
        # Cookies are shared across ports, so each Studio names its own.
        cookie = f"{TOKEN_COOKIE}_{request.url.port or 80}"
        scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
        via_query = request.query_params.get("token", "")
        supplied = (
            bearer if scheme.lower() == "bearer" else "",
            request.cookies.get(cookie, ""),
            via_query,
        )
        if not any(_token_matches(value, token) for value in supplied):
            return Response(
                "Studio authorization required: open the tokenized URL silisocs-studio "
                "printed at startup (…/?token=…).",
                status_code=401,
            )
        if _token_matches(via_query, token) and request.method == "GET":
            return _token_cookie_redirect(request, cookie, token)
        return await call_next(request)


def _include_domain_routers(app) -> None:
    """Register one router per Studio domain, in matching order."""
    # Imported here, not at module scope: every router module imports FastAPI.
    from silisocs.studio.routes import analysis, forms_api, pages, repositories, runs
    from silisocs.studio.routes import jobs as job_routes
    from silisocs.studio.routes import scenarios as scenario_routes
    from silisocs.studio.routes import studies as study_routes
    from silisocs.studio.routes import viewers as viewer_routes

    # `runs` is last because its /api/runs/{run_id:path} catch-all would
    # otherwise shadow the run-scoped analysis routes.
    app.include_router(pages.router)
    app.include_router(scenario_routes.router)
    app.include_router(repositories.router)
    app.include_router(forms_api.router)
    app.include_router(study_routes.router)
    app.include_router(analysis.router)
    app.include_router(job_routes.router)
    app.include_router(viewer_routes.router)
    app.include_router(runs.router)


def create_app(
    output_root: str | Path = "outputs",
    *,
    state_dir: str | Path | None = None,
    repo_root: str | Path = ".",
    max_concurrent_runs: int = 1,
    scenario_repositories: tuple[str | Path, ...] = (),
    auth_token: str | None = None,
    allowed_hosts: Iterable[str] = (),
):
    """Create Studio, keeping FastAPI/Jinja imports inside the optional extra.

    Every request needs the control-plane token (``auth_token``, else
    ``STUDIO_AUTH_TOKEN``, else a random one generated here and exposed as
    ``app.state.studio.auth_token`` for the launcher to print), and must address
    Studio by a local host name or one of ``allowed_hosts``.
    """
    try:
        from fastapi import FastAPI
        from fastapi.middleware.gzip import GZipMiddleware
        from fastapi.templating import Jinja2Templates
    except ImportError as exc:
        raise RuntimeError('Silisocs Studio requires: pip install "silisocs[studio]"') from exc

    root = Path(output_root).resolve()
    repository = Path(repo_root).resolve()
    configured_state = state_dir or os.environ.get("SILISOCS_STUDIO_STATE")
    studio_state = Path(configured_state or repository / ".silisocs").expanduser()
    jobs = JobManager(
        studio_state,
        output_root=root,
        max_concurrent_runs=max_concurrent_runs,
    )
    workspace = WorkspaceCatalog(
        repository,
        repository / ".silisocs",
        additional=scenario_repositories,
    )
    plugin_pages = load_studio_pages()
    package = Path(__file__).resolve().parent
    # Studio's pages, plus the analysis layer's shared ``_output.html`` macro.
    templates = Jinja2Templates(directory=[str(package / "templates"), str(ASSETS_DIR)])
    templates.env.globals["plugin_pages"] = plugin_pages

    token = auth_token or os.environ.get("STUDIO_AUTH_TOKEN") or secrets.token_urlsafe(32)
    hosts = LOCAL_HOSTS | {_host_name(host) for host in allowed_hosts if host}
    viewers = ViewerDispatch()
    # Started here, not in the lifespan: the server must be answering while it
    # warms, and a plain (lifespan-less) ``TestClient`` gets the same app.
    warmup = StudioWarmup(workspace)
    warmup.start()

    @asynccontextmanager
    async def lifespan(_app):
        yield
        # Mounted sub-apps never see lifespan events, so their database
        # connections are closed through the dispatcher.
        viewers.close()
        jobs.close()

    app = FastAPI(
        title="Silisocs Studio",
        version="1.0",
        docs_url="/api/docs",
        redoc_url=None,
        lifespan=lifespan,
    )
    app.add_exception_handler(Exception, _unhandled_error_handler())

    assets = _build_assets(package)
    # Pages reference assets by content version, so a browser holding an old
    # copy under its long-lived cache header fetches the new one after an upgrade.
    versions = {name: asset.etag.strip('"')[:12] for name, asset in assets.items()}
    templates.env.globals["asset"] = lambda name: f"/assets/{name}?v={versions[name]}"

    # Everything the routers need, resolved once and typed. They read it through
    # `studio_state(request)`, so nothing here is a module-level singleton: one
    # process can host several Studio apps with different roots.
    app.state.studio = StudioState(
        output_root=root,
        repo_root=repository,
        studio_state=studio_state,
        jobs=jobs,
        workspace=workspace,
        scenarios=workspace.scenario_repository(),
        studies=StudyRepository(repository / "experiments" / "studies"),
        plugin_pages=plugin_pages,
        templates=templates,
        warmup=warmup,
        assets=assets,
        viewers=viewers,
        auth_token=token,
    )

    for page in plugin_pages:
        app.include_router(page.router)

    # Registered BEFORE the auth middleware on purpose: Starlette runs the
    # last-registered middleware outermost, so the warming screen is served
    # behind `protect_control_plane`, never in front of it.
    _install_warmup_gate(app, warmup, templates)
    _install_control_plane_guard(app, hosts, token)

    # Outermost: compresses pages and the vendored bundles (plotly alone is
    # 1.3 MB); Starlette never buffers a text/event-stream response.
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    # Registration order is the matching order: plugin pages first (a plugin may
    # own a path Studio also serves), then one router per domain.
    _include_domain_routers(app)

    # Mounted last: a mount matches by prefix, so it must not shadow the routes
    # above. Viewer apps are built on first request, not here — runs are
    # discovered per request.
    app.mount("/viewers", viewers)

    return app
