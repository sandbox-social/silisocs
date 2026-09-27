"""Tests for default detailed study evaluators."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

pytest.importorskip("matplotlib", reason="default evaluator plotting tests require analysis extra")

from silisocs.evaluations.default_evaluators import _build_payload
from silisocs.evaluations.plots import build_probe_plots
from silisocs.evaluations.run_artifact import iter_jsonl
from tests.evaluations._runs import index_run


def _read_jsonl(path: Path) -> list[dict]:
    """Read one JSONL file via the consolidated tolerant reader."""
    return list(iter_jsonl([path]))


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


def test_action_metrics_include_per_agent_and_episode(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    _write_jsonl(
        run_dir / "action_events.jsonl",
        [
            {
                "source_user": "Alice",
                "label": "post",
                "data": {},
                "episode": 1,
                "event_type": "action",
                "event_index": 1,
            },
            {
                "source_user": "Alice",
                "label": "like",
                "data": {},
                "episode": 1,
                "event_type": "action",
                "event_index": 2,
            },
            {
                "source_user": "Bob",
                "label": "reply",
                "data": {},
                "episode": 2,
                "event_type": "action",
                "event_index": 3,
            },
        ],
    )

    events = list(_read_jsonl(run_dir / "action_events.jsonl"))
    payload = _build_payload("action_metrics", events, run_dir)

    assert payload["total_action_events"] == 3
    assert payload["label_counts"]["post"] == 1
    assert payload["per_episode"]["1"]["total_actions"] == 2
    assert payload["per_agent"]["Alice"]["total_actions"] == 2
    assert payload["per_agent_per_episode"]["Alice"]["1"]["label_counts"]["like"] == 1


def test_probe_metrics_use_configured_probe_types(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    _write_jsonl(
        run_dir / "action_events.jsonl",
        [
            {
                "source_user": "Alice",
                "label": "vote_intent",
                "data": {"probe_return": "Yes", "probe_mode": "single_structured_lines"},
                "episode": 1,
                "event_type": "probe",
                "event_index": 1,
            },
            {
                "source_user": "Alice",
                "label": "candidate_score",
                "data": {"probe_return": "7", "probe_mode": "single_structured_lines"},
                "episode": 1,
                "event_type": "probe",
                "event_index": 2,
            },
            {
                "source_user": "Bob",
                "label": "open_comment",
                "data": {
                    "probe_return": "I care about education and local jobs.",
                    "probe_mode": "single_structured_lines",
                },
                "episode": 2,
                "event_type": "probe",
                "event_index": 3,
            },
        ],
    )

    cfg = {
        "eval": {
            "probes": {
                "probes": {
                    "vote_intent": {
                        "probe_name": "vote_intent",
                        "probe_type": "BinaryProbe",
                        "probe_data": {"name": "VoteIntent"},
                    },
                    "candidate_score": {
                        "probe_name": "candidate_score",
                        "probe_type": "NumericRatingProbe",
                        "probe_data": {"name": "CandidateScore"},
                    },
                    "open_comment": {
                        "probe_name": "open_comment",
                        "probe_type": "FreeTextProbe",
                        "probe_data": {"name": "OpenComment"},
                    },
                }
            }
        }
    }
    (run_dir / "effective_config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    index_run(run_dir)

    events = list(_read_jsonl(run_dir / "action_events.jsonl"))
    payload = _build_payload("probe_metrics", events, run_dir)

    assert payload["total_probe_events"] == 3
    assert payload["per_type"]["BinaryProbe"]["answer_Yes"] == 1
    assert payload["per_label"]["candidate_score"]["numeric_response_stats"]["count"] == 1
    assert "free_text_char_len_stats" in payload["per_label"]["open_comment"]


def test_probe_type_filtered_mode(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    _write_jsonl(
        run_dir / "action_events.jsonl",
        [
            {
                "source_user": "Alice",
                "label": "vote_intent",
                "data": {"probe_return": "Yes"},
                "episode": 1,
                "event_type": "probe",
                "event_index": 1,
            },
            {
                "source_user": "Bob",
                "label": "candidate_score",
                "data": {"probe_return": "8"},
                "episode": 1,
                "event_type": "probe",
                "event_index": 2,
            },
        ],
    )

    cfg = {
        "eval": {
            "probes": {
                "probes": {
                    "vote_intent": {
                        "probe_name": "vote_intent",
                        "probe_type": "BinaryProbe",
                        "probe_data": {"name": "VoteIntent"},
                    },
                    "candidate_score": {
                        "probe_name": "candidate_score",
                        "probe_type": "NumericRatingProbe",
                        "probe_data": {"name": "CandidateScore"},
                    },
                }
            }
        }
    }
    (run_dir / "effective_config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    index_run(run_dir)

    events = list(_read_jsonl(run_dir / "action_events.jsonl"))
    payload = _build_payload("probe_binary", events, run_dir)

    assert payload["filter_analysis_kind"] == "binary"
    assert payload["filtered_probe_events"] == 1
    assert payload["filtered_out_probe_events"] == 1


def test_probe_postprocessor_accepts_nonexistent_output_json_context(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    _write_jsonl(
        run_dir / "probe_events.jsonl",
        [
            {
                "source_user": "Alice",
                "label": "vote_choice",
                "data": {"probe_return": "Bill Fredrickson"},
                "episode": 1,
                "event_type": "probe",
                "event_index": 1,
            },
            {
                "source_user": "Bob",
                "label": "vote_choice",
                "data": {"probe_return": "Bradley Carter"},
                "episode": 1,
                "event_type": "probe",
                "event_index": 2,
            },
        ],
    )

    cfg = {
        "eval": {
            "probes": {
                "probes": {
                    "vote_choice": {
                        "probe_name": "vote_choice",
                        "probe_type": "ChoiceProbe",
                        "probe_data": {
                            "name": "VoteChoice",
                            "choices": ["Bill Fredrickson", "Bradley Carter"],
                        },
                    }
                }
            }
        }
    }
    (run_dir / "effective_config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    index_run(run_dir)

    events = list(_read_jsonl(run_dir / "probe_events.jsonl"))
    output_json = tmp_path / "eval" / "probe_metrics" / "probe_metrics_detailed.json"
    output_json.parent.mkdir(parents=True, exist_ok=True)

    # In evaluator flow, output_json does not exist yet when postprocessors execute.
    plots = build_probe_plots(
        "probe_metrics",
        events,
        run_dir,
        output_json,
        postprocessors=[
            "scenarios/election_recsys_engagement/postprocessors.py:cross_seed_case_ci"
        ],
    )

    ext = plots["extensions"]
    assert len(ext) == 1
    assert ext[0]["status"] == "success"


def test_probe_scoring_is_registry_driven_for_custom_and_structured_probes(tmp_path: Path) -> None:
    """A custom ProbeBase subclass declaring analysis_kind is scored by the
    built-in evaluators (previously only four literal class names were);
    StructuredProbe responses are no longer invisible.
    """
    from silisocs.evaluations.probes.types import ProbeBase

    class SentimentScoreProbe(ProbeBase):
        analysis_kind = "numeric"
        name = "SentimentScore"

        def form_question_for_agent(self, agent):
            return "score?"

        def parse_answer(self, raw):
            return raw

    run_dir = tmp_path / "run"
    _write_jsonl(
        run_dir / "action_events.jsonl",
        [
            {
                "source_user": "Alice",
                "label": "sentiment",
                "data": {"probe_return": "4", "probe_mode": "single_structured_lines"},
                "episode": 0,
                "event_type": "probe",
                "event_index": 1,
            },
            {
                "source_user": "Bob",
                "label": "profile",
                "data": {
                    "probe_return": '{"mood": "wary"}',
                    "probe_mode": "single_structured_lines",
                },
                "episode": 0,
                "event_type": "probe",
                "event_index": 2,
            },
        ],
    )
    # The composed config puts probes under the ``eval`` group (@package eval),
    # which is where load_probe_type_map reads them; a config written anywhere
    # else yields NO type map and every probe silently falls back to heuristic
    # inference — the failure mode this test exists to catch.
    cfg = {
        "eval": {
            "probes": {
                "probes": {
                    "sentiment": {
                        "probe_name": "sentiment",
                        "probe_type": "SentimentScoreProbe",
                        "probe_data": {"name": "Sentiment"},
                    },
                    "profile": {
                        "probe_name": "profile",
                        "probe_type": "StructuredProbe",
                        "probe_data": {"name": "Profile"},
                    },
                }
            }
        }
    }
    (run_dir / "effective_config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    index_run(run_dir)

    events = list(_read_jsonl(run_dir / "action_events.jsonl"))
    payload = _build_payload("probe_metrics", events, run_dir)

    assert payload["per_type"]["SentimentScoreProbe"]["numeric_values_parsed"] == 1
    assert payload["per_label"]["sentiment"]["numeric_response_stats"]["count"] == 1
    assert "free_text_char_len_stats" in payload["per_label"]["profile"]


def test_probe_lib_module_import_failure_raises(tmp_path: Path) -> None:
    """A configured probe library that cannot be imported is not best-effort.

    Falling back silently flipped every probe to heuristic type inference —
    different numbers, no trace in the output. The runtime side raises too.
    """
    from silisocs.evaluations.probe_scoring import load_probe_type_map

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "effective_config.yaml").write_text(
        yaml.safe_dump({"eval": {"probes": {"probe_lib_module": "definitely.not.a.module"}}}),
        encoding="utf-8",
    )

    with pytest.raises(ImportError, match="definitely.not.a.module"):
        load_probe_type_map(index_run(run_dir))


def test_probe_lib_module_import_error_names_the_process_boundary(tmp_path: Path) -> None:
    """The raise must say WHY it usually fires and what to do about it.

    Evaluators commonly run in a different process and working directory than the
    runner, where a scenario-local module is simply not on ``sys.path`` — so the
    message points at that, not just at the missing name.
    """
    from silisocs.evaluations.probe_scoring import load_probe_type_map

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "effective_config.yaml").write_text(
        yaml.safe_dump({"eval": {"probes": {"probe_lib_module": "scenario_local.probes"}}}),
        encoding="utf-8",
    )

    with pytest.raises(ImportError) as excinfo:
        load_probe_type_map(index_run(run_dir))

    message = str(excinfo.value)
    assert "sys.path" in message
    assert "PYTHONPATH" in message
    assert "working directory" in message
    assert "plugins:" in message  # says why the runner-side mechanism does not help
    assert str(run_dir) in message
