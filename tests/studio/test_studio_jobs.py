"""Control-plane lifecycle tests without FastAPI or simulation dependencies."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import psutil

from silisocs.studio.jobs import TERMINAL_STATUSES, Job, JobEventTail, JobManager, JobStore
from silisocs.studio.jobs.tail import _checkpoint_finished_step

TIMEOUT = 20.0  # generous: a loaded CI box spawns Python slowly


def _until(predicate, timeout: float = TIMEOUT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := predicate():
            return value
        time.sleep(0.02)
    raise AssertionError("condition never became true")


def _wait(manager: JobManager, job_id: str) -> Job:
    return _until(lambda: (job := manager.store.get(job_id)).status in TERMINAL_STATUSES and job)


def _drain(tail: JobEventTail) -> list[dict]:
    """Poll a tail until its job is done, as the SSE route does (minus the sleeps)."""
    events: list[dict] = []

    def _poll() -> bool:
        events.extend(tail.poll())
        return tail.done

    _until(_poll)
    return events


def _of(events, kind, key="step"):
    return [item["data"][key] for item in events if item["event"] == kind]


def _inherited(state: Path, job_id: str, *, pid: int, started_at: float, **fields) -> None:
    JobStore(state / "studio.db").insert(
        Job(
            id=job_id,
            kind=fields.pop("kind", "run"),
            status="running",
            pid=pid,
            created_at=started_at,
            started_at=started_at,
            ended_at=None,
            exit_code=None,
            scenario="demo",
            config_snapshot_path=None,
            output_dir=fields.pop("output_dir", None),
            log_path=str(state / f"{job_id}.log"),
            parent_study=None,
            port=None,
            command_json=json.dumps({"argv": [], "cwd": str(state), "env": {}}),
        )
    )


def test_job_manager_runs_captures_and_persists(tmp_path):
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    job = manager.submit(
        kind="run",
        command=[sys.executable, "-c", "print('hello control plane')"],
        cwd=tmp_path,
        scenario="demo",
        snapshot={"scenario": "demo"},
    )

    finished = _wait(manager, job.id)
    assert finished.status == "finished"
    assert finished.exit_code == 0
    assert "hello control plane" in Path(finished.log_path).read_text(encoding="utf-8")
    assert manager.store.get(job.id).to_dict()["command"]["argv"][0] == sys.executable


def test_job_manager_can_kill_running_process(tmp_path):
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    job = manager.submit(
        kind="run",
        command=[sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=tmp_path,
    )
    running = _until(lambda: (j := manager.store.get(job.id)).pid and j)
    stopped = manager.stop(job.id, grace_seconds=0.2)
    assert stopped.status == "killed"
    _until(
        lambda: (
            not psutil.pid_exists(running.pid) or psutil.Process(running.pid).status() == "zombie"
        )
    )
    assert _wait(manager, job.id).status == "killed"  # the monitor keeps the deliberate stop


def test_a_job_stopped_while_queued_never_starts(tmp_path):
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    manager.close()  # no queue worker: the job stays queued until we start it by hand
    job = manager.submit(kind="run", command=[sys.executable, "-c", "pass"], cwd=tmp_path)

    assert manager.stop(job.id).status == "killed"
    assert manager._start(manager.store.get(job.id)) is False  # the claim fails
    assert manager.store.get(job.id).status == "killed"
    assert manager.store.get(job.id).pid is None


def test_a_job_that_cannot_start_fails_without_stopping_the_queue(tmp_path):
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    broken = manager.submit(kind="run", command=["/nonexistent/binary"], cwd=tmp_path)
    assert _wait(manager, broken.id).status == "failed"
    assert _wait(manager, broken.id).exit_code == 127

    healthy = manager.submit(kind="run", command=[sys.executable, "-c", "pass"], cwd=tmp_path)
    assert _wait(manager, healthy.id).status == "finished"
    assert manager._worker.is_alive()


def _interactive(manager, tmp_path, name, *, start_paused):
    run = tmp_path / "outputs" / name
    return manager.submit(
        kind="run",
        command=[
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            f"sim.engine.control.start_paused={'true' if start_paused else 'false'}",
        ],
        cwd=tmp_path,
        output_dir=run,
        control_path=run / "run.control",
    )


def test_a_paused_interactive_run_releases_its_slot(tmp_path):
    """A paused parent must not starve the (start-paused) branches queued behind it."""
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    held = _interactive(manager, tmp_path, "parent", start_paused=True)
    _until(lambda: manager.store.get(held.id).pid)
    child = manager.submit(kind="run", command=[sys.executable, "-c", "pass"], cwd=tmp_path)
    assert _wait(manager, child.id).status == "finished"
    manager.stop(held.id, grace_seconds=0.2)


def test_a_playing_interactive_run_takes_its_slot(tmp_path):
    """Unpaused interactive runs (e.g. 32 branches) must not bypass the limit."""
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    manager.close()
    first = _interactive(manager, tmp_path, "a", start_paused=False)
    second = _interactive(manager, tmp_path, "b", start_paused=False)

    manager._start_ready_jobs()
    assert manager.store.get(first.id).status == "running"
    assert manager.store.get(second.id).status == "queued"

    # Paused at its boundary (target reached by its per-step checkpoint): slot freed.
    (tmp_path / "outputs" / "a" / "checkpoints").mkdir(parents=True)
    (tmp_path / "outputs" / "a" / "run.control").write_text(json.dumps({"target": 1}))
    (tmp_path / "outputs" / "a" / "checkpoints" / "step_1_checkpoint.json").write_text("{}")
    manager._start_ready_jobs()
    assert manager.store.get(second.id).status == "running"
    manager.stop(first.id, grace_seconds=0.2)
    manager.stop(second.id, grace_seconds=0.2)


def test_one_studio_per_state_directory(tmp_path):
    first = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    try:
        JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    except RuntimeError as exc:
        assert "--state-dir" in str(exc)
    else:
        raise AssertionError("a second Studio shared the state directory")
    first.close()
    JobManager(tmp_path / "state", output_root=tmp_path / "outputs").close()


def test_children_never_inherit_the_studio_token(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_AUTH_TOKEN", "secret")
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    script = "import os; print('token:', os.environ.get('STUDIO_AUTH_TOKEN'))"
    job = manager.submit(kind="run", command=[sys.executable, "-c", script], cwd=tmp_path)

    assert "token: None" in Path(_wait(manager, job.id).log_path).read_text()


def test_credentials_are_masked_in_the_api_and_the_snapshot(tmp_path):
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    manager.close()
    job = manager.submit(
        kind="run",
        command=["true", "sim.llm.api_key=sk-live-123"],
        cwd=tmp_path,
        snapshot={"overrides": ["sim.llm.api_key=sk-live-123"]},
    )

    assert "sk-live-123" not in json.dumps(job.to_dict())
    assert "sk-live-123" not in Path(str(job.config_snapshot_path)).read_text()
    assert "sk-live-123" in job.command["argv"][1]  # the process still receives it


def test_a_study_job_takes_one_slot_per_concurrent_replicate(tmp_path):
    manager = JobManager(
        tmp_path / "state", output_root=tmp_path / "outputs", max_concurrent_runs=2
    )
    manager.close()
    study = manager.submit(
        kind="study_run",
        command=[sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=tmp_path,
        slots=2,
    )
    run = manager.submit(kind="run", command=[sys.executable, "-c", "pass"], cwd=tmp_path)

    manager._start_ready_jobs()
    assert manager.store.get(study.id).status == "running"
    assert manager.store.get(run.id).status == "queued"  # both slots are the study's
    manager.stop(study.id, grace_seconds=0.2)
    manager.stop(run.id)


def test_restart_reconciliation_heals_completed_orphan(tmp_path):
    state = tmp_path / "state"
    run = tmp_path / "outputs" / "run"
    run.mkdir(parents=True)
    (run / "RUN_COMPLETE.json").write_text("{}\n", encoding="utf-8")
    _inherited(state, "inherited", pid=999_999_999, started_at=time.time(), output_dir=str(run))

    manager = JobManager(state, output_root=tmp_path / "outputs")
    healed = manager.store.get("inherited")
    assert healed.status == "finished"
    assert healed.exit_code == 0


def test_restart_reconciliation_accepts_success_manifest(tmp_path):
    state = tmp_path / "state"
    run = tmp_path / "outputs" / "run"
    run.mkdir(parents=True)
    (run / "run_manifest.json").write_text(json.dumps({"status": "success"}), encoding="utf-8")
    _inherited(
        state, "manifest-complete", pid=999_999_999, started_at=time.time(), output_dir=str(run)
    )

    manager = JobManager(state, output_root=tmp_path / "outputs")

    assert manager.store.get("manifest-complete").status == "finished"


def test_restart_reconciliation_marks_dead_run_manifest_failed(tmp_path):
    """A dead PID with a still-running manifest must not list as running forever."""
    state = tmp_path / "state"
    run = tmp_path / "outputs" / "run"
    run.mkdir(parents=True)
    (run / "run_manifest.json").write_text(
        json.dumps({"status": "running", "scenario": "demo"}), encoding="utf-8"
    )
    _inherited(state, "dead-run", pid=999_999_999, started_at=time.time(), output_dir=str(run))

    manager = JobManager(state, output_root=tmp_path / "outputs")

    assert manager.store.get("dead-run").status == "orphaned"
    manifest = json.loads((run / "run_manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "failed"
    assert "disappeared" in manifest["error"]
    assert manifest["scenario"] == "demo"


def test_a_reused_pid_is_not_mistaken_for_the_inherited_job(tmp_path):
    """After a reboot a stale row's PID can belong to someone else: never adopt or kill it."""
    state = tmp_path / "state"
    # This very test process is alive, but it did not start at the recorded time.
    _inherited(state, "stale", pid=os.getpid(), started_at=time.time() - 3600)

    manager = JobManager(state, output_root=tmp_path / "outputs")

    assert manager.store.get("stale").status == "orphaned"
    assert manager.stop("stale").status == "orphaned"  # and nothing was signalled


