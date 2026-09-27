"""Studio and study tooling call the runtime's primitives (wave 4, round 2C)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from silisocs.evaluations.vocabulary import RunStatus
from silisocs.runtime.execution.branching import BranchPlan
from silisocs.runtime.execution.manifest import (
    MANIFEST_FILENAME,
    build_run_manifest,
    mark_run_failed,
)
from silisocs.runtime.language_models.catalog import provider_api_key_env
from silisocs.runtime.language_models.registry import _PROVIDERS, register_llm_provider

# --- manifest -------------------------------------------------------------------


def test_manifest_indexes_the_declared_layout(tmp_path: Path) -> None:
    (tmp_path / "effective_config.yaml").write_text("seed: 1\n", encoding="utf-8")
    (tmp_path / "checkpoints").mkdir()
    gm = tmp_path / "gm_a"
    gm.mkdir()
    (gm / "action_events.jsonl").write_text("", encoding="utf-8")

    artifacts = build_run_manifest(output_dir=tmp_path, status=RunStatus.SUCCESS)["artifacts"]
    assert artifacts["effective_config"] == "effective_config.yaml"
    assert artifacts["checkpoints"] == "checkpoints"
    assert artifacts["sim_metrics"] is None
    assert artifacts["action_events"] == ["gm_a/action_events.jsonl"]
    assert artifacts["harness_events"] == []


def test_manifest_rejects_an_unknown_status(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="done"):
        build_run_manifest(output_dir=tmp_path, status="done")


def test_mark_run_failed_only_rewrites_a_running_manifest(tmp_path: Path) -> None:
    assert mark_run_failed(tmp_path, "gone") is False  # no manifest
    path = tmp_path / MANIFEST_FILENAME
    path.write_text(json.dumps({"status": "running", "scenario": "s"}), encoding="utf-8")

    assert mark_run_failed(tmp_path, "process died") is True
    manifest = json.loads(path.read_text(encoding="utf-8"))
    assert manifest == {"status": "failed", "scenario": "s", "error": "process died"}
    assert mark_run_failed(tmp_path, "again") is False  # already terminal


# --- branch launch overrides ------------------------------------------------------


def _plan(**fields: Any) -> BranchPlan:
    base: dict[str, Any] = {
        "source_run": Path("/runs/parent"),
        "checkpoint_path": Path("/runs/parent/checkpoints/step_2_checkpoint.json"),
        "checkpoint_step": 2,
        "mode": "exact",
        "continuation_seed": None,
        "overrides": ("world.x=1",),
    }
    return BranchPlan(**{**base, **fields})


def test_branch_launch_overrides_render_every_launcher_key() -> None:
    overrides = _plan().launch_overrides(
        output_dir="/out/b", branch_id="b-1", group_id="g", parent_run_id="demo/run"
    )
    assert overrides == [
        '++output_dir="/out/b"',
        'hydra.run.dir="/out/b"',
        'sim.checkpoint.source_run="/runs/parent"',
        "sim.checkpoint.source_step=2",
        "sim.checkpoint.auto_resume=false",
        'sim.checkpoint.branch.id="b-1"',
        'sim.checkpoint.branch.group_id="g"',
        'sim.checkpoint.branch.parent_run_id="demo/run"',
        "sim.checkpoint.branch.checkpoint_step=2",
        'sim.checkpoint.branch.mode="exact"',
        "sim.checkpoint.branch.continuation_seed=null",
        'sim.checkpoint.branch.override_keys=["world.x"]',
    ]
    assert "seed" not in _plan().replaced_keys  # an exact continuation keeps the parent's


def test_a_resampled_branch_replaces_the_seed() -> None:
    plan = _plan(mode="resample", continuation_seed=7)
    overrides = plan.launch_overrides(
        output_dir="/o", branch_id="b", group_id="g", parent_run_id="p"
    )
    assert overrides[-1] == "seed=7"
    assert "sim.checkpoint.branch.continuation_seed=7" in overrides
    assert {"seed", "world.x"} <= plan.replaced_keys


# --- provider key env ----------------------------------------------------------------


def test_provider_api_key_env_answers_from_the_provider_registry() -> None:
    assert provider_api_key_env("openai") == "OPENAI_API_KEY"
    assert provider_api_key_env("Anthropic") == "ANTHROPIC_API_KEY"
    assert provider_api_key_env("ollama") is None
    assert provider_api_key_env("scripted") is None

    @register_llm_provider("round2c_keyed")
    class Keyed:
        api_key_env = "ROUND2C_KEY"

    try:
        assert provider_api_key_env("round2c_keyed") == "ROUND2C_KEY"
    finally:
        _PROVIDERS.pop("round2c_keyed", None)


# --- held run event ------------------------------------------------------------------


def test_a_run_is_held_exactly_while_its_newest_run_event_says_so(tmp_path: Path) -> None:
    from silisocs.studio.jobs.manager import JobManager, _held

    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    manager.close()
    run = tmp_path / "outputs" / "a"
    run.mkdir(parents=True)
    job = manager.submit(
        kind="run",
        command=[sys.executable, "-c", "pass"],
        cwd=tmp_path,
        output_dir=run,
        control_path=run / "run.control",
    )
    events = run / "run_events.jsonl"

    def emit(kind: str, **fields: Any) -> None:
        with events.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"v": 1, "kind": kind, **fields}) + "\n")

    emit("status", status="running")
    assert not _held(job)
    emit("held", step=0)
    assert _held(job)
    emit("step_started", step=0)
    assert not _held(job)


def test_a_resumed_run_ignores_the_previous_attempts_held_row(tmp_path: Path) -> None:
    """A resume appends to the same feed: a ``held`` row older than the job is stale."""
    import dataclasses
    import time

    from silisocs.studio.jobs.manager import JobManager, _held

    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    manager.close()
    run = tmp_path / "outputs" / "b"
    run.mkdir(parents=True)
    job = manager.submit(
        kind="run",
        command=[sys.executable, "-c", "pass"],
        cwd=tmp_path,
        output_dir=run,
        control_path=run / "run.control",
    )
    now = time.time()
    events = run / "run_events.jsonl"
    events.write_text(json.dumps({"v": 1, "ts": now - 600, "kind": "held"}) + "\n")
    resumed = dataclasses.replace(job, started_at=now)
    # No control file and not start-paused: the stale row must not read as paused.
    assert not _held(resumed)
    with events.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"v": 1, "ts": now + 1, "kind": "held"}) + "\n")
    assert _held(resumed)


def test_studio_control_writes_through_the_runtime_writer(tmp_path: Path) -> None:
    from silisocs.studio.jobs.manager import JobManager

    manager = JobManager(tmp_path / "state", output_root=tmp_path / "outputs")
    manager.close()
    run = tmp_path / "outputs" / "a"
    job = manager.submit(
        kind="run",
        command=[sys.executable, "-c", "pass"],
        cwd=tmp_path,
        output_dir=run,
        control_path=run / "run.control",
    )
    assert manager.control(job.id, {"target": 3}) == {"job": job.id, "target": 3}
    assert json.loads((run / "run.control").read_text(encoding="utf-8")) == {"target": 3}
    with pytest.raises(ValueError, match="integer"):
        manager.control(job.id, {"target": "soon"})


# --- plugins -------------------------------------------------------------------------


def test_studio_pages_load_through_the_shared_entry_point_policy(monkeypatch) -> None:
    from silisocs.studio import plugins as studio_plugins

    seen: list[str] = []

    def fake_load(group: str, on_load: Any = None) -> list[str]:
        seen.append(group)
        on_load(studio_plugins.StudioPage("p", "Page", "/p", router=None))
        return ["p"]

    monkeypatch.setattr(studio_plugins, "load_entry_points", fake_load)
    [page] = studio_plugins.load_studio_pages()
    assert seen == ["silisocs.studio_pages"]
    assert page.label == "Page"


def test_study_planning_loads_installed_plugins_first(monkeypatch, tmp_path: Path) -> None:
    from silisocs.studies import cli

    calls: list[object] = []
    monkeypatch.setattr(cli, "load_plugins", calls.append)
    monkeypatch.setattr(cli, "resolve_study_definition_path", lambda path: path)
    monkeypatch.setattr(cli, "load_yaml", lambda path: {})
    monkeypatch.setattr(cli, "expand_runs", lambda *args: ([], [], {}))
    monkeypatch.setattr(cli, "filter_run_specs", lambda specs, **filters: specs)

    class _Args:
        study = str(tmp_path)
        repo_root = str(tmp_path)

    cli._load_study(_Args())  # type: ignore[arg-type]
    assert calls == [None]
