"""Pure launch-request validation and command preparation for Studio."""

from __future__ import annotations

import json
import os
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from silisocs.studio.scenario_repository import ScenarioRepository

if TYPE_CHECKING:  # pragma: no cover - typing only
    from silisocs.studio.state import StudioState

#: The launch override that holds an interactive run before episode 0. The job
#: manager reads it back from the argv to know a not-yet-started run is held.
START_PAUSED_OVERRIDE = "sim.engine.control.start_paused=true"


class ScenarioNotFoundError(ValueError):
    """Raised when a launch names a scenario absent from the repository."""


def project_environment(state: StudioState, source_id: str | None = None) -> dict[str, str]:
    """Build the PYTHONPATH a launched subprocess needs to import every source."""
    workspace = state.workspace
    selected = workspace.source(source_id)
    ordered = (selected, *(item for item in workspace.sources if item.id != selected.id))
    paths: list[str] = []
    for source in ordered:
        paths.extend(str(path) for path in (source.path / "src", source.path) if path.is_dir())
    inherited = os.environ.get("PYTHONPATH")
    if inherited:
        paths.append(inherited)
    return {"PYTHONPATH": os.pathsep.join(dict.fromkeys(paths))}


@dataclass(frozen=True)
class LaunchSpec:
    """Validated process inputs ready for the generic job queue."""

    scenario: str
    command: list[str]
    output_dir: Path
    snapshot: dict[str, Any]
    control_path: Path | None = None


def _config_directory(
    payload: Mapping[str, Any], scenario_root: Path, draft_root: Path
) -> tuple[str, Path]:
    scenario = str(payload.get("scenario") or "").strip()
    config_payload = payload.get("config_yaml")
    if bool(scenario) == (config_payload is not None):
        raise ValueError("Provide exactly one of scenario or config_yaml")
    if config_payload is None:
        scenario = ScenarioRepository.validate_name(scenario)
        config_dir = scenario_root / scenario / "conf"
        if not config_dir.is_dir():
            raise ScenarioNotFoundError(f"Scenario {scenario!r} not found")
        return scenario, config_dir

    if isinstance(config_payload, str):
        parsed = yaml.safe_load(config_payload) or {}
        files = parsed.get("files") if isinstance(parsed, dict) else None
        files = files if files is not None else {"world/default.yaml": config_payload}
    elif isinstance(config_payload, dict):
        files = config_payload.get("files", config_payload)
    else:
        raise ValueError("config_yaml must be YAML text or a file mapping")
    if not isinstance(files, dict) or not all(
        isinstance(name, str) and isinstance(text, str) for name, text in files.items()
    ):
        raise ValueError("config_yaml files must map names to YAML text")

    scenario = ScenarioRepository.validate_name(str(payload.get("name") or "custom_config"))
    drafts = ScenarioRepository(draft_root)
    draft_name = f"launch_{uuid.uuid4().hex[:12]}"
    drafts.save(draft_name, files)
    return scenario, drafts.root / draft_name / "conf"


def hydra_path(path: Path) -> str:
    """A path as a quoted Hydra override value (commas, quotes, spaces are literal)."""
    return json.dumps(str(path))


