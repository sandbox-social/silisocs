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


def test_fresh_start_refuses_a_directory_holding_a_prior_run(tmp_path):
    _prior_run(tmp_path, config={"num_steps": 2}, checkpoint_step=None)
    with pytest.raises(ValueError, match="already holds a run"):
        _plan(tmp_path, _auto())


def test_disabled_auto_resume_refuses_a_checkpointed_directory(tmp_path):
    _prior_run(tmp_path, config={"num_steps": 2}, checkpoint_step=1)
    with pytest.raises(ValueError, match="already holds a run"):
        _plan(tmp_path, _auto(auto_resume=False))


def test_branch_child_refuses_a_directory_with_action_events(tmp_path):
    parent, child = tmp_path / "parent", tmp_path / "child"
    _prior_run(parent, config={"num_steps": 2}, checkpoint_step=1)
    child.mkdir()
    (child / "action_events.jsonl").write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="already holds a run"):
        _plan(child, _auto(source_run=str(parent)))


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


def test_in_place_resume_truncates_event_logs_past_the_checkpoint(tmp_path):
    _prior_run(tmp_path, config={"num_steps": 2, "seed": 1}, checkpoint_step=1)
    rows = [{"episode": None}, {"episode": 0}, {"episode": 1}, {"episode": 2}]
    (tmp_path / "action_events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    (tmp_path / "prompts_and_responses.jsonl").write_text(
        json.dumps({"episode_idx": -1}) + "\n" + json.dumps({"episode_idx": 1}) + "\n",
        encoding="utf-8",
    )

    _plan(tmp_path, _auto())

    kept = (tmp_path / "action_events.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["episode"] for line in kept] == [None, 0]
    prompts = (tmp_path / "prompts_and_responses.jsonl").read_text(encoding="utf-8")
    assert [json.loads(line)["episode_idx"] for line in prompts.splitlines()] == [-1]


def test_truncate_event_logs_covers_per_gm_logs(tmp_path):
    per_gm = tmp_path / "gm_a"
    per_gm.mkdir()
    (per_gm / "exposure_events.jsonl").write_text(
        json.dumps({"episode": 0}) + "\n" + json.dumps({"episode": 3}) + "\n", encoding="utf-8"
    )
    truncate_event_logs(tmp_path, before_episode=1)
    lines = (per_gm / "exposure_events.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["episode"] for line in lines] == [0]
