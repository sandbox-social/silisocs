"""One definition of "agent action": system-actor rows never count as agent activity."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from silisocs.analysis.inputs import event_frame
from silisocs.analysis.panel import Grid, Markdown, Table, get_panel
from silisocs.evaluations.action_metrics import build_action_metrics
from silisocs.evaluations.activity_summary import _summarize_activity
from silisocs.evaluations.normalize import is_agent_event
from silisocs.evaluations.run_artifact import RunArtifact, load_run
from silisocs.runtime.types import SYSTEM_ACTOR

_ROWS: list[dict[str, Any]] = [
    {"event_type": "action", "source_user": SYSTEM_ACTOR, "label": "post", "episode": 0},
    {"event_type": "action", "source_user": SYSTEM_ACTOR, "label": "initialize", "episode": 0},
    {"event_type": "action", "source_user": "Ada", "label": "post", "episode": 0},
    {"event_type": "action", "source_user": "Ben", "label": "reply", "episode": 1},
]


@pytest.mark.parametrize(
    ("source_user", "expected"),
    [("Ada", True), (" Ada ", True), (SYSTEM_ACTOR, False), ("", False), (None, False)],
)
def test_is_agent_event(source_user: Any, expected: bool) -> None:
    assert is_agent_event({"source_user": source_user}) is expected
    assert is_agent_event({}) is False


def test_action_metrics_count_agent_actions_only() -> None:
    metrics = build_action_metrics(_ROWS, action_labels=["post", "reply", "initialize"])
    assert metrics["total_events"] == 4  # every row read
    assert metrics["total_action_events"] == 2
    assert set(metrics["per_agent"]) == {"Ada", "Ben"}
    assert metrics["per_episode"]["0"]["active_agents"] == ["Ada"]
    assert metrics["label_counts"] == {"post": 1, "reply": 1}
    aggregated = metrics["aggregated"]
    assert aggregated["num_active_agents"] == 2.0
    assert aggregated["actions_post"] == 1.0  # the seed post is not an agent post
    assert aggregated["actions_initialize"] == 0.0


def test_activity_summary_agrees_with_action_metrics() -> None:
    summary = _summarize_activity(_ROWS)
    assert summary["unique_users"] == ["Ada", "Ben"]
    assert summary["action_counts"] == build_action_metrics(_ROWS)["label_counts"]


def _run(tmp_path: Path) -> RunArtifact:
    rows = [{**row, "backend_type": "twitter_like", "data": {}} for row in _ROWS]
    (tmp_path / "action_events.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    (tmp_path / "run_manifest.json").write_text(
        json.dumps(
            {
                "status": "success",
                "num_agents": 2,
                "num_steps": 2,
                "game_masters": [{"name": "gm", "backend_type": "twitter_like"}],
                "artifacts": {"action_events": ["action_events.jsonl"]},
            }
        )
    )
    return load_run(tmp_path)


def test_event_frame_keeps_system_rows_but_flags_them(tmp_path: Path) -> None:
    frame = event_frame(_run(tmp_path))
    assert len(frame) == 4  # world content (seed posts) stays visible to content panels
    assert [event.is_agent for event in frame] == [False, False, True, True]
    assert [event.actor for event in frame.agent_events()] == ["Ada", "Ben"]
    assert list(frame.to_pandas()["is_agent"]) == [False, False, True, True]


def test_agent_facing_panels_skip_system_rows(tmp_path: Path) -> None:
    artifact = _run(tmp_path)
    inspector = get_panel("agent_inspector")().build(artifact, {})
    assert isinstance(inspector, Table)
    assert [row["agent"] for row in inspector.rows] == ["Ada", "Ben"]

    health = get_panel("health_summary")().build(artifact, {})
    assert isinstance(health, Grid)
    committed = [
        item.text
        for item in health.items
        if isinstance(item, Markdown) and "Committed" in item.text
    ]
    assert committed == ["**2**\nCommitted actions"]
