"""The run lifecycle: outcome recording, teardown, and fresh-vs-resume output dirs.

Real scripted runs (no API key) through the programmatic API, asserting on the
artifacts a run leaves behind and on the process state it hands back.
"""

from __future__ import annotations

import collections
import json
import os
import signal
import sys
from pathlib import Path

import pytest

from silisocs import compose_config, load_run, run_simulation
from silisocs.runtime.execution import session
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
