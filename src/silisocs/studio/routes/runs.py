"""The run catalog, the run detail page, and the raw run event streams.

Registered LAST in ``create_app``: ``/api/runs/{run_id:path}`` is a greedy
catch-all, so it would shadow every suffix route (``/views/…``, ``/panels/…``,
``/report``) if it were registered ahead of them.
"""
#
# D103: a route handler's contract is its decorator (method + path) and its
# return shape; the ones with a non-obvious rule carry a docstring.
#
# NOTE: no `from __future__ import annotations` in the route modules. FastAPI
# resolves handler annotations at registration time; keeping them real objects
# is the contract the whole router surface relies on.

import shlex
from difflib import unified_diff
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from silisocs.analysis import backend_choices
from silisocs.analysis.views import build_view
from silisocs.studio.catalog import arrange_runs, discover_runs
from silisocs.studio.interventions import applied_live_interventions, exported_schedule_yaml
from silisocs.studio.jobs.tail import episode_label, growth_label, tail_text
from silisocs.studio.routes.lookups import (
    discover_all_runs,
    installed_backend_classes,
    record_or_404,
    run_view_names,
    scenario_roots,
    view_or_404,
)
from silisocs.studio.routes.params import panel_param_overrides
from silisocs.studio.routes.projections import resolve_run_links, run_json
from silisocs.studio.scenario_repository import ScenarioRepository
from silisocs.studio.state import StudioState, studio_state
from silisocs.studio.viewers import run_viewers, viewer_keys

router = APIRouter()


def _lineage_graph(current: Any, records: list[Any]) -> list[dict[str, Any]]:
    """Project manifest parent links into the current run's connected family."""
    by_id = {record.id: record for record in records}
    by_id.setdefault(current.id, current)
    parents = {
        record.id: str(record.artifact.lineage.get("parent_run_id") or "")
        for record in by_id.values()
    }
    connected = {current.id}
    changed = True
    while changed:
        changed = False
        for run_id in tuple(connected):
            parent_id = parents.get(run_id, "")
            if parent_id in by_id and parent_id not in connected:
                connected.add(parent_id)
                changed = True
        for run_id, parent_id in parents.items():
            if run_id not in connected and parent_id in connected:
                connected.add(run_id)
                changed = True

    children: dict[str, list[str]] = {run_id: [] for run_id in connected}
    roots: list[str] = []
    for run_id in connected:
        parent_id = parents.get(run_id, "")
        if parent_id in connected:
            children[parent_id].append(run_id)
        else:
            roots.append(run_id)
    for values in children.values():
        values.sort(key=lambda run_id: (by_id[run_id].modified, run_id))
    roots.sort(key=lambda run_id: (by_id[run_id].modified, run_id))

    nodes: list[dict[str, Any]] = []
    queue = [(run_id, 0) for run_id in roots]
    while queue:
        run_id, depth = queue.pop(0)
        record = by_id[run_id]
        lineage = record.artifact.lineage
        nodes.append(
            {
                "id": run_id,
                "label": str(lineage.get("id") or record.path.name),
                "status": str(record.artifact.status or "unknown"),
                "mode": str(lineage.get("mode") or "root"),
                "checkpoint_step": lineage.get("checkpoint_step"),
                "depth": depth,
                "current": run_id == current.id,
            }
        )
        queue.extend((child_id, depth + 1) for child_id in children[run_id])
    return nodes if len(nodes) > 1 or bool(current.artifact.lineage) else []


def _lineage_records(state: Any, current: Any) -> list[Any]:
    """The runs that can share ``current``'s family: every branch run plus its ancestors.

    Branch children all live under ``<output root>/branches/``, so a root run's
    page finds its descendants there; ``_lineage_graph`` keeps the connected ones.
    """
    records: dict[str, Any] = {current.id: current}
    for record in discover_runs(state.output_root, subtree="branches"):
        records.setdefault(record.id, record)
    parent_id = str(current.artifact.lineage.get("parent_run_id") or "")
    seen: set[str] = set()
    while parent_id and parent_id not in seen:
        seen.add(parent_id)
        try:
            parent = record_or_404(state, parent_id)
        except HTTPException:
            break
        records[parent.id] = parent
        parent_id = str(parent.artifact.lineage.get("parent_run_id") or "")
    return list(records.values())


def _run_facets(artifact: Any) -> dict[str, Any]:
    """Episode range and agent list a run's shell controls draw choices from."""
    max_episode = -1
    action_count = 0
    agents: set[str] = set()
    probes: set[str] = set()
    for row in artifact.actions:
        action_count += 1
        episode = row.get("episode")
        if isinstance(episode, int):
            max_episode = max(max_episode, episode)
        source = row.get("source_user")
        if source:
            agents.add(str(source))
    for row in artifact.probes:
        episode = row.get("episode")
        if isinstance(episode, int):
            max_episode = max(max_episode, episode)
        if row.get("label"):
            probes.add(str(row["label"]))
    return {
        "max_episode": max_episode,
        "action_count": action_count,
        "agents": sorted(agents),
        "probes": sorted(probes),
        # The run's backends (types, or record names when two share a type);
        # backend_select controls render only when a run actually has more than one.
        "backends": backend_choices(artifact),
    }