def test_control_writes_interactive_control_file(tmp_path):
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    control_path = tmp_path / "outputs" / "run" / "run.control"
    job = manager.submit(
        kind="run",
        command=[sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=tmp_path,
        output_dir=tmp_path / "outputs" / "run",
        control_path=control_path,
    )
    assert manager.store.get(job.id).to_dict()["interactive"] is True
    # A stop sent while still queued cancels the run instead of writing the file.
    _until(lambda: manager.store.get(job.id).status == "running")

    manager.control(job.id, {"target": 2})
    assert json.loads(control_path.read_text(encoding="utf-8")) == {"target": 2}
    manager.control(job.id, {"stopped": True})
    assert json.loads(control_path.read_text(encoding="utf-8")) == {"stopped": True}
    assert not list(control_path.parent.glob(f".{control_path.name}.*.tmp"))
    manager.stop(job.id, grace_seconds=0.2)


def test_ending_a_queued_interactive_run_stops_it(tmp_path):
    """The runner discards a stop file at startup, so a queued run is never started."""
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    manager.close()
    job = manager.submit(
        kind="run",
        command=[sys.executable, "-c", "pass"],
        cwd=tmp_path,
        control_path=tmp_path / "run.control",
    )
    assert manager.control(job.id, {"stopped": True}) == {"job": job.id, "stopped": True}
    assert manager.store.get(job.id).status == "killed"


def test_control_rejects_non_interactive_job(tmp_path):
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    job = manager.submit(kind="run", command=[sys.executable, "-c", "pass"], cwd=tmp_path)
    try:
        manager.control(job.id, {"target": 1})
    except ValueError as exc:
        assert "not interactive" in str(exc)
    else:
        raise AssertionError("control accepted a non-interactive job")


def test_closing_studio_stops_its_viewer_processes(tmp_path):
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    viewer = manager.submit(
        kind="viewer", command=[sys.executable, "-c", "import time; time.sleep(30)"], cwd=tmp_path
    )
    run = manager.submit(
        kind="run", command=[sys.executable, "-c", "import time; time.sleep(30)"], cwd=tmp_path
    )
    _until(lambda: manager.store.get(run.id).pid)

    manager.close()

    assert manager.store.get(viewer.id).status == "killed"
    assert manager.store.get(run.id).status == "running"  # detached runs keep going
    manager.stop(run.id, grace_seconds=0.2)


def test_terminal_event_stream_reports_growth_and_labelled_steps(tmp_path):
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    run = tmp_path / "outputs" / "run"
    run.mkdir(parents=True)
    (run / "run_manifest.json").write_text(json.dumps({"status": "running", "num_steps": 4}))
    (run / "action_events.jsonl").write_text(
        json.dumps({"episode": 2, "source_user": "A", "label": "move"}) + "\n",
        encoding="utf-8",
    )
    job = manager.submit(
        kind="run", command=[sys.executable, "-c", "pass"], cwd=tmp_path, output_dir=run
    )

    events = _drain(JobEventTail(manager.store, job.id))

    assert _of(events, "artifact_grown", "label") == ["1 action"]
    assert _of(events, "step_started") == [2]
    assert _of(events, "step_finished") == [2]
    # 0-based episode indices are worded 1-based, exactly as the ribbon renders them.
    assert _of(events, "step_started", "label") == ["Episode 3/4 running"]
    assert _of(events, "step_finished", "label") == ["Episode 3/4 complete"]


def test_checkpoint_completes_step_for_a_holding_interactive_run(tmp_path):
    """A saved step checkpoint emits step_finished without a next episode.

    An interactive run holding at the boundary never starts episode N+1, so the
    stream-derived boundary detection alone would report episode N as running
    forever; the per-step checkpoint is the completion signal.
    """
    run = tmp_path / "run"
    (run / "checkpoints").mkdir(parents=True)
    assert _checkpoint_finished_step(run) == -1
    (run / "checkpoints" / "step_1_checkpoint.json").write_text("{}", encoding="utf-8")
    assert _checkpoint_finished_step(run) == 0  # step_1 saved => episode 0 done
    (run / "checkpoints" / "step_3_checkpoint.json").write_text("{}", encoding="utf-8")
    assert _checkpoint_finished_step(run) == 2

    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    (run / "action_events.jsonl").write_text(
        json.dumps({"episode": 2, "source_user": "A", "label": "move"}) + "\n",
        encoding="utf-8",
    )
    job = manager.submit(
        kind="run", command=[sys.executable, "-c", "pass"], cwd=tmp_path, output_dir=run
    )

    assert 2 in _of(_drain(JobEventTail(manager.store, job.id)), "step_finished")


def test_event_stream_reads_only_appended_records(tmp_path):
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    run = tmp_path / "outputs" / "run"
    run.mkdir(parents=True)
    events_path = run / "action_events.jsonl"
    events_path.write_text(json.dumps({"episode": 0}) + "\n", encoding="utf-8")
    go = tmp_path / "go"
    job = manager.submit(
        kind="run",
        command=[
            sys.executable,
            "-c",
            (
                "import json,os,time\n"
                f"while not os.path.exists({str(go)!r}): time.sleep(.02)\n"
                f"open({str(events_path)!r},'a').write(json.dumps({{'episode':1}})+'\\n')"
            ),
        ],
        cwd=tmp_path,
        output_dir=run,
    )
    tail = JobEventTail(manager.store, job.id)
    events = tail.poll()  # the pre-existing row, before the process appends
    go.write_text("")
    events += _drain(tail)

    assert _of(events, "artifact_grown", "new_count") == [1, 2]
    assert _of(events, "step_started") == [0, 1]
    assert _of(events, "step_finished") == [0, 1]


def test_log_lines_resume_from_the_rendered_offset(tmp_path):
    """A page renders the log's tail, then streams from its size: no line twice."""
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    job = manager.submit(
        kind="run",
        command=[sys.executable, "-c", "print('first'); print('second')"],
        cwd=tmp_path,
    )
    _wait(manager, job.id)
    offset = len("first\n")

    lines = _of(_drain(JobEventTail(manager.store, job.id, log_offset=offset)), "log_line", "line")

    assert lines == ["second"]


def test_study_stream_counts_every_replicate_below_the_study_root(tmp_path):
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    study = tmp_path / "studies" / "demo"
    for replicate in ("runs/a/seed_1", "runs/b/seed_1"):
        run = study / replicate
        run.mkdir(parents=True)
        (run / "run_manifest.json").write_text(json.dumps({"status": "running"}))
        (run / "action_events.jsonl").write_text(json.dumps({"episode": 0}) + "\n")
    job = manager.submit(
        kind="study_run", command=[sys.executable, "-c", "pass"], cwd=tmp_path, output_dir=study
    )

    events = _drain(JobEventTail(manager.store, job.id))

    assert _of(events, "artifact_grown", "new_count") == [2]
    assert _of(events, "artifact_grown", "sources") == [{"runs/a/seed_1": 1, "runs/b/seed_1": 1}]


def test_event_stream_prefers_the_runner_feed_over_inference(tmp_path):
    """With run_events.jsonl present, step boundaries come from the runner's
    own feed — action-row episodes and checkpoint filenames are ignored.
    """
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    run = tmp_path / "outputs" / "run"
    run.mkdir(parents=True)
    feed = [
        {"v": 1, "ts": 1.0, "kind": "status", "status": "running"},
        {"v": 1, "ts": 2.0, "kind": "step_started", "step": 0},
        {"v": 1, "ts": 3.0, "kind": "step_finished", "step": 0},
        {"v": 1, "ts": 4.0, "kind": "step_started", "step": 1},
        {"v": 1, "ts": 5.0, "kind": "step_finished", "step": 1},
    ]
    (run / "run_events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in feed), encoding="utf-8"
    )
    # Inference bait: an action row claiming episode 5 and a checkpoint that
    # would legacy-infer "episode 8 complete". Neither may win.
    (run / "action_events.jsonl").write_text(json.dumps({"episode": 5}) + "\n", encoding="utf-8")
    (run / "checkpoints").mkdir()
    (run / "checkpoints" / "step_9_checkpoint.json").write_text("{}", encoding="utf-8")

    job = manager.submit(
        kind="run", command=[sys.executable, "-c", "pass"], cwd=tmp_path, output_dir=run
    )
    events = _drain(JobEventTail(manager.store, job.id))

    assert _of(events, "step_started") == [0, 1]
    assert _of(events, "step_finished") == [0, 1]


def test_status_only_runner_feed_keeps_legacy_step_inference(tmp_path):
    """A custom LoopStrategy emits no step rows — the session's status rows
    alone must NOT disable the action-row/checkpoint inference.
    """
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    run = tmp_path / "outputs" / "run"
    run.mkdir(parents=True)
    (run / "run_events.jsonl").write_text(
        json.dumps({"v": 1, "ts": 1.0, "kind": "status", "status": "running"}) + "\n",
        encoding="utf-8",
    )
    (run / "action_events.jsonl").write_text(json.dumps({"episode": 0}) + "\n", encoding="utf-8")

    job = manager.submit(
        kind="run", command=[sys.executable, "-c", "pass"], cwd=tmp_path, output_dir=run
    )
    events = _drain(JobEventTail(manager.store, job.id))

    assert _of(events, "step_started") == [0]


def test_for_output_finds_only_the_run_job_that_wrote_a_directory(tmp_path):
    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    manager.close()
    run = tmp_path / "outputs" / "run"
    viewer = manager.submit(kind="viewer_x", command=["true"], cwd=tmp_path, output_dir=run)
    job = manager.submit(kind="run", command=["true"], cwd=tmp_path, output_dir=run / ".")

    found_run = manager.store.for_output(run)
    found_viewer = manager.store.for_output(run, kind="viewer_x")
    assert found_run is not None
    assert found_run.id == job.id
    assert found_viewer is not None
    assert found_viewer.id == viewer.id
    assert manager.store.for_output(tmp_path / "elsewhere") is None
