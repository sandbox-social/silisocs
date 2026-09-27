"""Probe-response scoring for the detailed probe evaluators.

Reads the run's probe configuration (declared types, choice sets, carry-forward),
buckets each probe response by its registered analysis kind
(:func:`~silisocs.evaluations.probes.types.probe_analysis_kind`), and folds the
responses into per-type/label/episode/agent counters plus the flat ``aggregated``
block study summaries compare. Answers are normalized by
:mod:`silisocs.evaluations.normalize`, the same code probe parsing and Studio use.
"""

from __future__ import annotations

import importlib
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from silisocs.evaluations.normalize import metric_slugs, safe_int
from silisocs.evaluations.probes.types import probe_analysis_kind
from silisocs.runtime.text import normalize_binary, parse_number

TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z'-]{2,}")
_CHOICE_WORD_THRESHOLD = 4
#: probe_mode stamped on rows synthesized by ``hold_last_response`` carry-forward.
IMPUTED_MODE = "carry_forward_imputed"

#: ``probe_*`` evaluator mode -> the probe type it is restricted to.
PROBE_FILTER_BY_MODE = {
    "probe_metrics": None,
    "probe_binary": "BinaryProbe",
    "probe_numeric": "NumericRatingProbe",
    "probe_choice": "ChoiceProbe",
    "probe_freetext": "FreeTextProbe",
}


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _probes_config(run_dir: Path) -> dict[str, Any]:
    """The run's ``eval.probes`` block from ``effective_config.yaml`` (``{}`` if absent)."""
    cfg_path = run_dir / "effective_config.yaml"
    if not cfg_path.is_file():
        return {}
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    evaluations = (
        cfg.get("eval", cfg.get("evals", cfg.get("evaluations"))) if isinstance(cfg, dict) else {}
    )
    probes = evaluations.get("probes") if isinstance(evaluations, dict) else None
    return probes if isinstance(probes, dict) else {}


def _probe_items(probes: dict[str, Any]) -> list[dict[str, Any]]:
    raw = probes.get("probes", {})
    items = list(raw.values()) if isinstance(raw, dict) else raw if isinstance(raw, list) else []
    return [item for item in items if isinstance(item, dict)]


def _item_names(item: dict[str, Any]) -> list[str]:
    """The labels a probe's events may carry: its ``probe_name`` and ``probe_data.name``."""
    probe_data = _mapping(item.get("probe_data"))
    return [str(name) for name in (item.get("probe_name"), probe_data.get("name")) if name]


def load_probe_type_map(run_dir: Path) -> dict[str, str]:
    """Load a mapping of probe label to probe type from the run's config.

    Also imports the run's ``probe_lib_module`` so custom probe classes register
    their ``analysis_kind`` in THIS process — evaluators run in the study/Studio
    process, not the runner that loaded ``plugins:``. A configured module that
    cannot be imported raises: scoring would otherwise silently switch to
    heuristic inference and report different numbers.
    """
    probes = _probes_config(run_dir)
    probe_lib_module = str(probes.get("probe_lib_module") or "").strip()
    if probe_lib_module:
        # NOT best-effort: without this module's registrations every probe silently
        # falls back to heuristic type inference, which scores DIFFERENT numbers
        # with no trace in the output. The runtime side raises here too.
        try:
            importlib.import_module(probe_lib_module)
        except Exception as exc:
            raise ImportError(
                f"Could not import the run's probe_lib_module {probe_lib_module!r} "
                f"({exc}). Evaluators need it to score probes by their declared type, "
                "and they commonly run in a DIFFERENT process and working directory "
                "than the run that produced "
                f"{run_dir} — a scenario-local module that imported fine for the "
                "runner is often not on this process's sys.path.\n"
                "Fix it by making the module importable from wherever evaluation runs: "
                "install it (`uv pip install -e <its package>`), put its parent "
                "directory on PYTHONPATH, or invoke the evaluator from the directory "
                "the runner used. Listing it under the run's top-level `plugins:` only "
                "imports it inside the runner, so it does not by itself make the module "
                "importable here."
            ) from exc

    return {
        name: str(item.get("probe_type") or "Unknown")
        for item in _probe_items(probes)
        for name in _item_names(item)
    }


def load_probe_choices(run_dir: Path) -> dict[str, list[str]]:
    """Each choice probe's declared answer set, by label (the shares' zero-fill vocabulary)."""
    out: dict[str, list[str]] = {}
    for item in _probe_items(_probes_config(run_dir)):
        probe_data = _mapping(item.get("probe_data"))
        choices = [str(choice) for choice in probe_data.get("choices") or []]
        for name in _item_names(item):
            if choices:
                out[name] = choices
    return out


