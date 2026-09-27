"""Regression tests for study-runner lifecycle: stopping, timeouts, overrides, records.

SIGTERM stops a study's runs, one TERM->grace->KILL stop path, override prefixes
survive merging, run directories anchor at the repo root, and the record log
tolerates a torn line, drops runs no longer planned, and refuses a lockless disk.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
import yaml

from silisocs.studies import study_artifacts
from silisocs.studies.execute import _run_subprocess
from silisocs.studies.plan import _merge_overrides, expand_runs, planned_run_dir
from silisocs.studies.study_artifacts import load_lock_records, study_artifacts_lock
from silisocs.studies.study_types import StudyConfigError


def _wait_for(path: Path) -> str:
    for _ in range(100):
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.1)
    raise AssertionError(f"{path} never written")


def _dead(pid: int) -> bool:
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    return False


@pytest.mark.subprocess
def test_sigterm_to_the_study_stops_its_runs(tmp_path: Path) -> None:
    """Studio stops a study with killpg(SIGTERM); runs lead their own sessions."""
    pidfile = tmp_path / "grandchild.pid"
    script = tmp_path / "study.py"
    script.write_text(
        textwrap.dedent(
            f"""
            from pathlib import Path
            from silisocs.studies.execute import execute_pending_runs
            from silisocs.studies.study_types import RunSpec

            root = Path({str(tmp_path)!r})
            spec = RunSpec(
                run_id="r", study_name="s", study_id="s", hypothesis_id="h",
                condition_id="c", sub_experiment="c", scenario="d", seed=1,
                run_name="r", execution_mode="run", overrides={{}}, config_path=None,
                runner_module="m", re_evaluate=False,
                command_override=("bash", "-c", "sleep 60 & echo $! > {pidfile}; wait"),
            )
            execute_pending_runs([spec], [], root, root / "gen", None, 1, {{}}, root / "gen" / "l.jsonl")
            """
        ),
        encoding="utf-8",
    )
    study = subprocess.Popen([sys.executable, str(script)], start_new_session=True)
    grandchild = int(_wait_for(pidfile))
    os.killpg(study.pid, signal.SIGTERM)
    assert study.wait(timeout=30) == 128 + signal.SIGTERM
    assert _dead(grandchild)


def test_a_timed_out_run_gets_sigterm_before_sigkill(tmp_path: Path) -> None:
    marker = tmp_path / "terminated"
    script = f"trap 'echo bye > {marker}; exit 0' TERM; sleep 60 & wait"
    rc, _, _ = _run_subprocess(["bash", "-c", script], tmp_path, tmp_path / "log", 1)
    assert rc == 124
    assert marker.read_text().strip() == "bye"  # it could clean up before the KILL


def test_merging_keeps_the_add_prefix_a_path_needs() -> None:
    merged = _merge_overrides({"+sim.foo": 1}, {}, {"sim.foo": 2})
    assert merged == {"+sim.foo": 2}
    assert _merge_overrides({"sim.x": 1}, {"++sim.x": 2}) == {"++sim.x": 2}
    assert _merge_overrides({"+sim.x": 1}, {"~sim.x": None}) == {"~sim.x": None}


def test_run_dirs_anchor_at_the_repo_root_whatever_the_working_directory(tmp_path: Path) -> None:
    study = {
        "schema_version": 1,
        "study": {"name": "s", "run_defaults": {"scenario": "d", "working_directory": "sub"}},
        "hypotheses": {"h": {"conditions": {"c": {}}}},
    }
    path = tmp_path / "study.yaml"
    path.write_text(yaml.safe_dump(study), encoding="utf-8")
    [spec] = expand_runs(path, study, tmp_path)[0]
    expected = (
        tmp_path / "experiments" / "studies" / "s" / "runs" / "h" / "c" / "d" / "seed_1" / "run"
    )
    assert spec.output_dir == str(expected)
    assert planned_run_dir(spec, tmp_path) == expected


def test_lock_records_skip_a_torn_tail_and_runs_no_longer_planned(tmp_path: Path) -> None:
    (tmp_path / "repro_lock.jsonl").write_text(
        json.dumps({"run_id": "a"})
        + "\n"
        + json.dumps({"run_id": "gone"})
        + '\n{"run_id": "b", "st',
        encoding="utf-8",
    )
    with pytest.warns(UserWarning, match="torn last line"):
        assert load_lock_records(tmp_path, ["a", "b"]) == [{"run_id": "a"}]


def test_a_filesystem_without_flock_is_a_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_flock(*_args: object) -> None:
        raise OSError(38, "Function not implemented")

    monkeypatch.setattr(study_artifacts.fcntl, "flock", no_flock)
    with (
        pytest.raises(StudyConfigError, match="does not support flock"),
        study_artifacts_lock(tmp_path),
    ):
        pass
