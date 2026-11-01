"""Job control plane: the live page, listing, stopping, launching, SSE, run control."""
#
# D103: a route handler's contract is its decorator (method + path) and its
# return shape; the ones with a non-obvious rule carry a docstring.
#
# NOTE: no `from __future__ import annotations` in the route modules. FastAPI
# resolves handler annotations at registration time; keeping them real objects
# is the contract the whole router surface relies on.
#
# Handlers that touch the filesystem or subprocesses are plain `def` (FastAPI
# runs them on its threadpool); a JSON body arrives as `payload = Body(...)`,
# so a malformed or non-object body is a 422, never a 500.

import asyncio
import json
import secrets
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse

from silisocs.studio.jobs import JobEventTail
from silisocs.studio.jobs.tail import tail_text
from silisocs.studio.launch import ScenarioNotFoundError, prepare_launch, project_environment
from silisocs.studio.routes.lookups import record_or_404
from silisocs.studio.routes.params import JsonObject
from silisocs.studio.routes.projections import job_json, job_run_id
from silisocs.studio.state import studio_state

router = APIRouter()

_STREAM_POLL_SECONDS = 0.4
# An idle stream still writes a comment this often: it keeps proxies from
# timing the connection out and is how a closed tab is noticed.
_STREAM_KEEPALIVE_SECONDS = 15.0


def _branch_body(body: dict[str, Any]) -> int | None:
    checkpoint_step = body.get("checkpoint_step")
    if checkpoint_step is not None and (
        isinstance(checkpoint_step, bool) or not isinstance(checkpoint_step, int)
    ):
        raise ValueError("checkpoint_step must be an integer or null")
    return checkpoint_step


def _job_or_404(request: Request, job_id: str):
    try:
        return studio_state(request).jobs.store.get(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc


@router.get("/live", response_class=HTMLResponse)
def live_page(request: Request, job: str | None = None):
    state = studio_state(request)
    selected = _job_or_404(request, job) if job else None
    log_lines, log_offset = tail_text(selected.log_path) if selected else ([], 0)
    return state.templates.TemplateResponse(
        request,
        "live.html",
        {
            "jobs": state.jobs.store.list(),
            "job": selected,
            "run_id": job_run_id(state, selected) if selected else None,
            "interactive": bool(selected and selected.control_path),
            "log_lines": log_lines,
            "log_offset": log_offset,
            "active": "live",
        },
    )


@router.get("/api/jobs")
def api_jobs(request: Request):
    state = studio_state(request)
    return {"items": [job_json(state, job) for job in state.jobs.store.list()]}


@router.get("/api/jobs/{job_id}")
def api_job(request: Request, job_id: str):
    return job_json(studio_state(request), _job_or_404(request, job_id))


@router.post("/api/jobs/{job_id}/stop")
def api_stop_job(request: Request, job_id: str):
    state = studio_state(request)
    try:
        return job_json(state, state.jobs.stop(job_id))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc


@router.get("/api/jobs/{job_id}/stream")
async def api_job_stream(request: Request, job_id: str, log_offset: int = 0):
    """Server-sent job events; ``log_offset`` resumes the log where a page's render ended.

    Every event's ``id`` is the log byte offset read so far, so a reconnecting
    EventSource (``Last-Event-ID``) resumes the log instead of replaying it.
    Async on purpose: an idle job sleeps on the event loop instead of pinning a
    threadpool thread, and each poll's file reads run off the loop.
    """
    jobs = studio_state(request).jobs
    last_event_id = request.headers.get("last-event-id", "")
    if last_event_id.isdigit():
        log_offset = int(last_event_id)
    try:
        tail = await asyncio.to_thread(JobEventTail, jobs.store, job_id, log_offset=log_offset)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc

    async def stream():
        quiet = 0.0
        while not await request.is_disconnected():
            events = await asyncio.to_thread(tail.poll)
            for item in events:
                yield (
                    f"id: {item['id']}\nevent: {item['event']}\n"
                    f"data: {json.dumps(item['data'])}\n\n"
                )
            if tail.done:
                return
            quiet = 0.0 if events else quiet + _STREAM_POLL_SECONDS
            if quiet >= _STREAM_KEEPALIVE_SECONDS:
                quiet = 0.0
                yield ": keepalive\n\n"
            await asyncio.sleep(_STREAM_POLL_SECONDS)

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store"}
    )


