"""Regression tests for the study runner: planning, execution, and summaries.

Override serialization and precedence, plan validation, filter propagation to
submitted jobs, run-directory resolution, evaluator resume, process-group
teardown, the study-wide record merge, and the summary statistics.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from hydra.core.override_parser.overrides_parser import OverridesParser

from silisocs.studies.execute import (
    RUN_COMPLETE_MARKER,
    _extract_output_dir_from_line,
    _resume_complete_spec,
    _run_subprocess,
    _set_aside_stale_run_dir,
    run_command_with_optional_hooks,
)
from silisocs.studies.plan import (
    _normalize_override_value,
    build_submitit_job_commands,
    expand_runs,
    planned_run_dir,
    render_bash_script,
    runner_overrides,
    submitit_group_filters,
)
from silisocs.studies.study_artifacts import build_summary, load_lock_records
from silisocs.studies.study_types import EvalSpec, RunSpec, StudyConfigError

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _study(conditions: dict[str, Any], **run_defaults: Any) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "study": {"name": "s", "run_defaults": {"scenario": "default", **run_defaults}},
        "hypotheses": {"h": {"conditions": conditions}},
    }


def _expand(tmp_path: Path, study: dict[str, Any]) -> list[RunSpec]:
    path = tmp_path / "study.yaml"
    path.write_text(yaml.safe_dump(study), encoding="utf-8")
    return expand_runs(path, study)[0]


def _spec(tmp_path: Path, **overrides: Any) -> RunSpec:
    fields: dict[str, Any] = {
        "run_id": "h__c__default__seed1",
        "study_name": "s",
        "study_id": "s",
        "hypothesis_id": "h",
        "condition_id": "c",
        "sub_experiment": "c",
        "scenario": "default",
        "seed": 1,
        "run_name": "r",
        "execution_mode": "run",
        "overrides": {},
        "config_path": None,
        "runner_module": "m",
        "re_evaluate": False,
    }
    return RunSpec(**{**fields, **overrides})


# --------------------------------------------------------------- override grammar


@pytest.mark.parametrize(
    "value",
    ["true", "123", "1.5", "null", "café", "a\\b", "a\\", "it's", 'a"b', "line\nbreak", "x,y", ""],
)
def test_string_overrides_parse_back_to_the_same_string(value: str) -> None:
    parsed = OverridesParser.create().parse_override(f"k={_normalize_override_value(value)}")
    assert parsed.value() == value


def test_override_dict_keys_hydra_would_retype_are_rejected() -> None:
    assert _normalize_override_value({"a": "x y"}) == "{a:'x y'}"
    with pytest.raises(StudyConfigError, match="plain identifiers"):
        _normalize_override_value({"1": 2})


def test_free_text_study_name_is_quoted_for_hydra(tmp_path: Path) -> None:
    [spec] = _expand(tmp_path, _study({"c": {"overrides": {}}}))
    spec = RunSpec(**{**spec.__dict__, "study_name": "a,b [x]=y"})
    token = next(t for t in runner_overrides(spec) if t.startswith("experiment_name="))
    assert OverridesParser.create().parse_override(token).value() == "a,b [x]=y"


def test_most_specific_override_is_emitted_last_across_prefixes(tmp_path: Path) -> None:
    study = _study({"c": {"overrides": {"++sim.x": "cond"}}}, overrides={"sim.x": "default"})
    [spec] = _expand(tmp_path, study)
    # One entry per config path, the condition's, whatever its prefix.
    assert spec.overrides["++sim.x"] == "cond"
    assert "sim.x" not in spec.overrides


def test_planner_owned_override_keys_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(StudyConfigError, match="set by the planner"):
        _expand(tmp_path, _study({"c": {"overrides": {"++seed": 5}}}))


def test_unknown_plain_run_defaults_key_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(StudyConfigError, match=r"unknown key\(s\) \['max_concurrent'\]"):
        _expand(tmp_path, _study({"c": {}}, max_concurrent=4))


def test_duplicate_seeds_and_colliding_output_dirs_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(StudyConfigError, match="share run_id"):
        _expand(tmp_path, _study({"c": {"seeds": [1, 1]}}))
    with pytest.raises(StudyConfigError, match="share output_dir"):
        _expand(
            tmp_path, _study({"c": {"seeds": [1, 2]}}, output_root_override="out/{condition_id}")
        )


# --------------------------------------------------------------- plan / dispatch


def test_submitit_groups_keep_the_submissions_own_filters(tmp_path: Path) -> None:
    specs = _expand(tmp_path, _study({"c1": {"seeds": [1, 2]}, "c2": {"seeds": [1]}}))
    selected = [s for s in specs if s.condition_id == "c1" and s.seed == 1]
    [command] = build_submitit_job_commands(
        study_path=tmp_path / "study.yaml",
        repo_root=tmp_path,
        groups=submitit_group_filters(selected, "hypothesis"),
        max_concurrent=1,
        timeout_seconds=0,
        base_filters={"only_condition": "c1", "only_seed": "1", "only_run_id": None},
    )
    assert command[command.index("--only-condition") + 1] == "c1"
    assert command[command.index("--only-seed") + 1] == "1"
    assert command[command.index("--only-hypothesis") + 1] == "h"


def test_bash_script_keeps_a_newline_in_a_reuse_source_inside_the_comment(tmp_path: Path) -> None:
    spec = _spec(tmp_path, execution_mode="reuse_existing", reused_source="a\nrm -rf /")
    lines = render_bash_script([spec], tmp_path).splitlines()
    assert not any(line.startswith("rm") for line in lines)


def test_slurm_templates_are_valid_bash() -> None:
    for script in (PROJECT_ROOT / "slurm_scripts").glob("*.sh"):
        subprocess.run(["bash", "-n", str(script)], check=True)


# --------------------------------------------------------------- run directories


def test_output_dir_is_parsed_only_from_its_own_line_and_keeps_spaces() -> None:
    assert _extract_output_dir_from_line("Output directory: /r/My Study/run\n") == "/r/My Study/run"
    assert _extract_output_dir_from_line("Simulation complete: output_dir=/r/My Study") is None


def test_planned_run_dir_resolves_against_the_runs_working_directory(tmp_path: Path) -> None:
    spec = _spec(tmp_path, output_dir="out/run", working_directory="sub")
    assert planned_run_dir(spec, tmp_path) == (tmp_path / "sub" / "out" / "run").resolve()


# --------------------------------------------------------------- evaluators


def _eval_spec(script: Path) -> EvalSpec:
    return EvalSpec(
        eval_id="e",
        enabled=True,
        command=(sys.executable, str(script)),
        input_mode="run_dir",
        output_arg="--output",
        run_dir_arg="--run-dir",
        static_args=(),
        explicit_args={},
        include_run_dir_in_explicit=True,
        output_subpath="out.json",
        manage_io_args=True,
    )


def test_resume_reruns_an_evaluator_the_marker_records_as_failed(tmp_path: Path) -> None:
    script = tmp_path / "eval.py"
    script.write_text(
        "import sys, pathlib\n"
        "out = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        'out.write_text(\'{"aggregated": {"m": 1}}\')\n',
        encoding="utf-8",
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    marker = {"run_id": "r", "evaluations": {"e": "failed"}}
    (run_dir / RUN_COMPLETE_MARKER).write_text(json.dumps(marker), encoding="utf-8")
    spec = _spec(tmp_path, output_dir=str(run_dir), eval_specs=(_eval_spec(script),))

    record = _resume_complete_spec(spec, run_dir, tmp_path, tmp_path / "generated", None)

    assert [e["status"] for e in record["evaluations"]] == ["success"]
    rewritten = json.loads((run_dir / RUN_COMPLETE_MARKER).read_text(encoding="utf-8"))
    assert rewritten["evaluations"] == {"e": "success"}


def test_evaluator_exiting_zero_without_output_is_a_failure(tmp_path: Path) -> None:
    script = tmp_path / "noop.py"
    script.write_text("pass\n", encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / RUN_COMPLETE_MARKER).write_text("{}", encoding="utf-8")
    spec = _spec(tmp_path, output_dir=str(run_dir), eval_specs=(_eval_spec(script),))

    record = _resume_complete_spec(spec, run_dir, tmp_path, tmp_path / "generated", None)

    assert record["evaluations"][0]["status"] == "failed"
    assert record["eval_paths"] == {}


# --------------------------------------------------------------- processes


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_dead(pid: int) -> bool:
    for _ in range(50):
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return False


def test_timeout_kills_the_runs_grandchildren(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    script = f"sleep 60 & echo $! > {pidfile}; wait"
    rc, _, _ = _run_subprocess(["bash", "-c", script], tmp_path, tmp_path / "log", 1)
    assert rc == 124
    assert _wait_dead(int(pidfile.read_text()))


def test_setup_command_environment_reaches_the_study_command(tmp_path: Path) -> None:
    out = tmp_path / "out"
    command = [sys.executable, "-c", f"import os; open({str(out)!r}, 'w').write(os.environ['FOO'])"]
    run_command_with_optional_hooks(command, str(tmp_path), "export FOO=bar", None, None, 5)
    assert out.read_text() == "bar"


def test_server_hook_process_group_is_killed_on_teardown(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    server = f"sleep 60 & echo $! > {pidfile}; wait"
    command = [
        sys.executable,
        "-c",
        f"import pathlib, time\nwhile not pathlib.Path({str(pidfile)!r}).exists(): time.sleep(0.05)",
    ]
    run_command_with_optional_hooks(command, str(tmp_path), None, server, None, 5)
    assert _wait_dead(int(pidfile.read_text()))


# --------------------------------------------------------------- records + summary


def test_lock_records_merge_every_invocation_latest_per_run(tmp_path: Path) -> None:
    lines = [
        {"run_id": "a", "status": "failed"},
        {"run_id": "b", "status": "success"},
        {"run_id": "a", "status": "success"},
    ]
    (tmp_path / "repro_lock.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    assert load_lock_records(tmp_path) == [lines[2], lines[1]]


def test_summary_reports_runs_missing_a_metric_and_skips_non_numbers() -> None:
    entries = [
        {"_meta": {"hypothesis": "h", "condition": "c"}, "aggregated": aggregated}
        for aggregated in ({"m": 4.0, "dist": {"a": 1}}, {"dist": {"a": 2}}, {"m": 2.0})
    ]
    summary = build_summary(entries)
    stats = summary["metrics_stats_by_condition"]["h"]["c"]
    assert stats["m"]["n"] == 2
    assert stats["m"]["n_missing"] == 1
    assert "dist" not in stats


@pytest.mark.subprocess
def test_filtered_runs_accumulate_into_one_study_summary(tmp_path: Path) -> None:
    """Parallel/filtered `run` invocations must not erase each other's records."""
    from silisocs.studies.cli import build_parser, cmd_run
    from tests.studies.test_study_run_reporting import _write_stub_runner, _write_study

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    study_path = _write_study(
        repo_root / "study",
        runner=_write_stub_runner(tmp_path),
        evaluations=[{"id": "actions", "preset": "builtin.action_metrics_detailed"}],
        conditions={"low": (1, {}), "high": (3, {})},
        seeds=[1],
    )
    for condition in ("low", "high"):
        args = ["--study", str(study_path), "--repo-root", str(repo_root), "run", "--yes"]
        assert cmd_run(build_parser().parse_args([*args, "--only-condition", condition])) == 0

    generated = repo_root / "experiments" / "studies" / "stub_study" / "generated"
    summary = json.loads((generated / "organized" / "summary.json").read_text(encoding="utf-8"))
    assert set(summary["metrics_by_condition"]["h1"]) == {"low", "high"}
    lock = json.loads((generated / "repro_lock.json").read_text(encoding="utf-8"))
    assert len(lock["records"]) == 2


def test_unresumable_run_dir_is_set_aside_but_a_checkpointed_one_resumes(tmp_path: Path) -> None:
    """The runtime refuses a fresh start into a non-empty dir; retries must still work."""
    failed = tmp_path / "failed"
    failed.mkdir()
    (failed / "effective_config.yaml").write_text("num_steps: 1\n", encoding="utf-8")
    resumable = tmp_path / "resumable"
    (resumable / "checkpoints").mkdir(parents=True)
    (resumable / "checkpoints" / "step_2_checkpoint.json").write_text("{}", encoding="utf-8")

    stale = _set_aside_stale_run_dir(_spec(tmp_path, output_dir=str(failed)), tmp_path, False)
    assert stale is not None and stale.name.startswith("failed.stale-")
    assert not failed.exists()
    assert (stale / "effective_config.yaml").is_file()  # moved, never deleted

    resumable_spec = _spec(tmp_path, output_dir=str(resumable))
    assert _set_aside_stale_run_dir(resumable_spec, tmp_path, False) is None
    assert resumable.is_dir()
    # --force re-runs from scratch, so even a checkpointed dir is set aside.
    assert _set_aside_stale_run_dir(resumable_spec, tmp_path, True) is not None
    assert not resumable.exists()