def _output_directory(
    payload: Mapping[str, Any], output_root: Path, scenario: str
) -> tuple[Path, list[str]]:
    """Resolve the run's output directory, which must lie inside the output root.

    Studio only indexes the output root, so a run written elsewhere would be
    invisible to it. A relative path is relative to the output root, and the
    runner always receives the resolved absolute path — as both ``output_dir``
    and Hydra's own ``hydra.run.dir``, so the run keeps everything in one place.
    """
    overrides = payload.get("overrides") or []
    if not isinstance(overrides, list) or not all(isinstance(item, str) for item in overrides):
        raise ValueError("overrides must be a list of strings")
    is_output = [item.lstrip("+").startswith("output_dir=") for item in overrides]
    output_overrides = [
        item.split("=", 1)[1] for item, flag in zip(overrides, is_output, strict=True) if flag
    ]
    if len(output_overrides) > 1 or any(not value.strip() for value in output_overrides):
        raise ValueError("Provide one non-empty output_dir override")
    if any(item.lstrip("+~").startswith("hydra.run.dir") for item in overrides):
        raise ValueError("hydra.run.dir is managed by Studio; set output_dir instead")

    requested_output = payload.get("output_dir")
    if requested_output is not None and not isinstance(requested_output, str):
        raise ValueError("output_dir must be a path string")
    if output_overrides and requested_output:
        raise ValueError("Use the output_dir payload field or an output_dir override, not both")

    selected = output_overrides[0] if output_overrides else requested_output
    if selected and "$" in selected:
        # An interpolation would be resolved by Hydra after the check below.
        raise ValueError("output_dir must be a literal path (no ${...} interpolation)")
    output_dir = (
        (output_root / Path(selected).expanduser()).resolve()
        if selected
        else output_root / scenario / f"studio_{uuid.uuid4().hex[:12]}"
    )
    if not output_dir.is_relative_to(output_root):
        raise ValueError(f"output_dir must be inside the Studio output root {output_root}")
    kept = [item for item, flag in zip(overrides, is_output, strict=True) if not flag]
    quoted = hydra_path(output_dir)
    return output_dir, [*kept, f"++output_dir={quoted}", f"hydra.run.dir={quoted}"]


def prepare_launch(
    payload: Mapping[str, Any],
    *,
    repository_root: str | Path,
    output_root: str | Path,
    draft_root: str | Path,
    scenario_root: str | Path | None = None,
) -> LaunchSpec:
    """Validate a launch payload without importing FastAPI or simulation internals.

    A named scenario is looked up under ``scenario_root`` (default:
    ``<repository_root>/scenarios``) — the connected repository it belongs to.
    """
    scenarios = Path(scenario_root or Path(repository_root) / "scenarios").resolve()
    scenario, config_dir = _config_directory(payload, scenarios, Path(draft_root).resolve())
    output_dir, overrides = _output_directory(payload, Path(output_root).resolve(), scenario)
    control_path, overrides = apply_interactive(payload, output_dir, overrides)
    command = [
        sys.executable,
        "-m",
        "silisocs.runtime.runner",
        "--config-path",
        str(config_dir),
        *overrides,
    ]
    return LaunchSpec(
        scenario=scenario,
        command=command,
        output_dir=output_dir,
        control_path=control_path,
        snapshot={"scenario": scenario, "config_path": str(config_dir), "command": command},
    )


def apply_interactive(
    payload: Mapping[str, Any], output_dir: Path, overrides: list[str]
) -> tuple[Path | None, list[str]]:
    """Return the run-control overrides for an interactive launch.

    Yields the control-file path both Studio (writer) and the runner (reader)
    agree on plus the extended override list, or ``(None, overrides)`` for a
    normal fire-and-forget launch.
    """
    if not payload.get("interactive"):
        return None, overrides
    start_paused = payload.get("start_paused", True)
    if not isinstance(start_paused, bool):
        raise ValueError("start_paused must be a boolean")
    control_path = (output_dir / "run.control").resolve()
    control_overrides = [
        "sim.engine.control.built_in=control_file",
        f"sim.engine.control.control_file={hydra_path(control_path)}",
        START_PAUSED_OVERRIDE if start_paused else "sim.engine.control.start_paused=false",
    ]
    # Interactive runs checkpoint per step (unless the payload says otherwise):
    # a paused or ended run must be resume-stable, and the saved checkpoint is
    # what tells the live view an episode COMPLETED at a hold — the event
    # streams alone cannot distinguish "still running" from "done, holding".
    if not any("sim.checkpoint.every_n_steps=" in item for item in overrides):
        control_overrides.append("sim.checkpoint.every_n_steps=1")
    return control_path, [*overrides, *control_overrides]
