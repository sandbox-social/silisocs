"""Regression tests for the Studio review fixes: run page, launch, lists, stream, workspace."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest
import yaml

pytest.importorskip("fastapi")

from silisocs.studio.app import create_app
from silisocs.studio.catalog import clear_discovery_cache, find_run
from silisocs.studio.jobs import Job
from silisocs.studio.routes.runs import _lineage_graph, _lineage_records
from silisocs.studio.workspace import WorkspaceCatalog
from tests.studio._client import studio_client


def _run(root: Path, run_id: str, **manifest) -> Path:
    run = root / run_id
    run.mkdir(parents=True)
    (run / "run_manifest.json").write_text(
        json.dumps({"status": "success", "scenario": "demo", "num_steps": 4, **manifest})
    )
    return run


def _app(tmp_path: Path, outputs: Path | None = None):
    clear_discovery_cache()
    return create_app(outputs or tmp_path, state_dir=tmp_path / "state", repo_root=tmp_path)


def _job(tmp_path: Path, job_id: str, output_dir: Path, **fields) -> Job:
    log = tmp_path / f"{job_id}.log"
    log.write_text(fields.pop("log", ""), encoding="utf-8")
    return Job(
        id=job_id,
        kind=fields.pop("kind", "run"),
        status=fields.pop("status", "finished"),
        pid=None,
        created_at=fields.pop("created_at", time.time()),
        started_at=1.0,
        ended_at=2.0,
        exit_code=0,
        scenario="demo",
        config_snapshot_path=None,
        output_dir=str(output_dir.resolve()),
        log_path=str(log),
        parent_study=None,
        port=None,
        command_json=json.dumps({"argv": [], "cwd": str(tmp_path), "env": {}}),
    )


def test_a_root_runs_lineage_includes_its_branch_children(tmp_path):
    outputs = tmp_path / "outputs"
    _run(outputs, "demo/root")
    _run(
        outputs,
        "branches/g1/child",
        lineage={"id": "child", "parent_run_id": "demo/root", "checkpoint_step": 2},
    )
    app = _app(tmp_path, outputs)
    state = app.state.studio
    root = find_run(outputs, "demo/root")

    graph = _lineage_graph(root, _lineage_records(state, root))

    assert [node["id"] for node in graph] == ["demo/root", "branches/g1/child"]


def test_a_malformed_checkpoint_name_does_not_break_the_run_page(tmp_path):
    run = _run(tmp_path, "demo/run-1")
    (run / "checkpoints").mkdir()
    (run / "checkpoints" / "step_x_checkpoint.json").write_text("{}")

    page = studio_client(_app(tmp_path)).get("/runs/demo/run-1")

    assert page.status_code == 200
    assert 'data-testid="checkpoint-error"' in page.text


def test_the_run_page_uses_the_run_job_not_a_viewer_on_the_same_directory(tmp_path):
    run = _run(tmp_path, "demo/run-1")
    app = _app(tmp_path)
    app.state.studio.jobs.store.insert(_job(tmp_path, "the-run", run, log="run output\n"))
    app.state.studio.jobs.store.insert(
        _job(
            tmp_path,
            "a-viewer",
            run,
            kind="viewer",
            log="viewer output\n",
            created_at=time.time() + 5,
        )
    )

    page = studio_client(app).get("/runs/demo/run-1?tab=logs").text

    assert "run output" in page
    assert "viewer output" not in page


def test_a_live_log_is_rendered_once_then_streamed_from_its_end(tmp_path):
    """The page renders the log's tail and the stream resumes at its byte size."""
    run = _run(tmp_path, "demo/run-1", status="running")
    app = _app(tmp_path)
    log = "one\ntwo\n"
    app.state.studio.jobs.store.insert(_job(tmp_path, "live", run, status="running", log=log))

    page = studio_client(app).get("/runs/demo/run-1?tab=logs").text

    assert page.count("<span>one</span>") == 1
    assert f"/api/jobs/live/stream?log_offset={len(log)}" in page


def test_watch_ribbon_counts_episodes_from_one(tmp_path):
    run = _run(tmp_path, "demo/run-1", status="running")
    (run / "action_events.jsonl").write_text(json.dumps({"episode": 2}) + "\n")
    app = _app(tmp_path)
    app.state.studio.jobs.store.insert(_job(tmp_path, "live", run, status="running"))

    page = studio_client(app).get("/runs/demo/run-1?tab=watch").text

    assert "Episode 3/4 running" in page  # episode index 2 is the third episode
    assert "1 action" in page


def test_the_job_api_names_the_run_it_produced(tmp_path):
    outputs = tmp_path / "outputs"
    run = _run(outputs, "demo/run-1")
    app = _app(tmp_path, outputs)
    app.state.studio.jobs.store.insert(_job(tmp_path, "done", run))
    app.state.studio.jobs.store.insert(_job(tmp_path, "pending", outputs / "demo" / "not-yet"))
    client = studio_client(app)

    assert client.get("/api/jobs/done").json()["run_id"] == "demo/run-1"
    assert client.get("/api/jobs/pending").json()["run_id"] is None


