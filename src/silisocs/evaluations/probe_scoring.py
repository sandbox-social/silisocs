"""Probe-response scoring for the detailed probe evaluators and Studio panels.

Each probe row is typed by the declaration the deployer stamped into it
(``probe_class`` / ``analysis_kind`` / ``choices``, see
:func:`~silisocs.evaluations.probes.types.probe_row_fields`) — :class:`ProbeTyping`
— and scored by the one handler its analysis kind owns (:data:`_KIND_HANDLERS`):
plot records, per-type/label/episode/agent counters, and the flat ``aggregated``
block study summaries compare. Answers are normalized by
:mod:`silisocs.runtime.text`, the same code probe parsing uses.
"""

from __future__ import annotations

import functools
import importlib
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from silisocs.evaluations.normalize import metric_slugs, safe_int
from silisocs.evaluations.probes.types import (
    PROBE_ANALYSIS_KINDS,
    iter_probe_configs,
    probe_analysis_kind,
)
from silisocs.runtime.class_loading import load_class
from silisocs.runtime.text import normalize_binary, parse_number

TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z'-]{2,}")
_CHOICE_WORD_THRESHOLD = 4
#: probe_mode stamped on rows synthesized by ``hold_last_response`` carry-forward.
IMPUTED_MODE = "carry_forward_imputed"
#: The row fields that type a probe row; carry-forward copies them onto imputed rows.
_TYPING_FIELDS = ("probe_class", "analysis_kind", "choices")

