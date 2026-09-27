"""Probe rows carry their probe's declaration; scoring reads it from the row.

Covers: rows stamped with ``probe_class`` / ``analysis_kind`` / ``choices`` (3.5a);
kind-based evaluator filters, the one per-kind handler table, and generated
presets (3.5b); one probe-config reader + ``build_probe`` with ``class_path`` and a
qualified-name class registry (4.10); and one scoring definition shared by
``activity_summary --mode probes`` and ``ProbeTrendsPanel`` (4.10).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from silisocs.analysis.panels.core import ProbeTrendsPanel
from silisocs.evaluations.activity_summary import _summarize_probes
from silisocs.evaluations.plots import _BUCKET_PLOTTERS
from silisocs.evaluations.probe_scoring import (
    _KIND_HANDLERS,
    IMPUTED_MODE,
    PROBE_FILTER_BY_MODE,
    RECORD_BUCKETS,
    apply_carry_forward_probe_rows,
    build_probe_metrics_with_context,
    extract_probe_records,
)
from silisocs.evaluations.probes.agent_speech import deploy_probes_to_agent
from silisocs.evaluations.probes.deployment import ProbeDeploymentOrchestrator
from silisocs.evaluations.probes.types import (
    PROBE_ANALYSIS_KINDS,
    BinaryProbe,
    ChoiceProbe,
    ProbeBase,
    ProbeConfig,
    build_probe,
    iter_probe_configs,
    probe_class_path,
    registered_probe_class,
)
from silisocs.evaluations.run_artifact import load_run
from silisocs.studies.evaluation_presets import BUILTIN_EVAL_PRESETS


class YesNoPoll(BinaryProbe):
    """A custom binary probe: scored as binary because it declares so, not by name."""


class PlainBinaryPoll(ProbeBase):
    """A custom probe that is not a BinaryProbe subclass but declares binary scoring."""

    analysis_kind = "binary"
    name = "Poll"

    def __init__(self, probe_data: dict[str, Any] | None = None) -> None:
        self.name = (probe_data or {}).get("name", "Poll")

    def form_question_for_agent(self, agent: Any) -> str:
        return "yes or no?"

    def parse_answer(self, raw: str) -> str | None:
        return raw


class DuckProbe:
    """A duck-typed probe (no ProbeBase), as a probe_lib_module may define."""

    name = "Duck"

    def form_question_for_agent(self, agent: Any) -> str:
        return "quack?"

    def submit_with_raw_response(self, raw: str) -> dict[str, Any]:
        return {"probe_type": self.name, "raw_response": raw, "probe_return": raw}

    def submit(self, agent: Any) -> dict[str, Any]:
        raise RuntimeError("down")


class _Agent:
    name = "alice"

    def __init__(self, response: str) -> None:
        self._response = response

    def act(self, action_spec: Any) -> str:
        return self._response


class _Logger:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.episode_idx = 0

    def log(self, rows: list[dict[str, Any]]) -> None:
        self.rows.extend(rows)


def _row(label: str, value: Any, episode: int = 1, agent: str = "alice", **data: Any) -> dict:
    return {
        "event_type": "probe",
        "label": label,
        "episode": episode,
        "source_user": agent,
        "anchor": "pre_step",
        "data": {"probe_return": value, "probe_mode": "single_structured_lines", **data},
    }


def _stamped(probe: Any) -> dict[str, Any]:
    from silisocs.evaluations.probes.types import probe_row_fields

    return probe_row_fields(probe)


# --- 3.5a: rows carry the probe's declaration ---------------------------------


def test_every_probe_row_is_stamped_with_its_probe_declaration() -> None:
    choice = ChoiceProbe({"name": "pick", "choices": ["A", "B"]})
    logger = _Logger()
    deploy_probes_to_agent(_Agent("Q0: yes\nQ1: A"), [YesNoPoll({"name": "poll"}), choice], logger)
    poll_row, pick_row = logger.rows
    assert poll_row["data"]["probe_class"] == probe_class_path(YesNoPoll)
    assert poll_row["data"]["analysis_kind"] == "binary"
    assert "choices" not in poll_row["data"]
    assert pick_row["data"]["probe_class"] == "silisocs.evaluations.probes.types.ChoiceProbe"
    assert pick_row["data"]["analysis_kind"] == "choice"
    assert pick_row["data"]["choices"] == ["A", "B"]


def test_failed_and_duck_typed_probe_rows_are_stamped_too() -> None:
    logger = _Logger()
    # Unparseable questionnaire -> single-probe fallback -> DuckProbe.submit raises.
    deploy_probes_to_agent(_Agent(""), [DuckProbe()], logger)
    [row] = logger.rows
    assert row["data"]["probe_return"] is None
    assert row["data"]["probe_class"] == probe_class_path(DuckProbe)
    assert row["data"]["analysis_kind"] is None  # declares nothing: unscored


def test_stamped_rows_are_scored_without_reading_the_run_config(tmp_path: Path) -> None:
    # The config names an unimportable probe_lib_module; stamped rows never need it.
    (tmp_path / "effective_config.yaml").write_text(
        yaml.safe_dump({"eval": {"probes": {"probe_lib_module": "definitely.not.a.module"}}}),
        encoding="utf-8",
    )
    choice = ChoiceProbe({"choices": ["A", "B"]})
    events = [_row("pick", "A", **_stamped(choice)), _row("score", "7", analysis_kind="numeric")]
    payload = build_probe_metrics_with_context(events, tmp_path)
    assert payload["aggregated"]["probe_pick_share_a"] == 1.0
    assert payload["aggregated"]["probe_pick_share_b"] == 0.0  # vocabulary from the row
    assert payload["aggregated"]["probe_score_mean"] == 7.0
    assert payload["probe_type_by_label"] == {"pick": "ChoiceProbe", "score": "unknown"}


def test_unstamped_rows_of_older_runs_fall_back_to_the_config(tmp_path: Path) -> None:
    (tmp_path / "effective_config.yaml").write_text(
        yaml.safe_dump(
            {"eval": {"probes": {"probes": {"p": {"probe_name": "p", "probe_type": "YesNoPoll"}}}}}
        ),
        encoding="utf-8",
    )
    payload = build_probe_metrics_with_context([_row("p", "Yes")], tmp_path, "binary")
    assert payload["filtered_probe_events"] == 1
    assert payload["per_type"]["YesNoPoll"]["answer_Yes"] == 1


def test_carry_forward_keeps_the_typing_fields() -> None:
    rows = [_row("p", "Yes", episode=1, **_stamped(YesNoPoll())), _row("q", "x", episode=2)]
    [row] = [r for r in apply_carry_forward_probe_rows(rows) if r.get("event_index", 0) < 0]
    assert row["label"] == "p"
    assert row["data"]["probe_mode"] == IMPUTED_MODE
    assert row["data"]["analysis_kind"] == "binary"


def test_a_row_with_an_unknown_analysis_kind_fails_loudly(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="analysis_kind 'vibes'"):
        build_probe_metrics_with_context([_row("p", "x", analysis_kind="vibes")], tmp_path)


# --- 3.5b: filters and handlers are per kind -----------------------------------


def test_probe_binary_keeps_custom_probes_that_declare_binary(tmp_path: Path) -> None:
    events = [
        _row("poll", "Yes", **_stamped(PlainBinaryPoll())),
        _row("sub", "no", **_stamped(YesNoPoll())),
        _row("rating", "4", analysis_kind="numeric"),
    ]
    payload = build_probe_metrics_with_context(
        events, tmp_path, PROBE_FILTER_BY_MODE["probe_binary"]
    )
    assert payload["filtered_probe_events"] == 2
    assert payload["filtered_out_probe_events"] == 1
    assert payload["aggregated"]["probe_poll_share_yes"] == 1.0
    records = extract_probe_records(events, tmp_path, "binary")
    assert [r["choice"] for r in records["choice"]] == ["Yes", "No"]
    assert records["numeric"] == []


def test_modes_presets_and_plotters_are_generated_from_the_kinds() -> None:
    assert set(PROBE_FILTER_BY_MODE) == {"probe_metrics"} | {
        f"probe_{kind}" for kind in PROBE_ANALYSIS_KINDS
    }
    assert set(_KIND_HANDLERS) == set(PROBE_ANALYSIS_KINDS)
    assert set(_BUCKET_PLOTTERS) == set(RECORD_BUCKETS)
    for mode in PROBE_FILTER_BY_MODE:
        preset = BUILTIN_EVAL_PRESETS[f"builtin.{mode}_detailed"]
        assert preset["command"][-2:] == ["--mode", mode]
        assert preset["output_subpath"] == f"{mode}_detailed.json"
    # Existing preset names are unchanged.
    assert "builtin.probe_freetext_detailed" in BUILTIN_EVAL_PRESETS
    assert "builtin.action_metrics_detailed" in BUILTIN_EVAL_PRESETS


def test_an_unknown_kind_filter_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unknown probe analysis kind"):
        build_probe_metrics_with_context([], tmp_path, "BinaryProbe")


# --- 4.10: one config reader, build_probe, class_path, qualified registry ------


def test_iter_probe_configs_reads_mappings_and_lists() -> None:
    entry = {"probe_type": "BinaryProbe", "probe_data": {"name": "B"}}
    assert [c.label for c in iter_probe_configs({"probes": {"x": entry}})] == ["B"]
    configs = list(iter_probe_configs({"probes": [entry, "junk", {"probe_name": "n"}]}))
    assert [c.label for c in configs] == ["B", "n"]
    assert list(iter_probe_configs({})) == []


def test_build_probe_accepts_a_class_path_which_wins_over_probe_type() -> None:
    config = ProbeConfig(
        probe_type="BinaryProbe",
        class_path=f"{__name__}.YesNoPoll",
        probe_data={"name": "poll"},
        probe_name="poll_label",
        deployment=None,
    )
    probe = build_probe(config, None)
    assert type(probe) is YesNoPoll
    assert getattr(probe, "probe_name", None) == "poll_label"
    with pytest.raises(ValueError, match="probe_type` or a `class_path"):
        build_probe(ProbeConfig(None, None, {}, "x", None), None)


def test_orchestrator_builds_class_path_probes() -> None:
    cfg = {"probes": {"p": {"class_path": f"{__name__}.YesNoPoll", "probe_data": {"name": "p"}}}}
    [entry] = ProbeDeploymentOrchestrator(cfg, _Logger())._resolve_entries()
    assert type(entry.probe) is YesNoPoll


def test_registry_is_keyed_by_qualified_name_and_bare_names_must_be_unique() -> None:
    def define() -> type[ProbeBase]:
        class ClashProbe(PlainBinaryPoll):
            pass

        return ClashProbe

    def define_again() -> type[ProbeBase]:
        class ClashProbe(PlainBinaryPoll):
            pass

        return ClashProbe

    first, second = define(), define_again()
    assert registered_probe_class(probe_class_path(first)) is first
    assert registered_probe_class(probe_class_path(second)) is second
    with pytest.raises(ValueError, match="ambiguous"):
        registered_probe_class("ClashProbe")
    assert registered_probe_class(f"{__name__}.YesNoPoll") is YesNoPoll
    assert registered_probe_class("YesNoPoll") is YesNoPoll


# --- 4.10: one scoring definition for the summary and the panel ----------------


def test_probe_summary_counts_only_non_empty_answers_like_the_evaluators() -> None:
    rows = [_row("p", "Yes"), _row("p", None), _row("p", "  ")]
    assert _summarize_probes(rows)["responses_present"] == 1


def _run_with_probes(run_dir: Path, rows: list[dict[str, Any]], hold: bool) -> Path:
    run_dir.mkdir(parents=True)
    (run_dir / "probe_events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    manifest = {"status": "success", "artifacts": {"probe_events": ["probe_events.jsonl"]}}
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    config = {"eval": {"probes": {"deployment": {"hold_last_response": hold}}}}
    (run_dir / "effective_config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    return run_dir


@pytest.mark.parametrize(("hold", "episode_two_mean"), [(True, 7.0), (False, 5.0)])
def test_probe_trends_panel_applies_carry_forward_like_the_evaluators(
    tmp_path: Path, hold: bool, episode_two_mean: float
) -> None:
    numeric = {"analysis_kind": "numeric"}
    rows = [
        _row("rating", "7", episode=1, agent="a", **numeric),
        _row("rating", "9", episode=1, agent="b", **numeric),
        _row("rating", "5", episode=2, agent="a", **numeric),  # b skipped episode 2
    ]
    artifact = load_run(_run_with_probes(tmp_path / "run", rows, hold))
    [trace] = ProbeTrendsPanel().build(artifact, {}).figure["data"]
    assert dict(zip(trace["x"], trace["y"], strict=True)) == {1: 8.0, 2: episode_two_mean}


# --- review fixes: config-path typing of unstamped rows -------------------------


def test_unconfigured_unstamped_rows_keep_the_inferred_class_names(tmp_path: Path) -> None:
    """Regression: per_type keys an inferred row by the built-in class of its kind
    (the pre-stamping output), while probe_type_by_label still says "inferred".
    """
    rows = [_row("mystery", "yes"), _row("mystery", "7", episode=2), _row("blank", None)]
    payload = build_probe_metrics_with_context(rows, tmp_path, None)
    assert set(payload["per_type"]) == {"BinaryProbe", "NumericRatingProbe", "Unknown"}
    assert payload["probe_type_by_label"] == {"blank": "inferred", "mystery": "inferred"}


def test_scoring_resolves_a_shared_bare_name_when_the_kinds_agree() -> None:
    from silisocs.evaluations.probes.types import probe_analysis_kind

    def define_one() -> type[ProbeBase]:
        class SharedNameProbe(PlainBinaryPoll):
            pass

        return SharedNameProbe

    def define_two() -> type[ProbeBase]:
        class SharedNameProbe(PlainBinaryPoll):
            pass

        return SharedNameProbe

    define_one(), define_two()
    assert probe_analysis_kind("SharedNameProbe") == "binary"
    with pytest.raises(ValueError, match="ambiguous"):
        registered_probe_class("SharedNameProbe")  # building a probe still needs one class

    def define_binary() -> type[ProbeBase]:
        class SplitKindProbe(PlainBinaryPoll):
            pass

        return SplitKindProbe

    def define_numeric() -> type[ProbeBase]:
        class SplitKindProbe(PlainBinaryPoll):
            analysis_kind = "numeric"

        return SplitKindProbe

    define_binary(), define_numeric()
    with pytest.raises(ValueError, match="different analysis kinds"):
        probe_analysis_kind("SplitKindProbe")


def _class_path_config(tmp_path: Path, class_path: str) -> None:
    (tmp_path / "effective_config.yaml").write_text(
        yaml.safe_dump(
            {"eval": {"probes": {"probes": {"p": {"probe_name": "p", "class_path": class_path}}}}}
        ),
        encoding="utf-8",
    )


def test_unstamped_rows_import_their_class_path_to_find_the_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: in a fresh process a `class_path:` entry's class was never imported,
    so its unstamped rows scored as kind None and vanished from probe_binary.
    """
    module = "_review_fix_class_path_probe_mod"
    (tmp_path / f"{module}.py").write_text(
        "from silisocs.evaluations.probes.types import ProbeBase\n"
        "class FreshPoll(ProbeBase):\n"
        "    analysis_kind = 'binary'\n"
        "    name = 'FreshPoll'\n"
        "    def form_question_for_agent(self, agent):\n"
        "        return 'q'\n"
        "    def parse_answer(self, raw):\n"
        "        return raw\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    _class_path_config(tmp_path, f"{module}.FreshPoll")
    payload = build_probe_metrics_with_context([_row("p", "Yes")], tmp_path, "binary")
    assert payload["filtered_probe_events"] == 1
    assert payload["per_type"]["FreshPoll"]["answer_Yes"] == 1  # not the inferred BinaryProbe
    assert payload["probe_type_by_label"] == {"p": "FreshPoll"}


def test_an_unimportable_class_path_fails_loudly_when_scoring(tmp_path: Path) -> None:
    _class_path_config(tmp_path, "_no_such_probe_module_anywhere.Poll")
    with pytest.raises(ImportError, match="probe class_path"):
        build_probe_metrics_with_context([_row("p", "Yes")], tmp_path, None)
