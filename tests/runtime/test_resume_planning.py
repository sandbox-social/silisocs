"""Unit tests for checkpoint resume planning (runtime/execution/resume.py).

Filesystem-light tests of the one fresh-start-vs-resume decision the session
delegates to ``plan_checkpoint_resume``: fresh starts, the dirty-directory
refusal, the auto-resume config-drift check, and event-log truncation.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from silisocs.initialization.context import InitializationContext
from silisocs.runtime.execution.resume import (
    ResumePlan,
    discard_abandoned_timeline,
    plan_checkpoint_resume,
    truncate_event_logs,
)

_LOGGER = logging.getLogger(__name__)
_RESTORE = SimpleNamespace(built_in="social_action_event_replay", class_path=None, params={})


class _Metrics:
    @contextmanager
    def phase(self, _name: str) -> Any:
        yield


def _plan(
    output_dir: Path, checkpoint_cfg: Any, config: dict[str, Any] | None = None
) -> ResumePlan:
    return plan_checkpoint_resume(
        checkpoint_cfg=checkpoint_cfg,
        output_dir=str(output_dir),
        current_config=config or {"num_steps": 2, "seed": 1},
        metrics=_Metrics(),
        logger=_LOGGER,
    )


def _prior_run(run_dir: Path, *, config: dict[str, Any], checkpoint_step: int | None) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "effective_config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    if checkpoint_step is not None:
        checkpoints = run_dir / "checkpoints"
        checkpoints.mkdir()
        (checkpoints / f"step_{checkpoint_step}_checkpoint.json").write_text(
            json.dumps({"step": checkpoint_step, "objects": {}}), encoding="utf-8"
        )


def _auto(**overrides: Any) -> SimpleNamespace:
    fields = {"source_run": None, "source_step": None, "auto_resume": True, "restore": _RESTORE}
    return SimpleNamespace(**(fields | overrides))


def test_fresh_start_returns_defaults_and_passes_context_through(tmp_path):
    context = InitializationContext(shared_memories=("seed",))
    plan = _plan(tmp_path, None)
    assert plan == ResumePlan()
    assert plan.initializer_context(context) is context


def test_source_run_requires_restore_strategy(tmp_path):
    with pytest.raises(ValueError, match="source_run requires sim.checkpoint.restore"):
        _plan(tmp_path, _auto(source_run=str(tmp_path), restore=None))


def test_source_step_without_source_run_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="source_step requires"):
        _plan(tmp_path, _auto(source_step=3))


def test_malformed_save_cadence_fails_before_the_run(tmp_path):
    with pytest.raises(ValueError, match="every_n_steps"):
        _plan(tmp_path, _auto(every_n_steps=0))


def test_non_boolean_auto_resume_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="auto_resume must be true or false"):
        _plan(tmp_path, _auto(auto_resume="false"))


def test_fresh_start_refuses_a_directory_holding_a_prior_runs_data(tmp_path):
    _prior_run(tmp_path, config={"num_steps": 2}, checkpoint_step=None)
    (tmp_path / "run_manifest.json").write_text(json.dumps({"status": "failed"}), "utf-8")
    (tmp_path / "twitter_like.db").write_bytes(b"")
    with pytest.raises(ValueError, match="ended 'failed' before its first checkpoint"):
        _plan(tmp_path, _auto())


def test_a_failed_attempt_that_wrote_no_data_can_be_retried_in_place(tmp_path):
    _prior_run(tmp_path, config={"num_steps": 2}, checkpoint_step=None)
    (tmp_path / "run_manifest.json").write_text(json.dumps({"status": "failed"}), "utf-8")
    assert _plan(tmp_path, _auto()) == ResumePlan()


def test_disabled_auto_resume_refuses_a_checkpointed_directory(tmp_path):
    _prior_run(tmp_path, config={"num_steps": 2}, checkpoint_step=1)
    with pytest.raises(ValueError, match="already holds a run's data"):
        _plan(tmp_path, _auto(auto_resume=False))


def test_branch_child_refuses_a_directory_with_action_events(tmp_path):
    parent, child = tmp_path / "parent", tmp_path / "child"
    _prior_run(parent, config={"num_steps": 2}, checkpoint_step=1)
    child.mkdir()
    (child / "action_events.jsonl").write_text("{}\n", encoding="utf-8")
    branch = SimpleNamespace(id="b1")
    with pytest.raises(ValueError, match="relaunch it into a fresh output_dir"):
        _plan(child, _auto(source_run=str(parent), branch=branch))


def test_resuming_a_run_that_already_covers_num_steps_is_refused(tmp_path):
    _prior_run(tmp_path, config={"num_steps": 2, "seed": 1}, checkpoint_step=2)
    with pytest.raises(ValueError, match="Nothing to run"):
        _plan(tmp_path, _auto())


def test_run_control_changes_and_new_defaults_do_not_block_auto_resume(tmp_path, caplog):
    _prior_run(tmp_path, config={"num_steps": 2, "seed": 1}, checkpoint_step=1)
    config = {
        "num_steps": 2,
        "seed": 1,
        "sim": {"engine": {"control": {"built_in": "stdin"}}, "new_default": True},
    }
    with caplog.at_level("WARNING"):
        assert _plan(tmp_path, _auto(), config=config).start_step == 1
    assert "sim.new_default" in caplog.text


def test_auto_resume_refuses_a_drifted_config(tmp_path):
    _prior_run(tmp_path, config={"num_steps": 2, "seed": 1}, checkpoint_step=1)
    with pytest.raises(ValueError, match=r"config changed .*seed"):
        _plan(tmp_path, _auto(), config={"num_steps": 2, "seed": 7})


def test_auto_resume_allows_extending_the_run(tmp_path):
    _prior_run(
        tmp_path,
        config={"num_steps": 2, "seed": 1, "sim": {"checkpoint": {"every_n_steps": 1}}},
        checkpoint_step=1,
    )
    plan = _plan(
        tmp_path,
        _auto(),
        config={"num_steps": 5, "seed": 1, "sim": {"checkpoint": {"every_n_steps": 2}}},
    )
    assert plan.start_step == 1
    assert plan.checkpoint_meta["auto_resumed"] is True


def test_discarding_the_abandoned_timeline_truncates_logs_and_later_checkpoints(tmp_path):
    _prior_run(tmp_path, config={"num_steps": 5, "seed": 1}, checkpoint_step=1)
    checkpoints = tmp_path / "checkpoints"
    for later in ("step_3_checkpoint.json", "step_3_objects_0000.jsonl", "step_3_gm_00.db"):
        (checkpoints / later).write_text("{}", encoding="utf-8")
    rows = [{"episode": None}, {"episode": 0}, {"episode": 1}, {"episode": 2}]
    (tmp_path / "action_events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    (tmp_path / "probe_events.jsonl").write_text(
        json.dumps({"episode": 0, "anchor": "run_end"}) + "\n", encoding="utf-8"
    )
    (tmp_path / "prompts_and_responses.jsonl").write_text(
        json.dumps({"episode_idx": -1}) + "\n" + json.dumps({"episode_idx": 1}) + "\n",
        encoding="utf-8",
    )

    plan = _plan(tmp_path, _auto(source_run=str(tmp_path), source_step=1))
    assert plan.in_place
    # Planning alone changes nothing: the session discards only after restoring.
    assert (checkpoints / "step_3_checkpoint.json").is_file()

    discard_abandoned_timeline(tmp_path, step=plan.start_step)

    kept = (tmp_path / "action_events.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["episode"] for line in kept] == [None, 0]
    assert (tmp_path / "probe_events.jsonl").read_text(encoding="utf-8") == ""
    prompts = (tmp_path / "prompts_and_responses.jsonl").read_text(encoding="utf-8")
    assert [json.loads(line)["episode_idx"] for line in prompts.splitlines()] == [-1]
    assert sorted(path.name for path in checkpoints.iterdir()) == ["step_1_checkpoint.json"]


def test_truncate_event_logs_covers_per_gm_logs(tmp_path):
    per_gm = tmp_path / "gm_a"
    per_gm.mkdir()
    (per_gm / "exposure_events.jsonl").write_text(
        json.dumps({"episode": 0}) + "\n" + json.dumps({"episode": 3}) + "\n", encoding="utf-8"
    )
    truncate_event_logs(tmp_path, before_episode=1)
    lines = (per_gm / "exposure_events.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["episode"] for line in lines] == [0]


def test_truncate_event_logs_covers_every_registered_stream(tmp_path, monkeypatch):
    """Truncation iterates EVENT_STREAMS: a newly registered stream needs no edit."""
    from silisocs.evaluations import action_events

    monkeypatch.setitem(action_events.EVENT_STREAMS, "custom_events", "custom_events.jsonl")
    for name in ("custom_events.jsonl", "harness_events.jsonl"):
        (tmp_path / name).write_text(
            json.dumps({"episode": 0}) + "\n" + json.dumps({"episode": 2}) + "\n",
            encoding="utf-8",
        )
    truncate_event_logs(tmp_path, before_episode=1)
    for name in ("custom_events.jsonl", "harness_events.jsonl"):
        lines = (tmp_path / name).read_text(encoding="utf-8").splitlines()
        assert [json.loads(line)["episode"] for line in lines] == [0]


def test_truncate_event_logs_survives_a_torn_last_line(tmp_path):
    """A run killed mid-append leaves a partial last row; resume drops it, not the run."""
    (tmp_path / "action_events.jsonl").write_text(
        json.dumps({"episode": 0}) + "\n" + json.dumps({"episode": 1}) + "\n"
        '{"episode": 2, "label": "cre',
        encoding="utf-8",
    )
    with pytest.warns(UserWarning, match="torn last line"):
        truncate_event_logs(tmp_path, before_episode=1)
    lines = (tmp_path / "action_events.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["episode"] for line in lines] == [0]


def test_truncate_event_logs_rejects_corruption_before_the_last_line(tmp_path):
    path = tmp_path / "action_events.jsonl"
    path.write_text(
        json.dumps({"episode": 0})
        + "\n"
        + '{"episode": 1, "label": "cre\n'
        + json.dumps({"episode": 2})
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="action_events.jsonl"):
        truncate_event_logs(tmp_path, before_episode=1)


def _finished_run(run_dir: Path, *, num_steps: int, checkpoint_step: int) -> None:
    _prior_run(run_dir, config={"num_steps": num_steps, "seed": 1}, checkpoint_step=checkpoint_step)
    (run_dir / "run_manifest.json").write_text(json.dumps({"status": "success"}), "utf-8")


def test_auto_resume_refuses_a_run_that_already_completed_the_same_num_steps(tmp_path):
    # The last checkpoint predates the final episode (coarse save cadence), so the
    # plain "nothing to run" check would not catch it: the manifest's status does.
    _finished_run(tmp_path, num_steps=2, checkpoint_step=1)
    with pytest.raises(ValueError, match="already completed"):
        _plan(tmp_path, _auto(), config={"num_steps": 2, "seed": 1})


def test_auto_resume_extends_a_finished_run_when_num_steps_is_raised(tmp_path):
    _finished_run(tmp_path, num_steps=2, checkpoint_step=1)
    plan = _plan(tmp_path, _auto(), config={"num_steps": 5, "seed": 1})
    assert plan.start_step == 1
    assert plan.in_place


def test_an_explicit_source_run_may_rewind_a_finished_run(tmp_path):
    """The finished-run guard is for the implicit in-place auto-resume only."""
    _finished_run(tmp_path, num_steps=2, checkpoint_step=1)
    plan = _plan(
        tmp_path,
        _auto(source_run=str(tmp_path), source_step=1),
        config={"num_steps": 2, "seed": 1},
    )
    assert plan.start_step == 1
