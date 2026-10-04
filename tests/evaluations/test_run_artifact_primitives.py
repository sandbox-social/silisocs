"""RunArtifact primitives: named artifacts, typed GM records, per-GM semantics, streams."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from silisocs.analysis.panel import Markdown, Panel, validate_panel
from silisocs.evaluations.action_events import EVENT_STREAMS, LIVE_STREAM_RESOLVERS
from silisocs.evaluations.run_artifact import RunArtifact, RunStatus, load_run, load_study
from silisocs.evaluations.study_matrix import matrix_cells
from silisocs.evaluations.vocabulary import EventSemantics
from silisocs.studio.studies import planned_run_count


def _semantics(label: str, role: str, field: str) -> dict[str, Any]:
    return {"roles": {role: [label]}, "fields": {field: [f"payload.{field}"]}, "labels": {}}


def _run(tmp_path: Path, **manifest: Any) -> Path:
    run = tmp_path / "run"
    run.mkdir(parents=True, exist_ok=True)
    (run / "effective_config.yaml").write_text("seed: 3\nsim:\n  llm: {name: m}\n")
    (run / "world.db").write_bytes(b"")
    payload = {
        "status": "success",
        "game_masters": [
            {
                "name": "market",
                "backend_type": "custom",
                "database": "world.db",
                "supports_checkpoint_branching": True,
                "backend_class_path": "pkg.Market",
                "event_semantics": _semantics("trade", "market.trade", "price"),
            },
            {
                "name": "rooms",
                "backend_type": "custom",
                "event_semantics": _semantics("move", "world.move", "room"),
            },
        ],
        "artifacts": {"effective_config": "effective_config.yaml", "sim_metrics": None},
        **manifest,
    }
    (run / "run_manifest.json").write_text(json.dumps(payload), encoding="utf-8")
    return run


def test_artifact_path_and_effective_config_read_the_manifest_index(tmp_path: Path) -> None:
    artifact = load_run(_run(tmp_path))

    assert artifact.artifact_path("effective_config") == artifact.run_dir / "effective_config.yaml"
    assert artifact.artifact_path("sim_metrics") is None  # not recorded
    assert artifact.effective_config == {"seed": 3, "sim": {"llm": {"name": "m"}}}
    assert artifact.is_complete
    with pytest.raises(KeyError, match="Unknown run artifact"):
        artifact.artifact_path("effective_config.yaml")


def test_running_run_resolves_named_artifacts_live(tmp_path: Path) -> None:
    run = _run(tmp_path, status="running", artifacts={})
    (run / "sim_metrics.json").write_text(json.dumps({"counters": {}}), encoding="utf-8")
    artifact = load_run(run)

    assert artifact.status == RunStatus.RUNNING
    assert not artifact.is_complete
    assert artifact.artifact_path("effective_config") == run / "effective_config.yaml"
    assert artifact.metrics == {"counters": {}}


def test_game_masters_are_typed_records(tmp_path: Path) -> None:
    artifact = load_run(_run(tmp_path))
    market, rooms = artifact.game_masters

    assert (market.name, market.backend_type) == ("market", "custom")
    assert market.database == artifact.run_dir / "world.db"
    assert market.supports_checkpoint_branching
    assert market.backend_class_path == "pkg.Market"
    assert rooms.database is None
    assert artifact.backend_types == ["custom"]
    assert artifact.game_master("rooms") is rooms


def test_two_custom_backends_keep_their_own_semantics(tmp_path: Path) -> None:
    """Semantics are keyed by game master, which every event row carries."""
    artifact = load_run(_run(tmp_path))

    market = artifact.semantics_for("market")
    rooms = artifact.semantics_for_event({"gm_name": "rooms", "backend_type": "custom"})
    assert market.labels("market.trade") == {"trade"}
    assert rooms.labels("world.move") == {"move"}
    assert not rooms.labels("market.trade")
    assert artifact.semantics_for("market") is market  # cached on the artifact
    assert artifact.action_labels == []  # neither declares label tags
    assert artifact.semantics_for("nobody") == EventSemantics()


def test_event_streams_are_one_registry(tmp_path: Path) -> None:
    assert set(LIVE_STREAM_RESOLVERS) == set(EVENT_STREAMS)
    artifact = load_run(_run(tmp_path))
    assert all(artifact.event_files(stream) == [] for stream in EVENT_STREAMS)
    with pytest.raises(KeyError, match="Unknown event stream"):
        artifact.event_files("actions")


def test_validate_panel_rejects_unknown_required_streams() -> None:
    class Typo(Panel):
        name = "typo_panel"
        title = "Typo"
        scope = "run"
        requires = frozenset({"action_event"})

        def build(self, artifact: Any, params: dict[str, Any]) -> Markdown:
            return Markdown("x")

    with pytest.raises(ValueError, match="unknown event stream"):
        validate_panel(Typo)


def test_event_semantics_source_reports_the_path() -> None:
    semantics = EventSemantics(fields={"content.parent_id": ("reply_to", "post_id")})

    assert semantics.source({"post_id": 4}, "content.parent_id") == ("post_id", 4)
    assert semantics.source({"reply_to": ""}, "content.parent_id") is None
    assert semantics.value({"reply_to": 2, "post_id": 4}, "content.parent_id") == 2


def _study(tmp_path: Path) -> Path:
    study = tmp_path / "repo" / "experiments" / "studies" / "demo"
    study.mkdir(parents=True)
    (study / "study.yaml").write_text(
        "study:\n  name: demo\n  scenarios: [s]\n  run_defaults: {seeds: [1, 2]}\n"
        "hypotheses:\n  h1:\n    conditions:\n      a: {}\n      b: {seeds: [5]}\n",
        encoding="utf-8",
    )
    return study


def test_progress_falls_back_to_the_shared_matrix_projection(tmp_path: Path) -> None:
    study = load_study(_study(tmp_path))
    cells = matrix_cells(study.definition)

    assert [(cell.condition, cell.seed) for cell in cells] == [("a", 1), ("a", 2), ("b", 5)]
    assert planned_run_count(study.definition or {}) == len(cells) == len(study.progress)
    assert {row["status"] for row in study.progress} == {"pending"}


def test_progress_projects_plan_rows_when_planned(tmp_path: Path) -> None:
    root = _study(tmp_path)
    custom = tmp_path / "elsewhere" / "run-a1"
    custom.mkdir(parents=True)
    (custom / "RUN_COMPLETE.json").write_text("{}")
    plan = {
        "plan": [
            {
                "hypothesis": "h1",
                "condition": "a",
                "scenario": "s",
                "seed": 1,
                "mode": "run",
                "planned_output_dir": str(custom),  # an output override, resolved
            },
            {
                "hypothesis": "h1",
                "condition": "b",
                "scenario": "s",
                "seed": 5,
                "mode": "run",
                "planned_output_dir": "experiments/studies/demo/runs/x/run",  # repo-relative
            },
            {
                "hypothesis": "h1",
                "condition": "r",
                "scenario": "s",
                "seed": 9,
                "mode": "reuse_existing",
                "reused_source": "/data/old",
            },
        ]
    }
    (root / "generated").mkdir()
    (root / "generated" / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

    rows = load_study(root).progress
    assert [row["status"] for row in rows] == ["complete", "pending", "reused"]
    assert rows[0]["run_dir"] == str(custom)
    assert rows[1]["run_dir"] == str(
        (tmp_path / "repo").resolve() / "experiments/studies/demo/runs/x/run"
    )
    assert rows[2]["run_dir"] == "/data/old"


def test_run_status_matches_what_the_session_records() -> None:
    assert {status.value for status in RunStatus} == {
        "running",
        "success",
        "stopped",
        "failed",
        "interrupted",
    }
    assert RunArtifact(Path("."), {"status": "success"}).is_complete
