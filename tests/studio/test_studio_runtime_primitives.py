"""Studio calls runtime primitives instead of mirroring runtime rules."""

from __future__ import annotations

import json
from pathlib import Path

from silisocs.environments.backends.resource_market.app import ResourceMarketApp
from silisocs.environments.backends.twitter_like.app import TwitterLikeApp
from silisocs.environments.gm.components.factory import generic_component_defaults


def test_generic_component_defaults_follow_backend_capability() -> None:
    generic = generic_component_defaults(ResourceMarketApp)
    assert generic == {
        "initialize": "app_initialize",
        "observe": "app_observation",
        "update": "none",
        "action_prompt": "default",
        "resolve": "generic_action",
    }
    assert generic_component_defaults(ResourceMarketApp, tool_calling_mode="multi")["resolve"] == (
        "tool_calling"
    )
    assert generic_component_defaults(TwitterLikeApp)["observe"] == "timeline_every_turn"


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
