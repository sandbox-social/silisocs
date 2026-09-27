"""The evaluator authoring path: run_evaluator + the evaluation-preset registry."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from silisocs.evaluations import activity_summary
from silisocs.evaluations.cli import evaluator_parser, required_event_files, run_evaluator
from silisocs.evaluations.run_artifact import RunArtifact, load_run
from silisocs.studies import evaluation_presets
from silisocs.studies.evaluation_presets import (
    BUILTIN_EVAL_PRESETS,
    EVAL_PRESETS,
    PYTHON_TOKEN,
    register_eval_preset,
)


def _run(tmp_path: Path) -> Path:
    run = tmp_path / "run"
    run.mkdir()
    (run / "action_events.jsonl").write_text(
        json.dumps({"source_user": "Ada", "label": "post", "episode": 1}) + "\n",
        encoding="utf-8",
    )
    (run / "run_manifest.json").write_text(
        json.dumps({"status": "success", "artifacts": {"action_events": ["action_events.jsonl"]}}),
        encoding="utf-8",
    )
    return run


def test_run_evaluator_owns_parsing_loading_and_writing(tmp_path: Path) -> None:
    run = _run(tmp_path)
    out = tmp_path / "nested" / "eval.json"

    def evaluate(artifact: RunArtifact) -> dict[str, object]:
        return {"aggregated": {"actions": len(artifact.actions)}}

    written = run_evaluator(evaluate, argv=["--run-dir", str(run), "--output", str(out)])

    assert written == out.resolve()
    assert json.loads(out.read_text()) == {
        "run_dir": str(run.resolve()),
        "aggregated": {"actions": 1},
    }


def test_run_evaluator_accepts_a_parsed_namespace_with_extra_options(tmp_path: Path) -> None:
    run = _run(tmp_path)
    parser = evaluator_parser()
    parser.add_argument("--label", default="post")
    args = parser.parse_args(
        ["--run-dir", str(run), "-o", str(tmp_path / "e.json"), "--label", "x"]
    )

    run_evaluator(lambda artifact: {"label": args.label}, args=args)
    assert json.loads((tmp_path / "e.json").read_text())["label"] == "x"


def test_required_event_files_fails_loud_for_an_unrecorded_stream(tmp_path: Path) -> None:
    artifact = load_run(_run(tmp_path))
    assert required_event_files(artifact, "action_events")
    with pytest.raises(FileNotFoundError, match="probe_events"):
        required_event_files(artifact, "probe_events")


def test_builtin_summary_evaluator_runs_through_the_shared_cli(tmp_path: Path) -> None:
    run = _run(tmp_path)
    out = tmp_path / "summary.json"
    activity_summary.main(["--run-dir", str(run), "--output", str(out)])

    payload = json.loads(out.read_text())
    assert payload["action_counts"] == {"post": 1}
    assert payload["run_dir"] == str(run.resolve())


def test_builtin_presets_are_registered_through_the_public_seam() -> None:
    assert BUILTIN_EVAL_PRESETS is EVAL_PRESETS
    assert "builtin.study_eval" in EVAL_PRESETS
    spec = {"command": [PYTHON_TOKEN, "-m", "mylab.eval"], "output_subpath": "mylab.json"}

    try:
        register_eval_preset("test.mylab", spec)
        register_eval_preset("test.mylab", spec)  # idempotent for the same spec
        assert EVAL_PRESETS["test.mylab"]["command"] == [PYTHON_TOKEN, "-m", "mylab.eval"]
        with pytest.raises(ValueError, match="already registered"):
            register_eval_preset("test.mylab", {"command": ["other"]})
        with pytest.raises(ValueError, match="command"):
            register_eval_preset("test.empty", {"command": []})
        # A typo'd key would otherwise be silently ignored by every study using it.
        with pytest.raises(ValueError, match=r"unknown key\(s\) \['output_subpth'\]"):
            register_eval_preset("test.typo", {"command": ["x"], "output_subpth": "a.json"})
        assert "test.typo" not in EVAL_PRESETS
    finally:
        evaluation_presets._EVAL_PRESETS.pop("test.mylab", None)