@router.post("/api/launch")
def api_launch(request: Request, payload: JsonObject):
    state = studio_state(request)
    payload = dict(payload)
    source_id = str(payload.pop("source", None) or "workspace")
    try:
        source = state.workspace.source(source_id)
        spec = prepare_launch(
            payload,
            repository_root=source.path,
            scenario_root=source.scenario_root,
            output_root=state.output_root,
            draft_root=state.studio_state / "launch_configs",
        )
    except (KeyError, ScenarioNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, yaml.YAMLError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    job = state.jobs.submit(
        kind="run",
        command=spec.command,
        cwd=source.path,
        scenario=spec.scenario,
        snapshot=spec.snapshot,
        output_dir=spec.output_dir,
        env=project_environment(state, source_id),
        control_path=spec.control_path,
    )
    return job_json(state, job)


@router.post("/api/runs/{run_id:path}/branches/plan")
def api_plan_branch(request: Request, run_id: str, body: JsonObject):
    """Resolve a branch request without creating output or queueing a process."""
    from silisocs.runtime.execution.branching import plan_checkpoint_branch  # noqa: PLC0415
    from silisocs.studio.branches import find_parent_job  # noqa: PLC0415

    state = studio_state(request)
    record = record_or_404(state, run_id)
    try:
        checkpoint_step = _branch_body(body)
        find_parent_job(state.jobs, record.path)
        overrides = body.get("overrides") or []
        if not isinstance(overrides, list) or not all(isinstance(item, str) for item in overrides):
            raise ValueError("overrides must be a list of strings")
        mode = str(body.get("mode") or "exact").strip().lower()
        seed = body.get("continuation_seed")
        if mode == "resample" and seed is None:
            seed = secrets.randbelow(2**31 - 1) + 1
        plan = plan_checkpoint_branch(
            record.path,
            checkpoint_step=checkpoint_step,
            mode=mode,
            continuation_seed=seed,
            overrides=tuple(overrides),
        )
    except (ValueError, FileNotFoundError, yaml.YAMLError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "planned": True,
        "runtime_validation": "on_launch",
        "parent_run_id": run_id,
        **plan.to_dict(),
    }


@router.post("/api/runs/{run_id:path}/branches")
def api_create_branches(request: Request, run_id: str, body: JsonObject):
    """Plan a batch, then queue each child as an ordinary run."""
    from silisocs.studio.branches import (  # noqa: PLC0415
        find_parent_job,
        prepare_branches,
        submit_prepared_branches,
    )

    state = studio_state(request)
    record = record_or_404(state, run_id)
    try:
        checkpoint_step = _branch_body(body)
        interactive = body.get("interactive", True)
        start_paused = body.get("start_paused", True)
        if not isinstance(interactive, bool) or not isinstance(start_paused, bool):
            raise ValueError("interactive and start_paused must be booleans")
        branches = body.get("branches")
        if branches is None:
            branches = [
                {
                    "name": body.get("name"),
                    "mode": body.get("mode"),
                    "continuation_seed": body.get("continuation_seed"),
                    "overrides": body.get("overrides"),
                }
            ]
        if not isinstance(branches, list) or not all(isinstance(item, dict) for item in branches):
            raise ValueError("branches must be a list of objects")
        parent_job = find_parent_job(state.jobs, record.path)
        group_id, prepared, cwd, env = prepare_branches(
            parent_job=parent_job,
            parent_run_id=run_id,
            parent_run_path=record.path,
            output_root=state.output_root,
            requests=branches,
            checkpoint_step=checkpoint_step,
            interactive=interactive,
            start_paused=start_paused,
        )
        jobs = submit_prepared_branches(
            state.jobs,
            prepared,
            cwd=cwd,
            env=env,
            scenario=parent_job.scenario,
        )
    except (ValueError, FileNotFoundError, yaml.YAMLError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "group_id": group_id,
        "parent_run_id": run_id,
        "items": [
            {**job_json(state, job), "branch_id": item.id, "name": item.name, **item.plan.to_dict()}
            for job, item in zip(jobs, prepared, strict=True)
        ],
    }


@router.post("/api/jobs/{job_id}/control")
def api_job_control(request: Request, job_id: str, body: JsonObject):
    try:
        return studio_state(request).jobs.control(job_id, body)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/api/jobs/{job_id}/intervene")
def api_job_intervene(request: Request, job_id: str, body: JsonObject):
    """Queue one intervention for a live interactive run.

    The body carries the action as ``{"action": {...}}``, or as the YAML text the
    Intervene panel edits (``{"action_yaml": "..."}``).
    """
    try:
        action = body.get("action")
        if "action_yaml" in body:
            try:
                action = yaml.safe_load(str(body["action_yaml"] or ""))
            except yaml.YAMLError as exc:
                raise ValueError(f"The action is not valid YAML: {exc}") from exc
        return studio_state(request).jobs.intervene(job_id, action)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/api/interventions/templates")
def api_intervention_templates():
    """A skeleton action per registered intervention kind, for the Intervene panel."""
    from silisocs.simulation_engines.interventions import intervention_templates  # noqa: PLC0415

    return intervention_templates()
