"""Tests for checkpoint auto-resume helpers (has_checkpoints / select_resume_source)."""

from __future__ import annotations

from pathlib import Path

import pytest

from silisocs.runtime.checkpointing import has_checkpoints, select_resume_source


def _write_checkpoint(output_dir: Path, step: int = 1) -> None:
    checkpoints = output_dir / "checkpoints"
    checkpoints.mkdir(parents=True, exist_ok=True)
    (checkpoints / f"step_{step}_checkpoint.json").write_text("{}", encoding="utf-8")


def test_has_checkpoints(tmp_path: Path) -> None:
    assert has_checkpoints(tmp_path / "does_not_exist") is False

    empty = tmp_path / "empty"
    (empty / "checkpoints").mkdir(parents=True)
    assert has_checkpoints(empty) is False

    unrelated = tmp_path / "unrelated"
    (unrelated / "checkpoints").mkdir(parents=True)
    (unrelated / "checkpoints" / "notes.txt").write_text("x", encoding="utf-8")
    assert has_checkpoints(unrelated) is False

    real = tmp_path / "real"
    _write_checkpoint(real, step=1)
    assert has_checkpoints(real) is True


def test_select_explicit_source_run_wins(tmp_path: Path) -> None:
    # Explicit source_run always selected, even without its own checkpoints
    # and regardless of auto_resume.
    source = tmp_path / "prior_run"
    source.mkdir()
    output = tmp_path / "this_run"
    output.mkdir()
    selected = select_resume_source(
        str(source),
        auto_resume=False,
        restore_present=True,
        output_dir=str(output),
    )
    assert selected == source.resolve()


def test_select_explicit_relative_source_run_resolved(tmp_path: Path) -> None:
    selected = select_resume_source(
        "relative/prior",
        auto_resume=True,
        restore_present=True,
        output_dir=str(tmp_path),
    )
    assert selected is not None
    assert selected.is_absolute()


def test_select_auto_resume_picks_output_dir(tmp_path: Path) -> None:
    output = tmp_path / "this_run"
    output.mkdir()
    _write_checkpoint(output, step=2)
    selected = select_resume_source(
        None,
        auto_resume=True,
        restore_present=True,
        output_dir=str(output),
    )
    assert selected == output.resolve()


@pytest.mark.parametrize(
    ("auto_resume", "restore_present", "has_checkpoint"),
    [(False, True, True), (True, True, False), (True, False, True)],
    ids=["auto_resume_disabled", "no_checkpoints", "restore_absent"],
)
def test_select_no_resume(
    tmp_path: Path, auto_resume: bool, restore_present: bool, has_checkpoint: bool
) -> None:
    output = tmp_path / "this_run"
    output.mkdir()
    if has_checkpoint:
        _write_checkpoint(output, step=1)
    selected = select_resume_source(
        None,
        auto_resume=auto_resume,
        restore_present=restore_present,
        output_dir=str(output),
    )
    assert selected is None
