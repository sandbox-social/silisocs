"""Platform viewers: start one for a run (embedded or subprocess) and poll it."""
#
# D103: a route handler's contract is its decorator (method + path) and its
# return shape; the ones with a non-obvious rule carry a docstring.

import socket

from fastapi import APIRouter, HTTPException, Request

from silisocs.environments.backends.viewer_source import ViewerFactoryError, load_viewer_factory
from silisocs.studio.jobs import TERMINAL_STATUSES, allocate_port
from silisocs.studio.routes.lookups import installed_backend_classes, record_or_404
from silisocs.studio.routes.projections import job_json
from silisocs.studio.state import StudioState, studio_state
from silisocs.studio.viewers import (
    RunViewer,
    find_viewer,
    run_viewers,
    visualizer_plan,
)

router = APIRouter()


def _port_is_serving(port: int, host: str = "127.0.0.1") -> bool:
    """Whether something is accepting connections on a loopback port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.25)
        return probe.connect_ex((host, int(port))) == 0


def _viewer_or_404(state: StudioState, run_path, viewer_key: str) -> RunViewer:
    """The run's viewer named by ``viewer_key`` (a GM name, or a unique backend type)."""
    viewer = find_viewer(run_viewers(run_path, installed_backend_classes(state)), viewer_key)
    if viewer is None:
        raise HTTPException(status_code=404, detail="No platform viewer for this run's backend")
    return viewer


def _viewer_job(state: StudioState, identity: str, *statuses: str):
    return next(
        (
            job
            for job in state.jobs.store.list(*statuses)
            if job.kind == "viewer" and job.scenario == identity
        ),
        None,
    )


@router.post("/api/viewers/{run_id:path}/{viewer_key}")
def api_start_viewer(request: Request, run_id: str, viewer_key: str):
    """Start the viewer ``viewer_key`` names: a game-master name, or a unique backend type."""
    state = studio_state(request)
    record = record_or_404(state, run_id)
    viewer = _viewer_or_404(state, record.path, viewer_key)
    # A viewer declaring an ASGI factory is mounted in-process and needs no
    # process, port, or readiness wait: it is ready the moment we answer. A
    # declared factory that cannot be loaded is a broken install, reported as such.
    try:
        factory = load_viewer_factory(viewer.spec)
    except ViewerFactoryError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if factory is not None:
        return {"mode": "embedded", "url": state.viewers.grant(viewer)}
    identity = f"{record.id}:{viewer_key}"
    status_url = f"/api/viewers/{record.id}/{viewer_key}/status"
    existing = _viewer_job(state, identity, "running")
    if existing:
        return {
            **job_json(state, existing),
            "mode": "subprocess",
            "url": f"http://127.0.0.1:{existing.port}",
            "status_url": status_url,
        }
    port = allocate_port()
    try:
        plan = visualizer_plan(viewer, port=port)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if plan.missing_extra:
        raise HTTPException(
            status_code=409,
            detail=f'Install the "{plan.missing_extra}" extra to launch this viewer',
        )
    job = state.jobs.submit(
        kind="viewer",
        command=plan.cmd,
        cwd=state.repo_root,
        scenario=identity,
        snapshot={
            "run_id": record.id,
            "backend_type": viewer.backend_type,
            "game_master": viewer.game_master,
            "database": str(viewer.database),
        },
        output_dir=record.path,
        port=port,
        env=plan.env,
    )
    return {**job_json(state, job), "mode": "subprocess", "url": plan.url, "status_url": status_url}


@router.get("/api/viewers/{run_id:path}/{viewer_key}/status")
def api_viewer_status(request: Request, run_id: str, viewer_key: str):
    """Whether a subprocess viewer is actually serving yet.

    A launched process is not a bound port: the job goes 'running' at spawn,
    while the server only listens once its imports finish. Clients must wait
    on this, not on the job status.
    """
    state = studio_state(request)
    record = record_or_404(state, run_id)
    job = _viewer_job(state, f"{record.id}:{viewer_key}")
    if job is None:
        return {"state": "absent", "detail": "No viewer has been started for this run."}
    if job.status in TERMINAL_STATUSES:
        code = job.exit_code
        detail = (
            f"Viewer process exited (code {code})."
            if code is not None
            else f"Viewer process {job.status}."
        )
        return {"state": "failed", "detail": detail, "status": job.status}
    if job.port and _port_is_serving(job.port):
        return {"state": "ready", "url": f"http://127.0.0.1:{job.port}"}
    return {"state": "starting", "status": job.status}
