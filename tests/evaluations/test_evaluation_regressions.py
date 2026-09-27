"""Regression tests for evaluations: answer normalization, metrics, and probes.

One shared answer normalizer, verbatim choice scoring, full-vocabulary aggregates
(an unused label or answer reads 0, not missing), imputed probe rows counted
apart, 0-based episode coverage, time-ordered exposure engagement, the
probe-failure health counter, and the run/study artifact layout helpers.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from silisocs.evaluations.action_metrics import build_action_metrics
from silisocs.evaluations.activity_summary import _summarize_activity
from silisocs.evaluations.exposure import exposure_action_join
from silisocs.evaluations.probe_scoring import (
    IMPUTED_MODE,
    ProbeTyping,
    accumulate_probe_rows,
    aggregated_probe_metrics,
    extract_probe_records,
)
from silisocs.evaluations.probes.agent_speech import _run_single_probes
from silisocs.evaluations.probes.types import BinaryProbe, ChoiceProbe
from silisocs.evaluations.run_artifact import RunArtifact, load_study
from silisocs.evaluations.vocabulary import HEALTH_COUNTERS
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from silisocs.runtime.text import normalize_binary, parse_number
from tests.evaluations._runs import index_run


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("Yes, I will vote", "Yes"),
        ("no.", "No"),
        ("true", "Yes"),
        ("Economy", None),
        ("None of the above", None),
        ("I don't know", None),
        ("Yesterday I voted", None),
    ],
)
def test_binary_answers_match_whole_words_not_substrings(answer: str, expected: str | None) -> None:
    assert normalize_binary(answer) == expected
    assert BinaryProbe().parse_answer(answer) == expected


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (".5", 0.5),
        ("7/10", 7.0),
        ("-2.5 points", -2.5),
        ("1e3", 1000.0),
        (True, None),
        ("n/a", None),
    ],
)
def test_parse_number_reads_the_first_real_number(answer: Any, expected: float | None) -> None:
    assert parse_number(answer) == expected


def _probe(label: str, value: Any, episode: int = 1, mode: str = "single_probe") -> dict[str, Any]:
    return {
        "event_type": "probe",
        "label": label,
        "episode": episode,
        "source_user": "alice",
        "data": {"probe_return": value, "probe_mode": mode},
    }


def _write_probe_config(run_dir: Path, probes: dict[str, Any]) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    config = {"eval": {"probes": {"probes": probes}}}
    (run_dir / "effective_config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    index_run(run_dir)


def test_choice_answers_are_recorded_verbatim_for_plots(tmp_path: Path) -> None:
    _write_probe_config(tmp_path, {"issue": {"probe_name": "issue", "probe_type": "ChoiceProbe"}})
    records = extract_probe_records([_probe("issue", "Economy")], tmp_path)
    assert records["choice"] == [{"label": "issue", "episode": 1, "choice": "Economy"}]


def test_unused_action_labels_count_zero_instead_of_missing() -> None:
    events = [{"event_type": "action", "label": "post", "source_user": "a", "episode": 0}]
    aggregated = build_action_metrics(events, action_labels=["post", "reply"])["aggregated"]
    assert aggregated["actions_post"] == 1.0
    assert aggregated["actions_reply"] == 0.0


def test_answer_shares_cover_the_full_vocabulary() -> None:
    type_map = {"vote": "BinaryProbe", "pick": "ChoiceProbe"}
    rows = [_probe("vote", "Yes"), _probe("pick", "A")]
    acc = accumulate_probe_rows(rows, ProbeTyping(type_map=type_map))
    aggregated = aggregated_probe_metrics(acc, {"pick": ["A", "B"]})
    assert aggregated["probe_vote_share_no"] == 0.0
    assert aggregated["probe_pick_share_b"] == 0.0
    assert aggregated["probe_pick_share_a"] == 1.0


def test_carry_forward_rows_are_counted_as_imputed_not_observed() -> None:
    rows = [_probe("vote", "Yes", episode=1), _probe("vote", "Yes", episode=2, mode=IMPUTED_MODE)]
    aggregated = aggregated_probe_metrics(
        accumulate_probe_rows(rows, ProbeTyping(type_map={"vote": "BinaryProbe"}))
    )
    assert aggregated["probe_responses_present"] == 1.0
    assert aggregated["probe_responses_imputed"] == 1.0
    assert aggregated["probe_response_rate"] == 1.0


def test_activity_summary_counts_step_zero() -> None:
    events = [{"source_user": "a", "label": "post", "episode": episode} for episode in (0, 1, 2)]
    assert _summarize_activity(events)["num_episodes_seen"] == 3


def test_engagement_counts_only_actions_after_the_post_was_shown(tmp_path: Path) -> None:
    tw = {"backend_type": "twitter_like"}
    exposures = [{**tw, "agent": "a", "episode": 3, "posts": [{"id": 1}, {"id": 2}]}]
    actions = [
        # Own post created at step 0, shown back at step 3: not engagement with a feed item.
        {**tw, "source_user": "a", "label": "post", "episode": 0, "data": {"post_id": "1"}},
        {**tw, "source_user": "a", "label": "like", "episode": 3, "data": {"post_id": "2"}},
    ]
    for name, rows in (("exposure_events.jsonl", exposures), ("action_events.jsonl", actions)):
        (tmp_path / name).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    (tmp_path / "run_manifest.json").write_text(
        json.dumps(
            {
                "status": "success",
                "artifacts": {
                    "action_events": ["action_events.jsonl"],
                    "exposure_events": ["exposure_events.jsonl"],
                },
            }
        ),
        encoding="utf-8",
    )
    summary = exposure_action_join(tmp_path)["a"]
    assert summary["engaged_post_ids"] == ["2"]
    assert summary["engagement_rate"] == 0.5


class _RaisingProbe(BinaryProbe):
    def submit(self, agent: Any) -> dict[str, Any]:
        raise RuntimeError("model down")


def test_probe_failures_are_counted_in_run_health() -> None:
    assert "probe_failures" in HEALTH_COUNTERS
    collector = SimMetricsCollector.reset()
    [row] = _run_single_probes(object(), [_RaisingProbe()])
    assert row["data"]["probe_return"] is None
    assert collector.counter("probe_failures") == 1


def test_run_artifact_exposes_the_declared_action_vocabulary(tmp_path: Path) -> None:
    manifest = {
        "game_masters": [
            {"name": "a", "event_semantics": {"labels": {"post": ["content.root"]}}},
            {"name": "b", "event_semantics": {"labels": {"buy": [], "post": []}}},
        ]
    }
    assert RunArtifact(tmp_path, manifest).action_labels == ["buy", "post"]


def test_progress_treats_a_working_directory_run_path_as_unknown(tmp_path: Path) -> None:
    study = {
        "study": {"name": "s", "run_defaults": {"scenario": "d", "working_directory": "sub"}},
        "hypotheses": {"h": {"conditions": {"c": {}}}},
    }
    (tmp_path / "study.yaml").write_text(yaml.safe_dump(study), encoding="utf-8")
    [row] = load_study(tmp_path).progress
    assert row["status"] == "skipped"


def test_choice_answers_match_whole_options_longest_first() -> None:
    probe = ChoiceProbe({"choices": ["Candidate A", "Candidate B", "A"]})
    assert probe.parse_answer("I pick Candidate B") == "Candidate B"  # not the shared token
    assert probe.parse_answer("candidate a") == "Candidate A"  # not also the bare "A"
    assert probe.parse_answer("Candidate A or Candidate B") is None  # names two
    assert probe.parse_answer("Cand") is None  # no substring matches
    named = ChoiceProbe({"choices": ["Bill Fredrickson", "Bradley Carter"]})
    assert named.parse_answer("Fredrickson all the way") == "Bill Fredrickson"  # distinct token


def test_one_matcher_never_reads_a_common_word_or_substring_as_a_choice() -> None:
    from silisocs.runtime.text import match_choice

    assert match_choice("unknown", ["no", "yes"]) is None  # was "no" by substring
    assert match_choice("I will not vote", ["Vote for Alice", "Abstain"]) is None
    assert match_choice("Fredrickson", ["Bill Fredrickson", "Bradley Carter"]) == "Bill Fredrickson"


def test_numeric_rating_reads_decimals_and_signs() -> None:
    from silisocs.evaluations.probes.types import NumericRatingProbe

    probe = NumericRatingProbe({"lo": -5, "hi": 10})
    assert probe.parse_answer("about 7.5") == "7.5"
    assert probe.parse_answer("-3, sadly") == "-3"


def test_colliding_metric_slugs_get_distinct_keys() -> None:
    rows = [_probe("lang", "C++"), _probe("lang", "C")]
    acc = accumulate_probe_rows(rows, ProbeTyping(type_map={"lang": "ChoiceProbe"}))
    shares = [k for k in aggregated_probe_metrics(acc) if k.startswith("probe_lang_share_")]
    assert len(shares) == 2
    events = [
        {"event_type": "action", "label": label, "source_user": "a", "episode": 0}
        for label in ("a-b", "a b")
    ]
    counts = [k for k in build_action_metrics(events)["aggregated"] if k.startswith("actions_a")]
    assert len(counts) == 2