#: ``probe_*`` evaluator mode -> the analysis kind it is restricted to (None = all).
PROBE_FILTER_BY_MODE: dict[str, str | None] = {
    "probe_metrics": None,
    **{f"probe_{kind}": kind for kind in PROBE_ANALYSIS_KINDS},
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


def load_probe_type_map(run_dir: Path) -> dict[str, str]:
    """Map each configured probe label to its configured type name (config path).

    Only rows written before probe rows were stamped with their probe's
    declaration need this (see :class:`ProbeTyping`). Also imports the run's
    ``probe_lib_module`` and every entry's ``class_path`` so custom probe classes
    register their ``analysis_kind`` in THIS process — evaluators run in the
    study/Studio process, not the runner that loaded ``plugins:``. A configured
    module or class that cannot be imported raises: scoring would otherwise
    silently switch to heuristic inference and report different numbers.
    """
    probes = _probes_config(run_dir)
    configs = list(iter_probe_configs(probes))
    # NOT best-effort: without these imports' registrations every probe silently
    # falls back to heuristic type inference, which scores DIFFERENT numbers with
    # no trace in the output. The runtime side raises here too.
    probe_lib_module = str(probes.get("probe_lib_module") or "").strip()
    if probe_lib_module:
        _import_for_scoring(
            f"probe_lib_module {probe_lib_module!r}",
            lambda: importlib.import_module(probe_lib_module),
            run_dir,
        )
    for config in configs:
        if config.class_path:
            _import_for_scoring(
                f"probe class_path {config.class_path!r}",
                functools.partial(load_class, config.class_path, what="probe class"),
                run_dir,
            )

    return {
        label: config.class_path or config.probe_type or "Unknown"
        for config in configs
        for label in config.labels
    }


def _import_for_scoring(what: str, load: Callable[[], Any], run_dir: Path) -> None:
    """Run ``load``; an import failure raises naming ``what`` and how to fix it."""
    try:
        load()
    except Exception as exc:
        raise ImportError(
            f"Could not import the run's {what} ({exc}). Evaluators need it to score "
            "probes by their declared type, and they commonly run in a DIFFERENT "
            "process and working directory than the run that produced "
            f"{run_dir} — a scenario-local module that imported fine for the "
            "runner is often not on this process's sys.path.\n"
            "Fix it by making the module importable from wherever evaluation runs: "
            "install it (`uv pip install -e <its package>`), put its parent "
            "directory on PYTHONPATH, or invoke the evaluator from the directory "
            "the runner used. Listing it under the run's top-level `plugins:` only "
            "imports it inside the runner, so it does not by itself make the module "
            "importable here."
        ) from exc


def load_probe_choices(run_dir: Path) -> dict[str, list[str]]:
    """Each choice probe's configured answer set, by label (config path; see above)."""
    out: dict[str, list[str]] = {}
    for config in iter_probe_configs(_probes_config(run_dir)):
        choices = [str(choice) for choice in config.probe_data.get("choices") or []]
        for label in config.labels:
            if choices:
                out[label] = choices
    return out


def load_hold_last_response(run_dir: Path) -> bool:
    """Return whether probe deployment has hold_last_response enabled in config."""
    deployment = _probes_config(run_dir).get("deployment")
    return isinstance(deployment, dict) and bool(deployment.get("hold_last_response", False))


def has_probe_response(row: Mapping[str, Any]) -> bool:
    """Whether a probe row carries a non-empty response (the one "answered" definition)."""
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
        last_data: dict[str, Any] | None = None
        for episode in episodes:
            existing = episode_map.get(episode)
            if existing is not None:
                if has_probe_response(existing):
                    last_data = existing["data"]
                continue
            if last_data is None:
                continue
            typing = {key: last_data[key] for key in _TYPING_FIELDS if key in last_data}
            out.append(
                {
                    "source_user": source_user,
                    "label": label,
                    "data": {
                        **typing,
                        "probe_return": last_data["probe_return"],
                        "probe_mode": IMPUTED_MODE,
                    },
                    "episode": episode,
                    "event_type": "probe",
                    "event_index": synthetic_index,
                }
            )
            synthetic_index -= 1

    out.sort(key=lambda row: (safe_int(row.get("episode")), safe_int(row.get("event_index"))))
    return out


#: ``per_type`` key of a row typed only by inference: the built-in class of its kind.
_INFERRED_TYPE_NAMES: dict[str | None, str] = {
    "binary": "BinaryProbe",
    "numeric": "NumericRatingProbe",
    "choice": "ChoiceProbe",
    "freetext": "FreeTextProbe",
    None: "Unknown",
}


def infer_probe_kind(response: Any) -> str | None:
    """Guess an analysis kind from an answer alone (untyped rows of older runs)."""
    if normalize_binary(response) is not None:
        return "binary"
    if parse_number(response) is not None:
        return "numeric"
    text = str(response or "").strip()
    if not text:
        return None
    return "choice" if len(text.split()) <= _CHOICE_WORD_THRESHOLD else "freetext"


def probe_kind(label: str, response: Any, type_map: dict[str, str]) -> str | None:
    """Config-path kind of a response: its label's configured type, else inferred.

    For callers holding only ``(label, value)``; a caller holding the row should
    use :meth:`ProbeTyping.of`, which reads the row's own declaration first.
    """
    if label in type_map:
        return probe_analysis_kind(type_map[label])
    return infer_probe_kind(response)


@dataclass(frozen=True)
class ProbeType:
    """How one probe row is scored.

    ``name`` keys ``per_type`` and ``probe_type_by_label`` (the class's bare name;
    for a row neither stamped nor configured, the built-in class its answer is
    inferred as, see :data:`_INFERRED_TYPE_NAMES`); ``kind`` picks the scoring
    handler (``None`` = unscored); ``choices`` is the answer-share vocabulary.
    ``inferred`` marks a heuristically typed row, which ``probe_type_by_label``
    reports as ``"inferred"``.
    """

    name: str
    kind: str | None
    choices: tuple[str, ...] = ()
    inferred: bool = False

    @property
    def label_type(self) -> str:
        """The row's ``probe_type_by_label`` entry."""
        return "inferred" if self.inferred else self.name


class ProbeTyping:
    """Types probe rows: from each row's stamped declaration, else the run's config.

    Rows written by the deployer carry ``probe_class`` / ``analysis_kind`` /
    ``choices``, so they are typed from the row alone — no config re-read, no
    ``probe_lib_module`` import in the evaluating process, and a custom probe is
    scored exactly by the kind it declares.

    The config path exists ONLY for rows written before rows were stamped (older
    runs): the label's configured ``probe_type`` (via ``type_map``, or the run's
    ``effective_config.yaml``) and choice sets, and for a label the config does not
    declare a heuristic guess from the answer. It is loaded lazily, on the first
    such row.
    """

    def __init__(
        self,
        run_dir: Path | None = None,
        *,
        type_map: Mapping[str, str] | None = None,
        choices: Mapping[str, list[str]] | None = None,
    ) -> None:
        self._run_dir = run_dir
        self._type_map = dict(type_map) if type_map is not None else None
        self._choices = dict(choices) if choices is not None else None

    def of(self, row: Mapping[str, Any]) -> ProbeType:
        """The row's probe type."""
        data = _mapping(row.get("data"))
        if "analysis_kind" in data:
            kind = data["analysis_kind"]
            if kind is not None and kind not in PROBE_ANALYSIS_KINDS:
                raise ValueError(
                    f"Probe row {row.get('label')!r} declares analysis_kind {kind!r}, "
                    f"not one of {PROBE_ANALYSIS_KINDS}."
                )
            name = str(data.get("probe_class") or "unknown").rsplit(".", 1)[-1]
            return ProbeType(name, kind, tuple(str(c) for c in data.get("choices") or ()))
        return self._from_config(str(row.get("label", "")).strip(), data.get("probe_return"))

    def _from_config(self, label: str, response: Any) -> ProbeType:
        # Unstamped row (a run written before probe rows carried their probe's
        # declaration): fall back to the run's config, then to inference.
        if self._type_map is None:
            self._type_map = load_probe_type_map(self._run_dir) if self._run_dir else {}
        if self._choices is None:
            self._choices = load_probe_choices(self._run_dir) if self._run_dir else {}
        choices = tuple(self._choices.get(label, ()))
        if label in self._type_map:
            configured = self._type_map[label]
            # Keyed by the bare class name, like a stamped row's ``probe_class``.
            name = configured.rsplit(".", 1)[-1]
            return ProbeType(name, probe_analysis_kind(configured), choices)
        kind = infer_probe_kind(response)
        return ProbeType(_INFERRED_TYPE_NAMES[kind], kind, choices, inferred=True)


def scored_probe_rows(events: Iterable[Mapping[str, Any]], run_dir: Path) -> list[dict[str, Any]]:
    """The run's probe rows as every scorer sees them: carry-forward applied when enabled."""
    rows = [dict(row) for row in events if str(row.get("event_type", "")).lower() == "probe"]
    return apply_carry_forward_probe_rows(rows) if load_hold_last_response(run_dir) else rows


def _check_kind(analysis_kind: str | None) -> None:
    if analysis_kind is not None and analysis_kind not in PROBE_ANALYSIS_KINDS:
        raise ValueError(
            f"Unknown probe analysis kind {analysis_kind!r}; expected one of "
            f"{PROBE_ANALYSIS_KINDS} (or None for all)."
        )


def extract_probe_records(
    events: Iterable[Mapping[str, Any]],
    run_dir: Path,
    analysis_kind: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Answered probe responses as plot records, grouped by :data:`RECORD_BUCKETS`.

    Each record is ``{label, episode, **fields}`` with the fields its kind's
    handler builds; ``analysis_kind`` restricts to one kind.
    """
    _check_kind(analysis_kind)
    typing = ProbeTyping(run_dir)
    records: dict[str, list[dict[str, Any]]] = {bucket: [] for bucket in RECORD_BUCKETS}
    for row in scored_probe_rows(events, run_dir):
        if not has_probe_response(row):
            continue
        kind = typing.of(row).kind
        if kind is None or (analysis_kind is not None and kind != analysis_kind):
            continue
        handler = _KIND_HANDLERS[kind]
        fields = handler.record(row["data"]["probe_return"])
        if fields is not None:
            label = str(row.get("label", "")).strip() or "unknown"
            records[handler.bucket].append(
                {"label": label, "episode": safe_int(row.get("episode")), **fields}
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
    #: label -> its probe type name, and -> its declared answer set (choice vocabulary).
    label_types: dict[str, str] = field(default_factory=dict)
    choices: dict[str, list[str]] = field(default_factory=dict)
    kept_rows: int = 0
    dropped_rows: int = 0


def _accumulate_binary(acc: ProbeAccumulation, type_name: str, label: str, response: Any) -> None:
    key = normalize_binary(response) or "Other"
    acc.per_type[type_name][f"answer_{key}"] += 1
    acc.binary_values[label][key] += 1


def _accumulate_numeric(acc: ProbeAccumulation, type_name: str, label: str, response: Any) -> None:
    num = parse_number(response)
    if num is not None:
        acc.numeric_values[label].append(num)
        acc.per_type[type_name]["numeric_values_parsed"] += 1
    else:
        acc.per_type[type_name]["numeric_values_unparsed"] += 1


def _accumulate_choice(acc: ProbeAccumulation, type_name: str, label: str, response: Any) -> None:
    acc.choice_values[label][str(response).strip() or "<empty>"] += 1


def _accumulate_freetext(acc: ProbeAccumulation, type_name: str, label: str, response: Any) -> None:
    text = str(response)
    acc.free_text_lengths[label].append(float(len(text)))
    acc.free_text_word_counts[label].append(float(len(text.split())))
    for token in TOKEN_RE.findall(text.lower()):
        acc.free_text_tokens[label][token] += 1


def _numeric_record(response: Any) -> dict[str, Any] | None:
    value = parse_number(response)
    return None if value is None else {"value": value}


def _freetext_record(response: Any) -> dict[str, Any]:
    text = str(response)
    return {"text": text, "word_count": len(text.split())}


@dataclass(frozen=True)
class _KindHandler:
    """Everything one analysis kind contributes to scoring.

    ``bucket``: the plot-record group its records join (binary answers plot as
    choice shares); ``record``: the plot-record fields of one answer (``None`` =
    unplottable); ``accumulate``: fold one answer into the counters.
    """

    bucket: str
    record: Callable[[Any], dict[str, Any] | None]
    accumulate: Callable[[ProbeAccumulation, str, str, Any], None]


#: The one per-kind table: every kind in PROBE_ANALYSIS_KINDS, and nothing else.
_KIND_HANDLERS: dict[str, _KindHandler] = {
    "binary": _KindHandler(
        "choice", lambda r: {"choice": normalize_binary(r) or "Other"}, _accumulate_binary
    ),
    "numeric": _KindHandler("numeric", _numeric_record, _accumulate_numeric),
    "choice": _KindHandler("choice", lambda r: {"choice": str(r).strip()}, _accumulate_choice),
    "freetext": _KindHandler("freetext", _freetext_record, _accumulate_freetext),
}
if set(_KIND_HANDLERS) != set(PROBE_ANALYSIS_KINDS):
    raise RuntimeError("probe_scoring._KIND_HANDLERS must cover exactly PROBE_ANALYSIS_KINDS.")

#: Plot-record groups, in :func:`extract_probe_records` output order.
RECORD_BUCKETS: tuple[str, ...] = tuple(
    dict.fromkeys(_KIND_HANDLERS[kind].bucket for kind in PROBE_ANALYSIS_KINDS)
)


def accumulate_probe_rows(
    probe_rows: Iterable[Mapping[str, Any]],
    typing: ProbeTyping,
    analysis_kind: str | None = None,
) -> ProbeAccumulation:
    """Fold probe rows into per-type/label/episode/agent counters (one pass)."""
    _check_kind(analysis_kind)
    acc = ProbeAccumulation()
    for row in probe_rows:
        label = str(row.get("label", "")).strip() or "unknown"
        episode = safe_int(row.get("episode"))
        agent = str(row.get("source_user", "")).strip() or "unknown"
        data = _mapping(row.get("data"))
        response = data.get("probe_return")
        has_response = has_probe_response(row)
        probe_mode = str(data.get("probe_mode", "")).strip() or "unknown"

        probe_type = typing.of(row)
        if analysis_kind is not None and probe_type.kind != analysis_kind:
            acc.dropped_rows += 1
            continue

        acc.kept_rows += 1
        acc.label_types[label] = probe_type.label_type
        if probe_type.choices:
            acc.choices[label] = list(probe_type.choices)
        if not has_response:
            outcome = "responses_missing"
        elif probe_mode == IMPUTED_MODE:
            outcome = "responses_imputed"
        else:
            outcome = "responses_present"
        acc.per_type[probe_type.name]["total_events"] += 1
        acc.per_type[probe_type.name][outcome] += 1
        acc.per_label_counts[label]["total_events"] += 1
        acc.per_label_counts[label][outcome] += 1
        acc.per_label_modes[label][probe_mode] += 1
        acc.per_episode_counts[episode] += 1
        acc.per_agent_counts[agent] += 1
        acc.per_agent_episode_counts[agent][episode] += 1

        if has_response and probe_type.kind is not None:
            _KIND_HANDLERS[probe_type.kind].accumulate(acc, probe_type.name, label, response)
    return acc


def _build_per_label_probe_output(acc: ProbeAccumulation) -> dict[str, Any]:
    """Build the per-label probe summary (counts, stats, and token frequencies)."""
    per_label_out: dict[str, Any] = {}
    for label, counts in sorted(acc.per_label_counts.items()):
        entry: dict[str, Any] = {
            "probe_type": acc.label_types.get(label, "inferred"),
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
    response rate covers observed rows only. ``choices`` adds to (and overrides)
    the answer sets the rows declared.
    """
    aggregated = _response_count_metrics(acc)

    slug = metric_slugs(acc.per_label_counts)
    for label, values in acc.numeric_values.items():
        if values:
            aggregated[f"probe_{slug[label]}_mean"] = statistics.fmean(values)
            aggregated[f"probe_{slug[label]}_n"] = float(len(values))

    aggregated.update(_answer_share_metrics(acc, slug, {**acc.choices, **(choices or {})}))

    for label, counts in acc.free_text_word_counts.items():
        if counts:
            aggregated[f"probe_{slug[label]}_word_count_mean"] = statistics.fmean(counts)

    return aggregated


def build_probe_metrics_with_context(
    events: list[dict[str, Any]],
    run_dir: Path,
    analysis_kind: str | None = None,
) -> dict[str, Any]:
    """Build probe metrics per type, label, episode, and agent from run context."""
    probe_rows_raw = [row for row in events if str(row.get("event_type", "")).lower() == "probe"]
    probe_rows = scored_probe_rows(events, run_dir)
    acc = accumulate_probe_rows(probe_rows, ProbeTyping(run_dir), analysis_kind)

    return {
        "aggregated": aggregated_probe_metrics(acc),
        "summary_type": "probe_metrics",
        "filter_analysis_kind": analysis_kind,
        "total_events": len(events),
        "total_probe_events": len(probe_rows),
        "total_probe_events_raw": len(probe_rows_raw),
        "carry_forward_enabled": load_hold_last_response(run_dir),
        "filtered_probe_events": acc.kept_rows,
        "filtered_out_probe_events": acc.dropped_rows,
        "probe_type_by_label": {
            label: acc.label_types.get(label, "inferred") for label in sorted(acc.per_label_counts)
        },
        "per_type": {ptype: dict(counter) for ptype, counter in sorted(acc.per_type.items())},
        "per_label": _build_per_label_probe_output(acc),
        "per_episode": {str(k): int(v) for k, v in sorted(acc.per_episode_counts.items())},
        "per_agent": {k: int(v) for k, v in sorted(acc.per_agent_counts.items())},
        "per_agent_per_episode": {
            agent: {str(ep): int(cnt) for ep, cnt in sorted(ep_map.items())}
            for agent, ep_map in sorted(acc.per_agent_episode_counts.items())
        },
    }
