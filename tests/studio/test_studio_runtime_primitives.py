"""Studio calls runtime primitives instead of mirroring runtime rules."""

from __future__ import annotations

import json
from pathlib import Path

from silisocs.environments.gm.components.factory import generic_component_defaults


def test_generic_component_defaults_are_the_backend_neutral_ones() -> None:
    assert generic_component_defaults() == {
        "initialize": "app_initialize",
        "next_acting": "all_agents",
        "action_prompt": "default",
        "observe": "app_observation",
        "resolve": "generic_action",
        "update": "app_update",
    }
    assert generic_component_defaults(tool_calling_mode="multi")["resolve"] == "tool_calling"


def test_warmup_loads_installed_plugins(monkeypatch, tmp_path: Path) -> None:
    from silisocs.runtime import plugins
    from silisocs.studio.app import StudioWarmup

    calls: list[object] = []
    monkeypatch.setattr(plugins, "load_plugins", calls.append)

    class _Workspace:
        def extension_catalog(self) -> None:
            return None

    warmup = StudioWarmup(_Workspace())  # type: ignore[arg-type]
    warmup._run()
    assert calls == [None]
    assert warmup.ready


def test_dead_job_manifest_is_marked_failed_with_the_runtime_status(tmp_path: Path) -> None:
    from silisocs.evaluations.run_artifact import RunStatus, load_run
    from silisocs.studio.jobs.manager import JobManager

    run = tmp_path / "run"
    run.mkdir()
    (run / "run_manifest.json").write_text(json.dumps({"status": "running"}), encoding="utf-8")

    JobManager._finalize_run_manifest(str(run), "gone")
    artifact = load_run(run)
    assert artifact.status == RunStatus.FAILED
    assert artifact.manifest["error"] == "gone"
    assert not JobManager._output_complete(str(run))
