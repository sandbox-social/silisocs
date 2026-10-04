"""The run lifecycle: outcome recording, teardown, and fresh-vs-resume output dirs.

Real scripted runs (no API key) through the programmatic API, asserting on the
artifacts a run leaves behind and on the process state it hands back.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import signal
import sys
from pathlib import Path

import pytest
from omegaconf import OmegaConf

from silisocs import compose_config, load_run, run_simulation
from silisocs.evaluations.vocabulary import RunStatus
from silisocs.runtime.execution import process, session
from silisocs.runtime.execution.run_record import RunRecord
from silisocs.runtime.telemetry import SimMetricsCollector
from silisocs.simulation_engines.base_engines import RuntimeEngine

_BASE = ["num_agents=2", "sim.llm.provider=scripted", "sim.max_concurrent_actions=2"]


def _run(output_dir: Path, *overrides: str) -> Path:
    return run_simulation(compose_config(overrides=[*_BASE, *overrides]), output_dir=output_dir)


def _manifest(run_dir: Path) -> dict:
    return json.loads((run_dir / "run_manifest.json").read_text(encoding="utf-8"))


def test_run_restores_cwd_and_stdout_and_resolves_relative_output_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    stdout = sys.stdout

    run_dir = _run(Path("relative_run"), "num_steps=1")

    assert run_dir == (tmp_path / "relative_run").resolve()
    assert Path.cwd() == tmp_path
    assert sys.stdout is stdout


@pytest.mark.parametrize(
    ("interrupt", "status"),
    [
        (lambda: (_ for _ in ()).throw(KeyboardInterrupt()), "interrupted"),
        (lambda: os.kill(os.getpid(), signal.SIGTERM), "interrupted"),
        (lambda: (_ for _ in ()).throw(RuntimeError("boom")), "failed"),
    ],
    ids=["ctrl-c", "sigterm", "error"],
)
def test_a_run_that_does_not_finish_records_how_it_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt, status: str
) -> None:
    def _interrupted_loop(self, **_kwargs) -> None:
        interrupt()

    monkeypatch.setattr(RuntimeEngine, "run_loop", _interrupted_loop)

    with pytest.raises((KeyboardInterrupt, RuntimeError)):
        _run(tmp_path / "run", "num_steps=1")

    manifest = _manifest(tmp_path / "run")
    assert manifest["status"] == status
    events = (tmp_path / "run" / "run_events.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(events[-1])["status"] == status


def test_fresh_start_refuses_an_output_dir_that_holds_a_run(tmp_path: Path) -> None:
    run_dir = _run(tmp_path / "run", "num_steps=1")
    before = (run_dir / "run_manifest.json").read_bytes()

    with pytest.raises(session.ConfigValidationError, match="already holds a run"):
        _run(tmp_path / "run", "num_steps=1")

    assert (run_dir / "run_manifest.json").read_bytes() == before


def test_auto_resume_continues_without_duplicating_events(tmp_path: Path) -> None:
    run_dir = _run(tmp_path / "run", "num_steps=1", "sim.checkpoint.every_n_steps=1")

    _run(tmp_path / "run", "num_steps=2", "sim.checkpoint.every_n_steps=1")

    assert load_run(run_dir).status == "success"
    rows = [
        json.loads(line)
        for line in (run_dir / "action_events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    labels = collections.Counter((row["episode"], row["label"]) for row in rows)
    # The snapshot-restored GM is not re-initialized: one set of init rows, and
    # each episode's posts exactly once.
    assert labels[(0, "initialize")] == 1
    assert labels[(0, "init_create_user")] == 2
    assert labels[(0, "post")] == labels[(1, "post")] == 2


def test_resume_continues_the_earlier_segments_telemetry(tmp_path: Path) -> None:
    run_dir = _run(tmp_path / "run", "num_steps=1", "sim.checkpoint.every_n_steps=1")
    metrics_path = run_dir / "sim_metrics.json"
    first = json.loads(metrics_path.read_text(encoding="utf-8"))
    first["counters"]["agent_turn_failures"] = 3  # a degraded first segment
    metrics_path.write_text(json.dumps(first), encoding="utf-8")

    _run(tmp_path / "run", "num_steps=2", "sim.checkpoint.every_n_steps=1")

    resumed = json.loads(metrics_path.read_text(encoding="utf-8"))
    assert resumed["counters"]["agent_turn_failures"] >= 3
    assert [row["episode"] for row in resumed["episode_metrics"]] == [0, 1]
    assert resumed["meta"]["llm_usage_previous_segments"]


def test_in_place_rewind_discards_the_abandoned_timeline(tmp_path: Path) -> None:
    run_dir = _run(tmp_path / "run", "num_steps=3", "sim.checkpoint.every_n_steps=1")

    _run(
        tmp_path / "run",
        "num_steps=2",
        "sim.checkpoint.every_n_steps=1",
        f"sim.checkpoint.source_run={run_dir}",
        "sim.checkpoint.source_step=1",
    )

    checkpoints = sorted(path.name for path in (run_dir / "checkpoints").iterdir())
    assert checkpoints == ["step_1_checkpoint.json", "step_2_checkpoint.json"]
    rows = (run_dir / "action_events.jsonl").read_text(encoding="utf-8").splitlines()
    assert {json.loads(row)["episode"] for row in rows} == {0, 1}


def test_a_run_that_failed_before_writing_data_can_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _broken_build(_cfg) -> None:
        raise RuntimeError("boom")

    with monkeypatch.context() as patch:
        patch.setattr(session, "build_game_masters", _broken_build)
        with pytest.raises(RuntimeError, match="boom"):
            _run(tmp_path / "run", "num_steps=1")
    assert _manifest(tmp_path / "run")["status"] == "failed"

    assert load_run(_run(tmp_path / "run", "num_steps=1")).status == "success"


def test_relative_source_run_resolves_against_the_callers_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _run(Path("parent"), "num_steps=2", "sim.checkpoint.every_n_steps=1")

    child = _run(
        Path("child"),
        "num_steps=2",
        "sim.checkpoint.source_run=parent",
        "sim.checkpoint.source_step=1",
    )

    assert load_run(child).status == "success"


def test_sigterm_handler_installed_from_c_is_restored_as_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(signal, "getsignal", lambda _signum: None)  # as for a C handler
    try:
        with process.restored_process_state():
            pass  # restoring must not call signal.signal(SIGTERM, None)
        assert signal.signal(signal.SIGTERM, original) == signal.SIG_DFL
    finally:
        signal.signal(signal.SIGTERM, original)


def test_auto_resume_refuses_a_changed_config(tmp_path: Path) -> None:
    _run(tmp_path / "run", "num_steps=1", "sim.checkpoint.every_n_steps=1")

    with pytest.raises(session.ConfigValidationError, match=r"config changed .*seed"):
        _run(tmp_path / "run", "num_steps=2", "seed=99", "sim.checkpoint.every_n_steps=1")


def test_checkpoints_and_effective_config_carry_no_credentials(tmp_path: Path) -> None:
    run_dir = _run(
        tmp_path / "run",
        "num_steps=1",
        "sim.checkpoint.every_n_steps=1",
        "++agents.persona_pipeline.defaults.params.model={name: m, api_key: sk-live-secret}",
    )

    for path in [run_dir / "effective_config.yaml", *(run_dir / "checkpoints").iterdir()]:
        assert "sk-live-secret" not in path.read_text(encoding="utf-8"), path


# ----------------------------------------------------- RunRecord.recording()


def _record(tmp_path: Path, metrics: SimMetricsCollector | None = None) -> RunRecord:
    return RunRecord(
        cfg=OmegaConf.create({"num_steps": 1}),
        output_dir=str(tmp_path),
        metrics=metrics or SimMetricsCollector(),
        logger=logging.getLogger("test.run_record"),
    )


def test_recording_records_success_or_stopped_by_the_stopped_flag(tmp_path: Path) -> None:
    success, stopped = tmp_path / "success", tmp_path / "stopped"
    success.mkdir()
    stopped.mkdir()

    with _record(success).recording():
        pass
    assert _manifest(success)["status"] == RunStatus.SUCCESS == "success"

    record = _record(stopped)
    with record.recording():
        record.stopped = True  # interactive control ended the loop early
    assert _manifest(stopped)["status"] == RunStatus.STOPPED == "stopped"


def test_manifest_is_written_before_sim_metrics(tmp_path: Path) -> None:
    """Whatever fails after it, the run never stays recorded as ``running``."""

    class _BrokenMetrics(SimMetricsCollector):
        def write_json(self, output_dir: str, filename: str = "sim_metrics.json") -> None:
            raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"), _record(tmp_path, _BrokenMetrics()).recording():
        pass

    assert _manifest(tmp_path)["status"] == "success"
    assert not (tmp_path / "sim_metrics.json").exists()