def load_hold_last_response(run_dir: Path) -> bool:
    """Return whether probe deployment has hold_last_response enabled in config."""
    deployment = _probes_config(run_dir).get("deployment")
    return isinstance(deployment, dict) and bool(deployment.get("hold_last_response", False))


def _has_probe_response(row: dict[str, Any]) -> bool:
    """Return whether a probe row carries a non-empty response."""
    data = _mapping(row.get("data"))
    response = data.get("probe_return")
    return response is not None and str(response).strip() != ""


def apply_carry_forward_probe_rows(probe_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Impute missing-episode probe rows by carrying forward the last response.

    Imputed rows carry ``probe_mode: carry_forward_imputed`` and are counted as
    ``responses_imputed``, never as observed responses.
    """
    if not probe_rows:
        return probe_rows

    episodes = sorted({safe_int(row.get("episode")) for row in probe_rows})
    by_key_episode: dict[tuple[str, str], dict[int, dict[str, Any]]] = defaultdict(dict)
    for row in probe_rows:
        key = (str(row.get("source_user", "")).strip(), str(row.get("label", "")).strip())
        by_key_episode[key][safe_int(row.get("episode"))] = row

    out = list(probe_rows)
    synthetic_index = -1
    for (source_user, label), episode_map in by_key_episode.items():
        last_response: Any = None
        for episode in episodes:
            existing = episode_map.get(episode)
            if existing is not None:
                if _has_probe_response(existing):
                    last_response = existing["data"]["probe_return"]
                continue
            if last_response is None:
                continue
            out.append(
                {
                    "source_user": source_user,
                    "label": label,
                    "data": {"probe_return": last_response, "probe_mode": IMPUTED_MODE},
                    "episode": episode,
                    "event_type": "probe",
                    "event_index": synthetic_index,
                }
            )
            synthetic_index -= 1

    out.sort(key=lambda row: (safe_int(row.get("episode")), safe_int(row.get("event_index"))))
    return out


def infer_probe_type(response: Any) -> str:
    """Infer the probe type (binary/numeric/choice/freetext) from a response."""
    if normalize_binary(response) is not None:
        return "BinaryProbe"
    if parse_number(response) is not None:
        return "NumericRatingProbe"
    text = str(response or "").strip()
    if not text:
        return "Unknown"
    if len(text.split()) <= _CHOICE_WORD_THRESHOLD:
        return "ChoiceProbe"
    return "FreeTextProbe"


def probe_kind(label: str, response: Any, type_map: dict[str, str]) -> str | None:
    """The analysis kind a response is scored as: its label's declared type, else inferred."""
    return probe_analysis_kind(type_map.get(label) or infer_probe_type(response))


def _probe_rows(events: list[dict[str, Any]], run_dir: Path) -> list[dict[str, Any]]:
    rows = [row for row in events if str(row.get("event_type", "")).lower() == "probe"]
    return apply_carry_forward_probe_rows(rows) if load_hold_last_response(run_dir) else rows


def extract_probe_records(
    events: list[dict[str, Any]],
    run_dir: Path,
    probe_type_filter: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Extract probe responses grouped into choice, numeric, and freetext records.

    Scoring is registry-driven (``ProbeBase.analysis_kind``). Binary answers are
    normalized to Yes/No; choice answers are kept verbatim, as the metrics do.
    """
    type_map = load_probe_type_map(run_dir)
    records: dict[str, list[dict[str, Any]]] = {"choice": [], "numeric": [], "freetext": []}

    for row in _probe_rows(events, run_dir):
        if not _has_probe_response(row):
            continue
        label = str(row.get("label", "")).strip() or "unknown"
        episode = safe_int(row.get("episode"))
        response = row["data"]["probe_return"]
        probe_type = type_map.get(label) or infer_probe_type(response)
        if probe_type_filter is not None and probe_type != probe_type_filter:
            continue

        kind = probe_analysis_kind(probe_type)
        if kind == "binary":
            choice = normalize_binary(response) or "Other"
            records["choice"].append({"label": label, "episode": episode, "choice": choice})
        elif kind == "choice":
            choice = str(response).strip()
            records["choice"].append({"label": label, "episode": episode, "choice": choice})
        elif kind == "numeric":
            numeric = parse_number(response)
            if numeric is not None:
                records["numeric"].append({"label": label, "episode": episode, "value": numeric})
        elif kind == "freetext":
            text = str(response)
            records["freetext"].append(
                {"label": label, "episode": episode, "text": text, "word_count": len(text.split())}
            )
    return records


def summary_stats(values: list[float]) -> dict[str, Any]:
    """Return count/min/max/mean/median/stdev summary stats for the values."""
    if not values:
        return {"count": 0, "min": None, "max": None, "mean": None, "median": None, "stdev": None}
    return {
        "count": len(values),
        "min": min(values),
        "max": max(values),
        "mean": statistics.fmean(values),
        "median": statistics.median(values),
        "stdev": statistics.stdev(values) if len(values) > 1 else 0.0,
    }


@dataclass
class ProbeAccumulation:
    """Counters accumulated over one filtered pass of probe rows."""

    per_type: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    per_label_counts: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    per_label_modes: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    per_episode_counts: dict[int, int] = field(default_factory=lambda: defaultdict(int))
    per_agent_counts: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    per_agent_episode_counts: dict[str, dict[int, int]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(int))
    )
    numeric_values: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    free_text_lengths: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    free_text_word_counts: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    free_text_tokens: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    choice_values: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    binary_values: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    kept_rows: int = 0
    dropped_rows: int = 0


def _accumulate_typed_response(
    acc: ProbeAccumulation, probe_type: str, label: str, response: Any
) -> None:
    """Accumulate one present probe response into the per-type/per-label stats."""
    kind = probe_analysis_kind(probe_type)
    if kind == "binary":
        key = normalize_binary(response) or "Other"
        acc.per_type[probe_type][f"answer_{key}"] += 1
        acc.binary_values[label][key] += 1
    elif kind == "numeric":
        num = parse_number(response)
        if num is not None:
            acc.numeric_values[label].append(num)
            acc.per_type[probe_type]["numeric_values_parsed"] += 1
        else:
            acc.per_type[probe_type]["numeric_values_unparsed"] += 1
    elif kind == "choice":
        acc.choice_values[label][str(response).strip() or "<empty>"] += 1
    elif kind == "freetext":
        text = str(response)
        acc.free_text_lengths[label].append(float(len(text)))
        acc.free_text_word_counts[label].append(float(len(text.split())))
        for token in TOKEN_RE.findall(text.lower()):
            acc.free_text_tokens[label][token] += 1


def accumulate_probe_rows(
    probe_rows: list[dict[str, Any]],
    type_map: dict[str, str],
    probe_type_filter: str | None,
) -> ProbeAccumulation:
    """Fold probe rows into per-type/label/episode/agent counters (one pass)."""
    acc = ProbeAccumulation()
    for row in probe_rows:
        label = str(row.get("label", "")).strip() or "unknown"
        episode = safe_int(row.get("episode"))
        agent = str(row.get("source_user", "")).strip() or "unknown"
        data = _mapping(row.get("data"))
        response = data.get("probe_return")
        has_response = _has_probe_response(row)
        probe_mode = str(data.get("probe_mode", "")).strip() or "unknown"

        probe_type = type_map.get(label) or infer_probe_type(response)
        if probe_type_filter is not None and probe_type != probe_type_filter:
            acc.dropped_rows += 1
            continue

        acc.kept_rows += 1
        if not has_response:
            outcome = "responses_missing"
        elif probe_mode == IMPUTED_MODE:
            outcome = "responses_imputed"
        else:
            outcome = "responses_present"
        acc.per_type[probe_type]["total_events"] += 1
        acc.per_type[probe_type][outcome] += 1
        acc.per_label_counts[label]["total_events"] += 1
        acc.per_label_counts[label][outcome] += 1
        acc.per_label_modes[label][probe_mode] += 1
        acc.per_episode_counts[episode] += 1
        acc.per_agent_counts[agent] += 1
        acc.per_agent_episode_counts[agent][episode] += 1

        if has_response:
            _accumulate_typed_response(acc, probe_type, label, response)
    return acc


def _build_per_label_probe_output(
    acc: ProbeAccumulation, type_map: dict[str, str]
) -> dict[str, Any]:
    """Build the per-label probe summary (counts, stats, and token frequencies)."""
    per_label_out: dict[str, Any] = {}
    for label, counts in sorted(acc.per_label_counts.items()):
        entry: dict[str, Any] = {
            "probe_type": type_map.get(label) or "inferred",
            "total_events": int(counts.get("total_events", 0)),
            "responses_present": int(counts.get("responses_present", 0)),
            "responses_imputed": int(counts.get("responses_imputed", 0)),
            "responses_missing": int(counts.get("responses_missing", 0)),
            "probe_mode_counts": dict(acc.per_label_modes[label]),
        }
        if acc.numeric_values.get(label):
            entry["numeric_response_stats"] = summary_stats(acc.numeric_values[label])
        if acc.choice_values.get(label):
            entry["choice_value_counts"] = dict(acc.choice_values[label])
        if acc.free_text_lengths.get(label):
            entry["free_text_char_len_stats"] = summary_stats(acc.free_text_lengths[label])
            entry["free_text_word_count_stats"] = summary_stats(acc.free_text_word_counts[label])
            entry["free_text_top_tokens"] = dict(acc.free_text_tokens[label].most_common(30))
        per_label_out[label] = entry
    return per_label_out


def _response_count_metrics(acc: ProbeAccumulation) -> dict[str, float]:
    """Observed / imputed / missing response totals and the observed response rate."""

    def total(outcome: str) -> int:
        return sum(int(counts.get(outcome, 0)) for counts in acc.per_label_counts.values())

    present, imputed, missing = (
        total("responses_present"),
        total("responses_imputed"),
        total("responses_missing"),
    )
    metrics: dict[str, float] = {
        "total_probe_events": float(acc.kept_rows),
        "probe_responses_present": float(present),
        "probe_responses_imputed": float(imputed),
        "probe_responses_missing": float(missing),
    }
    # A run with no observed probe rows has no response rate: missing, not 0.
    if present + missing:
        metrics["probe_response_rate"] = present / (present + missing)
    return metrics


def _answer_share_metrics(
    acc: ProbeAccumulation, slug: dict[str, str], choices: dict[str, list[str]]
) -> dict[str, float]:
    """Binary/choice answer shares over the full answer vocabulary (unseen answers read 0)."""
    metrics: dict[str, float] = {}
    binary_vocabulary = {label: ["Yes", "No"] for label in acc.binary_values}
    for source, vocabulary in (
        (acc.binary_values, binary_vocabulary),
        (acc.choice_values, choices),
    ):
        for label, counter in source.items():
            answered = sum(counter.values())
            if not answered:
                continue
            answers = metric_slugs([*vocabulary.get(label, []), *counter])
            for value, answer_slug in answers.items():
                share = counter.get(value, 0) / answered
                metrics[f"probe_{slug[label]}_share_{answer_slug}"] = share
    return metrics


def aggregated_probe_metrics(
    acc: ProbeAccumulation, choices: dict[str, list[str]] | None = None
) -> dict[str, float]:
    """Flatten probe answers into the study-comparable ``aggregated`` block.

    Flat numeric keys only, because the study layer averages ``aggregated`` across
    replicate seeds. Per label: numeric mean, binary/choice answer SHARES over the
    full answer vocabulary (Yes/No, or the declared ``choices``) so an answer
    nobody gave reads 0 rather than missing, and free-text mean word count.
    Observed and carry-forward-imputed responses are counted separately; the
    response rate covers observed rows only.
    """
    aggregated = _response_count_metrics(acc)

    slug = metric_slugs(acc.per_label_counts)
    for label, values in acc.numeric_values.items():
        if values:
            aggregated[f"probe_{slug[label]}_mean"] = statistics.fmean(values)
            aggregated[f"probe_{slug[label]}_n"] = float(len(values))

    aggregated.update(_answer_share_metrics(acc, slug, choices or {}))

    for label, counts in acc.free_text_word_counts.items():
        if counts:
            aggregated[f"probe_{slug[label]}_word_count_mean"] = statistics.fmean(counts)

    return aggregated


def build_probe_metrics_with_context(
    events: list[dict[str, Any]],
    run_dir: Path,
    probe_type_filter: str | None = None,
) -> dict[str, Any]:
    """Build probe metrics per type, label, episode, and agent from run context."""
    probe_rows_raw = [row for row in events if str(row.get("event_type", "")).lower() == "probe"]
    hold_last_response = load_hold_last_response(run_dir)
    probe_rows = _probe_rows(events, run_dir)
    type_map = load_probe_type_map(run_dir)
    acc = accumulate_probe_rows(probe_rows, type_map, probe_type_filter)

    return {
        "aggregated": aggregated_probe_metrics(acc, load_probe_choices(run_dir)),
        "summary_type": "probe_metrics",
        "filter_probe_type": probe_type_filter,
        "total_events": len(events),
        "total_probe_events": len(probe_rows),
        "total_probe_events_raw": len(probe_rows_raw),
        "carry_forward_enabled": hold_last_response,
        "filtered_probe_events": acc.kept_rows,
        "filtered_out_probe_events": acc.dropped_rows,
        "probe_type_by_label": {
            label: (type_map.get(label) or "inferred") for label in sorted(acc.per_label_counts)
        },
        "per_type": {ptype: dict(counter) for ptype, counter in sorted(acc.per_type.items())},
        "per_label": _build_per_label_probe_output(acc, type_map),
        "per_episode": {str(k): int(v) for k, v in sorted(acc.per_episode_counts.items())},
        "per_agent": {k: int(v) for k, v in sorted(acc.per_agent_counts.items())},
        "per_agent_per_episode": {
            agent: {str(ep): int(cnt) for ep, cnt in sorted(ep_map.items())}
            for agent, ep_map in sorted(acc.per_agent_episode_counts.items())
        },
    }
