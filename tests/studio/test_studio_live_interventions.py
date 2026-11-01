"""Studio's side of live interventions: queue a request, list and export what applied.

The run takes, checks and records the request (``simulation_engines.control`` /
``interventions.schedule``); these tests pin what Studio does around it.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

pytest.importorskip("fastapi")

from silisocs.evaluations.run_artifact import RunArtifact
from silisocs.simulation_engines import control as control_module
from silisocs.simulation_engines import interventions as interventions_package
from silisocs.simulation_engines.interventions import schedule as schedule_module
from silisocs.studio.app import create_app
from silisocs.studio.interventions import exported_schedule
from silisocs.studio.jobs import JobManager
from tests.studio._client import studio_client


def _until(predicate: Any, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        time.sleep(0.05)


def _effective_config(run: Path, *, gms: list[str] | None = None) -> None:
    env: dict[str, Any] = {"gm": {"name": "town"}}
    if gms:
        env["gm_orchestration"] = {"gms": [{"gm_name": name} for name in gms]}
    config = {
        "env": env,
        "agents": {"persona_pipeline": {"classes": {"user": {"flow_tag": "default"}}}},
    }
    run.mkdir(parents=True, exist_ok=True)
    (run / "effective_config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")


@pytest.fixture
def requests_written(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Stand in for the runtime's request writer and validator (pinned by their own tests)."""
    from silisocs.simulation_engines.interventions.base import validate_gm_target
    from silisocs.simulation_engines.interventions.schedule import _parse_action

    written: list[tuple[str, dict[str, Any]]] = []

    def write(output_dir: Any, action: dict[str, Any]) -> dict[str, Any]:
        request = {"id": f"r{len(written)}", "action": dict(action)}
        written.append((str(output_dir), dict(action)))
        return request

    def validate(action: dict[str, Any], *, gm_names: Any, flow_names: Any) -> None:
        parsed = _parse_action(action, where="intervene")
        parsed.handler.validate(parsed.config, gm_names=gm_names, flow_names=flow_names)
        validate_gm_target(action, gm_names)

    monkeypatch.setattr(control_module, "write_intervention_request", write, raising=False)
    if not hasattr(schedule_module, "validate_intervention_action"):
        monkeypatch.setattr(
            schedule_module, "validate_intervention_action", validate, raising=False
        )
    return written