def _watch_snapshot(artifact: Any, job: Any, facets: dict[str, Any]) -> dict[str, Any]:
    """Initial Watch ribbon labels, worded by the same functions as the live stream."""
    status = str(artifact.status or job.status)
    total_steps = artifact.num_steps
    latest_episode = int(facets.get("max_episode", -1))
    if artifact.is_complete and total_steps:
        step = episode_label(total_steps - 1, total_steps, finished=True)
    elif latest_episode >= 0:
        step = episode_label(latest_episode, total_steps, finished=False)
    else:
        step = "Waiting for events"

    started = job.started_at or job.created_at
    ended = job.ended_at or started
    elapsed = max(0, int(ended - started))
    usage = artifact.llm_usage or {}
    totals = usage.get("totals", {}) if isinstance(usage, dict) else {}
    tokens = totals.get("total_tokens") if isinstance(totals, dict) else None
    cost = usage.get("estimated_cost_usd") if isinstance(usage, dict) else None
    usage_label = (
        f"${float(cost):.4f} estimated"
        if cost is not None
        else f"{int(tokens):,} tokens"
        if tokens is not None
        else "Usage pending"
    )
    return {
        "status": status,
        "step": step,
        "elapsed": f"{elapsed // 60}:{elapsed % 60:02d} elapsed",
        "actions": growth_label("action", int(facets.get("action_count", 0))),
        "usage": usage_label,
    }


def _merge_mapping(target: dict[str, Any], source: dict[str, Any]) -> None:
    """Recursively merge YAML mappings while preserving their source order."""
    for key, value in source.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge_mapping(target[key], value)
        else:
            target[key] = value


def _scenario_baseline_text(state: StudioState, scenario_name: str | None) -> str:
    """Project a scenario's authored config groups into one comparable document."""
    roots = scenario_roots(state, scenario_name)
    if not roots:
        return ""
    try:
        scenario = ScenarioRepository(roots[0]).load(str(scenario_name))
    except (KeyError, ValueError):
        return ""

    baseline: dict[str, Any] = {}
    packages = {
        "world/default.yaml": None,
        "agents/default.yaml": "agents",
        "sim.yaml": "sim",
        "env.yaml": "env",
        "eval.yaml": "eval",
    }
    for relative, package_name in packages.items():
        document = scenario["files"].get(relative)
        if not document:
            continue
        parsed = yaml.safe_load(document["text"]) or {}
        if not isinstance(parsed, dict):
            continue
        if package_name is None:
            _merge_mapping(baseline, parsed)
        else:
            package = baseline.setdefault(package_name, {})
            if isinstance(package, dict):
                _merge_mapping(package, parsed)
    return yaml.safe_dump(baseline, sort_keys=False, allow_unicode=True)


def _config_diff_lines(baseline: str, effective: str) -> list[dict[str, str]]:
    """Return escaped-by-Jinja diff rows with stable semantic classes."""
    if not effective:
        return []
    if not baseline:
        return []
    rows = []
    for line in unified_diff(
        baseline.splitlines(),
        effective.splitlines(),
        fromfile="scenario baseline",
        tofile="effective run config",
        lineterm="",
    ):
        if line.startswith(("+++", "---")):
            kind = "header"
        elif line.startswith("+"):
            kind = "addition"
        elif line.startswith("-"):
            kind = "removal"
        elif line.startswith("@@"):
            kind = "hunk"
        else:
            kind = "context"
        rows.append({"kind": kind, "text": line})
    return rows


@router.get("/runs", response_class=HTMLResponse)
def runs_page(request: Request, q: str = "", status: str = "", sort: str = "recent"):
    state = studio_state(request)
    records = discover_all_runs(state)
    statuses = sorted({record.artifact.status or "unknown" for record in records})
    return state.templates.TemplateResponse(
        request,
        "runs.html",
        {
            "runs": arrange_runs(records, query=q, status=status, sort=sort),
            "statuses": statuses,
            "filters": {"q": q, "status": status, "sort": sort},
            "active": "runs",
        },
    )


def _checkpoint_listing(run_dir: Path) -> tuple[list[int], str | None]:
    """Return the run's checkpoint steps, plus the error a malformed listing raised."""
    from silisocs.runtime.checkpointing import list_checkpoint_steps  # noqa: PLC0415

    try:
        return list_checkpoint_steps(run_dir), None
    except FileNotFoundError:
        return [], None
    except ValueError as exc:  # a malformed checkpoint file name: say so, don't 500
        return [], str(exc)


def _parent_study(studies: Any, run_dir: Path) -> Any:
    """Return the study a run under the studies root belongs to, else ``None``.

    Surfacing it gives the way back, so study -> run -> study navigation
    closes the loop.
    """
    run_path = run_dir.resolve()
    if not run_path.is_relative_to(studies.root.resolve()):
        return None
    segments = run_path.relative_to(studies.root.resolve()).parts
    if not segments:
        return None
    try:
        return studies.load(segments[0], include_definition=False, include_board=False)
    except (KeyError, ValueError):
        return None


