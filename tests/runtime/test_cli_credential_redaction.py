"""CLI credentials never reach disk, even when the run fails or is a multirun."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_SECRET = "sk-CLI-LEAK-7731"
_REPO = Path(__file__).resolve().parents[2]


def _silisocs(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "silisocs.runtime.runner", *args],
        cwd=_REPO,
        check=False,
        text=True,
        capture_output=True,
    )


def _files_with_secret(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file() and _SECRET in p.read_text(errors="ignore")]


def test_a_run_that_fails_validation_leaves_no_credential_on_disk(tmp_path: Path) -> None:
    result = _silisocs(
        "sim.llm.provider=scripted",
        f"sim.llm.api_key={_SECRET}",
        "sim.checkpoint.source_run=/nonexistent/run",
        f"hydra.run.dir={tmp_path / 'hydra'}",
    )

    assert result.returncode != 0
    assert _files_with_secret(tmp_path) == []


def test_multirun_snapshot_is_redacted(tmp_path: Path) -> None:
    result = _silisocs(
        "-m",
        "num_agents=2",
        "num_steps=1",
        "sim.llm.provider=scripted",
        f"sim.llm.api_key={_SECRET}",
        f"hydra.sweep.dir={tmp_path / 'sweep'}",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "sweep" / "multirun.yaml").is_file()
    assert _files_with_secret(tmp_path) == []
