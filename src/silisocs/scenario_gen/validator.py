"""validator module. Auto-generated module docstring."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass
class ValidationResult:
    """ValidationResult."""

    ok: bool
    stdout: str
    stderr: str

    def __str__(self) -> str:
        """Render the result as a PASS/FAIL block with captured output."""
        status = "PASS" if self.ok else "FAIL"
        lines = [f"[{status}]"]
        if self.stdout.strip():
            lines.append(self.stdout.strip())
        if self.stderr.strip():
            lines.append(self.stderr.strip())
        return "\n".join(lines)


def validate_scenario(world_root: Path | str) -> ValidationResult:
    """Dry-run a scenario config: build its runtime and run zero steps, in a temp dir.

    Uses the interpreter running this command (not ``uv``) so pip installs work.
    """
    conf_path = Path(world_root) / "conf"
    result = subprocess.run(
        [sys.executable, "-m", "silisocs.runtime.config_dry_run", "--config-path", str(conf_path)],
        capture_output=True,
        text=True,
        check=False,  # the return code is the result
    )
    return ValidationResult(
        ok=result.returncode == 0,
        stdout=result.stdout,
        stderr=result.stderr,
    )


def validate_study(study_root: Path | str) -> ValidationResult:
    """Expand a study plan to confirm all conditions and overrides resolve."""
    result = subprocess.run(
        [sys.executable, "-m", "silisocs.studies.run_study", "--study", str(study_root), "plan"],
        capture_output=True,
        text=True,
        check=False,  # the return code is the result
    )
    return ValidationResult(
        ok=result.returncode == 0,
        stdout=result.stdout,
        stderr=result.stderr,
    )