def _reproduce_command(state: StudioState, record: Any) -> str:
    """Return the shell command that reruns a run's scenario, else reports on it."""
    scenario = record.artifact.scenario
    roots = scenario_roots(state, scenario)
    if roots:
        scenario_path = roots[0] / str(scenario) / "conf"
        return f"uv run silisocs --config-path {shlex.quote(str(scenario_path))}"
    return f"uv run silisocs-report {shlex.quote(str(record.path))}"


@router.get("/runs/{run_id:path}", response_class=HTMLResponse)
def run_page(
    request: Request,
    run_id: str,
    view: str = "overview",
    tab: str | None = None,
):
    state = studio_state(request)
    record = record_or_404(state, run_id)
    lineage_graph = _lineage_graph(record, _lineage_records(state, record))
    related_job = state.jobs.store.for_output(record.path)
    checkpoint_steps, checkpoint_error = _checkpoint_listing(record.path)
    backend_branchable = record.artifact.supports_checkpoint_branching
    active_tab = tab or (
        "watch" if related_job and related_job.status in {"queued", "running"} else "overview"
    )
    if active_tab not in {"overview", "watch", "platform", "analyze", "config", "logs"}:
        raise HTTPException(status_code=404, detail=f"Unknown run tab {active_tab!r}")

    # The view name is always validated — ?view=nope is a bad request on any
    # tab — but each tab pays only for its own data: building every panel
    # parses the run's event logs, which the Config and Logs tabs never show.
    selected_view = view_or_404(state, view, record.artifact.scenario)
    built = facets = None
    if active_tab in {"analyze", "watch"}:
        try:
            built = resolve_run_links(
                state,
                build_view(
                    selected_view,
                    record.artifact,
                    panel_param_overrides(request.query_params),
                ),
            )
        except (KeyError, ValueError) as exc:  # unknown panel in a shipped view
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        facets = _run_facets(record.artifact)

    parent_study = _parent_study(state.studies, record.path)

    effective_config = baseline_config = ""
    manifest_text = ""
    if active_tab == "config":
        effective_path = record.artifact.artifact_path("effective_config")
        effective_config = effective_path.read_text(encoding="utf-8") if effective_path else ""
        baseline_config = _scenario_baseline_text(state, record.artifact.scenario)
        manifest_text = yaml.safe_dump(record.artifact.manifest or {}, sort_keys=False)

    log_lines: list[str] = []
    log_offset = 0
    if active_tab in {"logs", "watch"} and related_job:
        log_lines, log_offset = tail_text(related_job.log_path)

    return state.templates.TemplateResponse(
        request,
        "run.html",
        {
            "record": record,
            "view": built,
            "view_name": view,
            "views": run_view_names(state, record.artifact),
            "facets": facets,
            "watch": (
                _watch_snapshot(record.artifact, related_job, facets)
                if related_job and facets is not None
                else None
            ),
            "tab": active_tab,
            "job": related_job,
            "interactive": bool(related_job and related_job.control_path),
            "checkpoint_steps": checkpoint_steps,
            "checkpoint_error": checkpoint_error,
            "branchable": bool(related_job and checkpoint_steps and backend_branchable),
            "lineage": record.artifact.lineage,
            "lineage_graph": lineage_graph,
            "parent_study": parent_study,
            # Route keys: the backend type, or the GM name when several GMs share it.
            "viewer_backends": (
                sorted(set(viewer_keys(run_viewers(record.path, installed_backend_classes(state)))))
                if active_tab == "platform"
                else []
            ),
            "effective_config": effective_config,
            "baseline_config": baseline_config,
            "baseline_available": bool(baseline_config),
            "config_diff": _config_diff_lines(baseline_config, effective_config),
            "reproduce_command": _reproduce_command(state, record),
            "live_interventions": (
                applied_live_interventions(record.artifact) if active_tab == "overview" else []
            ),
            "manifest_text": manifest_text,
            "log_lines": log_lines,
            "log_offset": log_offset,
            "active": "runs",
        },
    )


@router.get("/api/interventions/export", response_class=PlainTextResponse)
def api_interventions_export(request: Request, run: str):
    """The run's configured and live interventions as one ``interventions:`` YAML schedule."""
    record = record_or_404(studio_state(request), run)
    return PlainTextResponse(exported_schedule_yaml(record.artifact), media_type="text/yaml")


@router.get("/api/runs")
def api_runs(request: Request, q: str = "", status: str = "", sort: str = "recent"):
    records = arrange_runs(
        discover_all_runs(studio_state(request)), query=q, status=status, sort=sort
    )
    return {"items": [run_json(record) for record in records]}


@router.get("/api/runs/{run_id:path}")
def api_run(request: Request, run_id: str):
    return run_json(record_or_404(studio_state(request), run_id))