def test_job_stream_ends_with_done_and_resumes_the_log(tmp_path):
    run = _run(tmp_path, "demo/run-1")
    app = _app(tmp_path)
    app.state.studio.jobs.store.insert(_job(tmp_path, "done", run, log="old\nnew\n"))

    body = studio_client(app).get("/api/jobs/done/stream?log_offset=4").text

    assert '"line": "new"' in body and '"line": "old"' not in body
    assert "id: 8\nevent: log_line" in body  # each line's id is the offset after it
    assert body.rstrip().splitlines()[-2] == "event: done"

    # A reconnecting EventSource resumes after the last event it saw.
    resumed = studio_client(app).get("/api/jobs/done/stream", headers={"Last-Event-ID": "4"}).text
    assert '"line": "new"' in resumed and '"line": "old"' not in resumed


def test_a_huge_log_is_streamed_in_bounded_chunks(tmp_path):
    from silisocs.studio.jobs import JobEventTail

    run = _run(tmp_path, "demo/run-1")
    app = _app(tmp_path)
    line = "x" * 1023 + "\n"
    app.state.studio.jobs.store.insert(_job(tmp_path, "big", run, log=line * 1024))  # 1 MiB
    tail = JobEventTail(app.state.studio.jobs.store, "big")

    first = tail.poll()
    assert 0 < sum(item["event"] == "log_line" for item in first) <= 256
    assert not tail.done  # the rest arrives over later polls
    while not tail.done:
        tail.poll()


def test_launch_output_must_stay_inside_the_output_root(tmp_path):
    (tmp_path / "scenarios" / "world" / "conf").mkdir(parents=True)
    client = studio_client(_app(tmp_path, tmp_path / "outputs"))

    outside = client.post("/api/launch", json={"scenario": "world", "output_dir": str(tmp_path)})
    assert outside.status_code == 422
    assert "inside the Studio output root" in outside.json()["detail"]
    escape = client.post(
        "/api/launch", json={"scenario": "world", "overrides": ["output_dir=../x"]}
    )
    assert escape.status_code == 422


def test_dot_names_address_no_scenario_or_study(tmp_path):
    client = studio_client(_app(tmp_path))

    assert client.get("/scenarios/new", params={"name": "."}).status_code == 422
    saved = client.post("/api/scenarios", json={"name": ".", "files": {"sim.yaml": "{}\n"}})
    assert saved.status_code == 422
    assert not (tmp_path / "scenarios" / "conf").exists()
    assert client.get("/studies/new", params={"name": ".hidden"}).status_code == 422


def test_one_unreadable_study_does_not_take_the_list_down(tmp_path):
    studies = tmp_path / "experiments" / "studies"
    (studies / "broken").mkdir(parents=True)
    (studies / "broken" / "study.yaml").write_text("study: [unclosed\n")
    client = studio_client(_app(tmp_path))

    page = client.get("/studies")
    assert page.status_code == 200
    assert "Unreadable study.yaml" in page.text
    [item] = client.get("/api/studies").json()["items"]
    assert item["id"] == "broken" and item["error"]


def test_study_launch_rejects_a_non_integer_concurrency(tmp_path):
    studies = tmp_path / "experiments" / "studies" / "s1"
    studies.mkdir(parents=True)
    (studies / "study.yaml").write_text("schema_version: 1\nstudy: {name: s1}\n")
    client = studio_client(_app(tmp_path))

    response = client.post("/api/studies/s1/launch", json={"max_concurrent": "abc"})
    assert response.status_code == 422


def test_only_manifest_backed_directories_are_runs(tmp_path):
    run = _run(tmp_path, "demo/run-1")
    (run / "social_gm").mkdir()

    assert find_run(tmp_path, "demo/run-1").id == "demo/run-1"
    for not_a_run in ("demo/run-1/social_gm", "demo", ""):
        with pytest.raises(KeyError):
            find_run(tmp_path, not_a_run)


def test_connected_repositories_never_shadow_installed_packages(tmp_path):
    workspace = tmp_path / "main"
    (workspace / "scenarios").mkdir(parents=True)
    project = tmp_path / "project"
    (project / "scenarios").mkdir(parents=True)
    catalog = WorkspaceCatalog(workspace, workspace / ".silisocs")
    before = list(sys.path)

    source = catalog.add(project)
    try:
        assert sys.path[: len(before)] == before  # appended, not prepended
        assert str(project) in sys.path
    finally:
        catalog.remove(source.id)
    assert str(project) not in sys.path


def test_preflight_refuses_a_backend_beside_backends() -> None:
    from silisocs.studio.preflight import preflight_payload

    env = {"gm": {"backend": {"type": "twitter_like"}, "backends": {"dm": {"type": "messaging"}}}}
    report = preflight_payload({"env.yaml": yaml.safe_dump(env)})
    assert not report["ok"]
    assert any(
        item["path"] == "env.gm.backend" and "either backend or backends" in item["message"]
        for item in report["findings"]
    )
    env["gm"]["backend"] = None
    assert not any(
        "either backend or backends" in item["message"]
        for item in preflight_payload({"env.yaml": yaml.safe_dump(env)})["findings"]
    )