def _running_job(manager: JobManager, run: Path, *, interactive: bool = True) -> Any:
    job = manager.submit(
        kind="run",
        command=[sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=run.parent,
        output_dir=run,
        control_path=run / "run.control" if interactive else None,
    )
    _until(lambda: manager.store.get(job.id).status == "running")
    return job


def test_a_request_is_checked_then_queued_for_the_held_episode(
    tmp_path: Path, requests_written: list[tuple[str, dict[str, Any]]]
) -> None:
    run = tmp_path / "outputs" / "run"
    _effective_config(run)
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    job = _running_job(manager, run)
    try:
        # Free-running: it applies at the next boundary.
        queued = manager.intervene(job.id, {"kind": "ban_agents", "agents": ["Alice"]})
        assert queued["applies_at"] == "next step boundary"
        assert requests_written == [(str(run), {"kind": "ban_agents", "agents": ["Alice"]})]
        # Paused before episode 3: it applies exactly there.
        (run / "run_events.jsonl").write_text(
            json.dumps({"kind": "held", "step": 3, "ts": time.time()}) + "\n", encoding="utf-8"
        )
        held = manager.intervene(job.id, {"kind": "set_recsys", "recsys_type": "twhin"})
        assert held["applies_at"] == 3
        # A mistake is refused here, before anything is written.
        with pytest.raises(ValueError, match="unknown intervention kind"):
            manager.intervene(job.id, {"kind": "set_recsy"})
        with pytest.raises(ValueError, match="unknown key"):
            manager.intervene(job.id, {"kind": "set_recsys", "recsys": "twhin"})
        with pytest.raises(ValueError, match="'kind'"):
            manager.intervene(job.id, ["not", "a", "mapping"])
        assert len(requests_written) == 2
    finally:
        manager.stop(job.id, grace_seconds=0.2)


def test_several_game_masters_need_a_named_one(
    tmp_path: Path, requests_written: list[tuple[str, dict[str, Any]]]
) -> None:
    run = tmp_path / "outputs" / "run"
    _effective_config(run, gms=["arm_a", "arm_b"])
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    job = _running_job(manager, run)
    try:
        with pytest.raises(ValueError, match="explicit 'gm'"):
            manager.intervene(job.id, {"kind": "set_recsys", "recsys_type": "twhin"})
        with pytest.raises(ValueError, match="unknown game master 'arm_c'"):
            manager.intervene(job.id, {"kind": "set_recsys", "recsys_type": "x", "gm": "arm_c"})
        manager.intervene(job.id, {"kind": "set_recsys", "recsys_type": "twhin", "gm": "arm_b"})
        assert len(requests_written) == 1
    finally:
        manager.stop(job.id, grace_seconds=0.2)


def test_only_a_running_interactive_job_takes_interventions(
    tmp_path: Path, requests_written: list[tuple[str, dict[str, Any]]]
) -> None:
    run = tmp_path / "outputs" / "run"
    _effective_config(run)
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    plain = _running_job(manager, run, interactive=False)
    with pytest.raises(ValueError, match="not interactive"):
        manager.intervene(plain.id, {"kind": "ban_agents", "agents": ["Alice"]})
    manager.stop(plain.id, grace_seconds=0.2)
    ended = _running_job(manager, tmp_path / "outputs" / "other")
    manager.stop(ended.id, grace_seconds=0.2)
    with pytest.raises(ValueError, match="only apply to a running run"):
        manager.intervene(ended.id, {"kind": "ban_agents", "agents": ["Alice"]})
    assert requests_written == []


def test_the_route_takes_yaml_and_reports_mistakes(
    tmp_path: Path, requests_written: list[tuple[str, dict[str, Any]]]
) -> None:
    run = tmp_path / "outputs" / "run"
    _effective_config(run)
    app = create_app(tmp_path, state_dir=tmp_path / "state", repo_root=tmp_path)
    client = studio_client(app)
    manager = app.state.studio.jobs
    job = _running_job(manager, run)
    try:
        url = f"/api/jobs/{job.id}/intervene"
        sent = client.post(url, json={"action_yaml": "kind: ban_agents\nagents: [Alice]\n"})
        assert sent.status_code == 200, sent.text
        assert requests_written[-1][1] == {"kind": "ban_agents", "agents": ["Alice"]}
        assert client.post(url, json={"action_yaml": "kind: [unclosed"}).status_code == 422
        refused = client.post(url, json={"action": {"kind": "nope"}})
        assert refused.status_code == 422
        assert "unknown intervention kind" in refused.json()["detail"]
        assert client.post("/api/jobs/missing/intervene", json={"action": {}}).status_code == 404
    finally:
        manager.stop(job.id, grace_seconds=0.2)


def test_templates_route_lists_a_skeleton_per_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not hasattr(interventions_package, "intervention_templates"):
        monkeypatch.setattr(
            interventions_package,
            "intervention_templates",
            lambda: {"ban_agents": {"action": {"kind": "ban_agents", "agents": None}}},
            raising=False,
        )
    client = studio_client(create_app(tmp_path, state_dir=tmp_path / "state", repo_root=tmp_path))
    templates = client.get("/api/interventions/templates").json()
    assert templates["ban_agents"]["action"]["kind"] == "ban_agents"


def test_the_export_merges_configured_and_live_in_firing_order() -> None:
    artifact = SimpleNamespace(
        effective_config={
            "interventions": [
                {"at_step": 4, "actions": [{"kind": "unban_agents", "agents": ["Alice"]}]},
                {"at_step": 2, "actions": [{"kind": "set_recsys", "recsys_type": "twhin"}]},
            ]
        },
        live_interventions=lambda: [
            {"id": "a", "at_step": 2, "action": {"kind": "ban_agents", "agents": ["Alice"]}},
            {
                "id": "b",
                "at_step": 1,
                "action": {"kind": "inject_post", "author": "N", "text": "x"},
            },
        ],
    )
    assert [
        (entry["at_step"], entry["actions"][0]["kind"]) for entry in exported_schedule(artifact)
    ] == [
        (1, "inject_post"),
        (2, "set_recsys"),
        (2, "ban_agents"),
        (4, "unban_agents"),
    ]


def test_the_run_page_lists_live_interventions_and_exports_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = tmp_path / "demo" / "run-1"
    run.mkdir(parents=True)
    (run / "effective_config.yaml").write_text(
        yaml.safe_dump(
            {
                "interventions": [
                    {"at_step": 0, "actions": [{"kind": "ban_agents", "agents": ["B"]}]}
                ]
            }
        ),
        encoding="utf-8",
    )
    (run / "run_manifest.json").write_text(
        json.dumps(
            {
                "status": "success",
                "scenario": "demo",
                "num_agents": 1,
                "num_steps": 2,
                "artifacts": {"effective_config": "effective_config.yaml"},
            }
        )
    )
    rows = [{"id": "a", "at_step": 1, "action": {"kind": "set_recsys", "recsys_type": "twhin"}}]
    monkeypatch.setattr(RunArtifact, "live_interventions", lambda self: rows, raising=False)
    client = studio_client(create_app(tmp_path, state_dir=tmp_path / "state", repo_root=tmp_path))
    page = client.get("/runs/demo/run-1?tab=overview").text
    assert 'data-testid="live-interventions"' in page
    assert "set_recsys" in page
    exported = yaml.safe_load(client.get("/api/interventions/export?run=demo/run-1").text)
    assert exported == {
        "interventions": [
            {"at_step": 0, "actions": [{"kind": "ban_agents", "agents": ["B"]}]},
            {"at_step": 1, "actions": [{"kind": "set_recsys", "recsys_type": "twhin"}]},
        ]
    }
