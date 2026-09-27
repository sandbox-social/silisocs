"""Regression tests for the analysis-panel review fixes.

Cyclic reply ids, probe panels scoring answers exactly like the study
evaluators, the study comparison panel's error bars, and the exploration cache
invalidating as a LIVE run's event streams grow.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from silisocs.analysis.exploration import ExplorationQuery, query_series
from silisocs.analysis.panels.content import ContentFeedPanel
from silisocs.analysis.panels.core import ProbeTrendsPanel
from silisocs.analysis.panels.events import ProbeDistributionPanel
from silisocs.analysis.panels.study import ConditionComparisonPanel
from silisocs.evaluations.run_artifact import load_run, load_study


def _jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _run(tmp_path: Path, *, actions=(), probes=(), status: str = "success") -> Path:
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    artifacts: dict[str, list[str]] = {}
    for key, name, rows in (
        ("action_events", "action_events.jsonl", actions),
        ("probe_events", "probe_events.jsonl", probes),
    ):
        if rows:
            _jsonl(run_dir / name, list(rows))
            artifacts[key] = [name]
    manifest = {
        "status": status,
        "game_masters": [{"name": "gm", "backend_type": "twitter_like"}],
        "artifacts": artifacts,
    }
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return run_dir


def _probe_row(label: str, value: Any, episode: int, agent: str = "a") -> dict[str, Any]:
    return {
        "event_type": "probe",
        "label": label,
        "source_user": agent,
        "episode": episode,
        "anchor": "pre_step",
        "data": {"probe_return": value},
    }


def test_content_feed_terminates_on_cyclic_reply_ids(tmp_path: Path) -> None:
    def reply(post_id: str, parent: str) -> dict[str, Any]:
        data = {"post_id": post_id, "reply_to_id": parent, "post_text": f"r{post_id}"}
        return {"source_user": "b", "label": "reply", "backend_type": "twitter_like", "data": data}

    post = {"post_id": "1", "post_text": "root"}
    actions = [
        {"source_user": "a", "label": "post", "backend_type": "twitter_like", "data": post},
        reply("2", "1"),
        reply("1", "2"),  # names the root's id: a cycle
        reply("3", "3"),  # names itself
    ]
    html = ContentFeedPanel().build(load_run(_run(tmp_path, actions=actions)), {}).html
    assert html.count("r2") == 1


def test_probe_panels_parse_numeric_probes_logged_as_strings(tmp_path: Path) -> None:
    run_dir = _run(
        tmp_path,
        probes=[_probe_row("rating", "7", 1), _probe_row("rating", "9", 1, "b")],
    )
    config = {
        "eval": {
            "probes": {
                "probes": {"r": {"probe_name": "rating", "probe_type": "NumericRatingProbe"}}
            }
        }
    }
    (run_dir / "effective_config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    artifact = load_run(run_dir)

    trend = ProbeTrendsPanel().build(artifact, {}).figure["data"][0]
    assert trend["y"] == [8.0]
    violin = ProbeDistributionPanel().build(artifact, {"probe": "rating"}).figure["data"][0]
    assert violin["type"] == "violin"
    assert violin["y"] == [7.0, 9.0]


def test_probe_distribution_normalizes_binary_answers(tmp_path: Path) -> None:
    run_dir = _run(
        tmp_path, probes=[_probe_row("vote", "Yes!", 1), _probe_row("vote", "no", 1, "b")]
    )
    config = {
        "eval": {"probes": {"probes": {"v": {"probe_name": "vote", "probe_type": "BinaryProbe"}}}}
    }
    (run_dir / "effective_config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    bars = ProbeDistributionPanel().build(load_run(run_dir), {"probe": "vote"}).figure["data"][0]
    assert dict(zip(bars["x"], bars["y"], strict=True)) == {"Yes": 1, "No": 1}


def test_condition_comparison_draws_replicate_error_bars(tmp_path: Path) -> None:
    organized = tmp_path / "generated" / "organized"
    organized.mkdir(parents=True)
    stats = {"n": 3, "mean": 2.0, "ci95_low": 1.0, "ci95_high": 3.5, "n_missing": 0}
    summary = {
        "metrics_by_condition": {"h": {"c": {"m": 2.0}}},
        "metrics_stats_by_condition": {"h": {"c": {"m": stats}}},
    }
    (organized / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    [trace] = ConditionComparisonPanel().build(load_study(tmp_path), {}).figure["data"]
    assert trace["y"] == [2.0]
    assert trace["error_y"]["array"] == [1.5]
    assert trace["error_y"]["arrayminus"] == [1.0]


def test_exploration_cache_refreshes_as_a_live_run_grows(tmp_path: Path) -> None:
    row = {"source_user": "a", "label": "post", "episode": 0, "data": {}}
    run_dir = _run(tmp_path, status="running")  # provisional manifest: no streams listed yet
    before = query_series(load_run(run_dir), ExplorationQuery())
    _jsonl(run_dir / "action_events.jsonl", [row])
    after = query_series(load_run(run_dir), ExplorationQuery())
    assert before["series"] == []
    assert after["series"][0]["values"] == [1]
