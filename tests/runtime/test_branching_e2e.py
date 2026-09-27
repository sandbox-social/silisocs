"""End-to-end checkpoint branches: a real scripted parent run, then child runs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from silisocs import compose_config, load_run, run_simulation

_BASE = [
    "num_agents=2",
    "sim.llm.provider=scripted",
    "sim.max_concurrent_actions=2",
    "sim.checkpoint.every_n_steps=1",
]


def _run(output_dir: Path, *overrides: str) -> Path:
    return run_simulation(compose_config(overrides=[*_BASE, *overrides]), output_dir=output_dir)


def _branch_args(parent: Path, step: int, *, mode: str = "exact", keys=("num_steps",)) -> list[str]:
    return [
        f"sim.checkpoint.source_run={parent}",
        f"sim.checkpoint.source_step={step}",
        "sim.checkpoint.auto_resume=false",
        "sim.checkpoint.branch.id=b1",
        "sim.checkpoint.branch.parent_run_id=parent",
        f"sim.checkpoint.branch.checkpoint_step={step}",
        f"sim.checkpoint.branch.mode={mode}",
        f"sim.checkpoint.branch.override_keys={json.dumps(list(keys))}",
    ]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def parent(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _run(tmp_path_factory.mktemp("branching") / "parent", "num_steps=2")


def test_exact_branch_continues_from_the_checkpoint_in_its_own_world(
    parent: Path, tmp_path: Path
) -> None:
    parent_db = _digest(parent / "twitter_like.db")

    child = _run(tmp_path / "child", "num_steps=3", *_branch_args(parent, 1))

    artifact = load_run(child)
    assert artifact.status == "success"
    assert artifact.lineage["id"] == "b1"
    assert artifact.lineage["checkpoint_step"] == 1
    assert artifact.lineage["mode"] == "exact"
    assert sorted(path.name for path in (child / "checkpoints").iterdir()) == [
        "step_2_checkpoint.json",
        "step_3_checkpoint.json",
    ]
    episodes = {
        json.loads(line)["episode"]
        for line in (child / "action_events.jsonl").read_text(encoding="utf-8").splitlines()
    }
    # A snapshot-restored GM is not re-initialized on resume, so no phantom episode-0 rows.
    assert episodes == {1, 2}
    assert _digest(parent / "twitter_like.db") == parent_db


def test_resampled_branch_runs_under_its_continuation_seed(parent: Path, tmp_path: Path) -> None:
    child = _run(
        tmp_path / "child",
        "num_steps=3",
        "sim.checkpoint.branch.continuation_seed=91",
        *_branch_args(parent, 1, mode="resample"),
    )

    assert load_run(child).seed == 91


def test_branch_rejects_config_drift_without_a_declared_override(
    parent: Path, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="without a declared override: num_steps"):
        _run(tmp_path / "child", "num_steps=3", *_branch_args(parent, 1, keys=()))


def test_branch_from_the_final_checkpoint_must_run_a_step(parent: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least one step"):
        _run(tmp_path / "child", "num_steps=2", *_branch_args(parent, 2, keys=()))


def test_branch_cannot_rewrite_interventions_that_already_fired(
    parent: Path, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="already fired in the parent"):
        _run(
            tmp_path / "child",
            "num_steps=3",
            "++interventions=[{at_step:0,actions:[{kind:broadcast_observation,text:hi}]}]",
            *_branch_args(parent, 1, keys=("num_steps", "interventions")),
        )


def test_branch_rejects_a_backend_database_shared_outside_its_output(tmp_path: Path) -> None:
    shared = f"++env.gm.backend.params.db_path={tmp_path / 'shared.db'}"
    parent = _run(tmp_path / "parent", "num_steps=2", shared)

    with pytest.raises(ValueError, match="outside the branch output directory"):
        _run(tmp_path / "child", "num_steps=3", shared, *_branch_args(parent, 1))
