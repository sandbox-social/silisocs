"""Plot artifacts and postprocessor plugins for the ``probe_*`` evaluators.

matplotlib is an optional (``analysis`` extra) dependency, imported lazily so the
scoring modules stay importable without the plotting stack.
"""

from __future__ import annotations

import functools
import importlib
import importlib.util
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from silisocs.design.matplotlib import apply_matplotlib_theme
from silisocs.evaluations.normalize import metric_slug
from silisocs.evaluations.probe_scoring import (
    PROBE_FILTER_BY_MODE,
    RECORD_BUCKETS,
    TOKEN_RE,
    extract_probe_records,
)


@functools.cache
def _ensure_plt() -> Any:
    """Lazily import matplotlib (Agg backend) once and return pyplot."""
    import matplotlib

    matplotlib.use("Agg")
    apply_matplotlib_theme(matplotlib)
    import matplotlib.pyplot as plt

    return plt


def _write_choice_plots(records: list[dict[str, Any]], out_dir: Path) -> list[str]:
    """Write per-label choice-share-over-episodes plots and return their paths."""
    if not records:
        return []

    plt = _ensure_plt()
    grouped: dict[str, dict[int, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
    for rec in records:
        grouped[str(rec["label"])][int(rec["episode"])][str(rec["choice"])] += 1

    written: list[str] = []
    for label in sorted(grouped):
        per_episode = grouped[label]
        episodes = sorted(per_episode)
        choices = sorted({choice for counts in per_episode.values() for choice in counts})
        plt.figure(figsize=(9, 4))
        for choice in choices:
            shares = [
                per_episode[ep].get(choice, 0) / sum(per_episode[ep].values()) for ep in episodes
            ]
            plt.plot(episodes, shares, marker="o", label=choice)
        plt.title(f"Choice Share Over Episodes - {label}")
        plt.xlabel("Episode")
        plt.ylabel("Share")
        plt.ylim(0.0, 1.0)
        plt.legend(loc="best")
        plt.tight_layout()
        out_path = out_dir / f"choice_{metric_slug(label)}.png"
        plt.savefig(out_path, dpi=150)
        plt.close()
        written.append(str(out_path))
    return written


def _write_numeric_plots(records: list[dict[str, Any]], out_dir: Path) -> list[str]:
    """Write per-label numeric-mean-over-episodes plots and return their paths."""
    if not records:
        return []

    plt = _ensure_plt()
    grouped: dict[str, dict[int, list[float]]] = defaultdict(lambda: defaultdict(list))
    for rec in records:
        grouped[str(rec["label"])][int(rec["episode"])].append(float(rec["value"]))

    written: list[str] = []
    for label in sorted(grouped):
        per_episode = grouped[label]
        episodes = sorted(per_episode)
        plt.figure(figsize=(9, 4))
        plt.plot(episodes, [statistics.fmean(per_episode[ep]) for ep in episodes], marker="o")
        plt.title(f"Numeric Mean Over Episodes - {label}")
        plt.xlabel("Episode")
        plt.ylabel("Mean response")
        plt.tight_layout()
        out_path = out_dir / f"numeric_{metric_slug(label)}.png"
        plt.savefig(out_path, dpi=150)
        plt.close()
        written.append(str(out_path))
    return written


def _write_freetext_plots(records: list[dict[str, Any]], out_dir: Path) -> list[str]:
    """Write free-text word-count and top-token plots and return their paths."""
    if not records:
        return []

    plt = _ensure_plt()
    by_label_episode: dict[str, dict[int, list[int]]] = defaultdict(lambda: defaultdict(list))
    token_counts: Counter[str] = Counter()
    for rec in records:
        by_label_episode[str(rec["label"])][int(rec["episode"])].append(int(rec["word_count"]))
        token_counts.update(TOKEN_RE.findall(str(rec["text"]).lower()))

    plt.figure(figsize=(10, 4))
    for label in sorted(by_label_episode):
        episodes = sorted(by_label_episode[label])
        means = [statistics.fmean(by_label_episode[label][ep]) for ep in episodes]
        plt.plot(episodes, means, marker="o", label=label)
    plt.title("Free-Text Mean Word Count Over Episodes")
    plt.xlabel("Episode")
    plt.ylabel("Mean word count")
    plt.legend(loc="best")
    plt.tight_layout()
    out_path_words = out_dir / "freetext_wordcount_over_time.png"
    plt.savefig(out_path_words, dpi=150)
    plt.close()
    written = [str(out_path_words)]

    top_tokens = token_counts.most_common(20)
    if top_tokens:
        plt.figure(figsize=(10, 5))
        plt.bar([item[0] for item in top_tokens], [item[1] for item in top_tokens])
        plt.title("Free-Text Top Tokens")
        plt.ylabel("Count")
        plt.xticks(rotation=45, ha="right")
        plt.tight_layout()
        out_path_tokens = out_dir / "freetext_top_tokens.png"
        plt.savefig(out_path_tokens, dpi=150)
        plt.close()
        written.append(str(out_path_tokens))
    return written


#: Plot-record group (see probe_scoring's per-kind handler table) -> its plot writer.
_BUCKET_PLOTTERS: dict[str, Callable[[list[dict[str, Any]], Path], list[str]]] = {
    "choice": _write_choice_plots,
    "numeric": _write_numeric_plots,
    "freetext": _write_freetext_plots,
}
if set(_BUCKET_PLOTTERS) != set(RECORD_BUCKETS):
    raise RuntimeError("plots._BUCKET_PLOTTERS must cover exactly probe_scoring.RECORD_BUCKETS.")


def load_postprocessor(
    ref: str,
) -> Callable[[dict[str, list[dict[str, Any]]], Path, dict[str, Any]], Any]:
    """Resolve a module:function reference into a callable postprocessor."""
    module_name, sep, attr_name = ref.partition(":")
    module_name = module_name.strip()
    attr_name = attr_name.strip() if sep else "postprocess"
    if not module_name or not attr_name:
        raise ValueError(f"Invalid postprocessor reference: {ref}")

    if module_name.endswith(".py") or "/" in module_name or "\\" in module_name:
        module_path = (Path.cwd() / Path(module_name).expanduser()).resolve()
        if not module_path.is_file():
            raise FileNotFoundError(f"Postprocessor module file not found: {module_path}")
        spec = importlib.util.spec_from_file_location(
            f"postprocessor_{metric_slug(str(module_path))}", module_path
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load postprocessor module from file: {module_path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    else:
        module = importlib.import_module(module_name)

    func = getattr(module, attr_name, None)
    if not callable(func):
        raise TypeError(f"Postprocessor is not callable: {ref}")
    return func


def _extract_plugin_files(result: Any) -> list[str]:
    """Extract the list of generated file paths from a postprocessor result."""
    if isinstance(result, list):
        return [str(item) for item in result]
    if isinstance(result, dict) and isinstance(result.get("generated_files"), list):
        return [str(item) for item in result["generated_files"]]
    return []


def _json_safe_plugin_result(result: Any) -> Any:
    """Return a JSON-serializable form of a postprocessor result."""
    if isinstance(result, (dict, list, str, int, float, bool)) or result is None:
        return result
    return str(result)


def build_probe_plots(
    mode: str,
    events: list[dict[str, Any]],
    run_dir: Path,
    output_json: Path,
    postprocessors: list[str] | None = None,
) -> dict[str, Any]:
    """Generate probe plots and run postprocessors, returning a result summary."""
    if mode not in PROBE_FILTER_BY_MODE:
        return {
            "generated_files": [],
            "plot_dir": None,
            "record_counts": dict.fromkeys(RECORD_BUCKETS, 0),
            "extensions": [],
        }

    probe_records = extract_probe_records(events, run_dir, PROBE_FILTER_BY_MODE[mode])
    out_dir = output_json.parent / f"{output_json.stem}_plots"
    out_dir.mkdir(parents=True, exist_ok=True)

    # The records are already restricted to the mode's kind, so every group plots
    # whatever it holds (an empty group writes nothing).
    generated: list[str] = []
    for bucket in RECORD_BUCKETS:
        generated.extend(_BUCKET_PLOTTERS[bucket](probe_records[bucket], out_dir))

    extensions: list[dict[str, Any]] = []
    context = {
        "mode": mode,
        "run_dir": str(run_dir),
        "output_json": str(output_json),
        "plot_dir": str(out_dir),
    }
    for ref in postprocessors or []:
        # A failing postprocessor is recorded in the payload (never swallowed):
        # the core metrics it decorates are still valid.
        try:
            result = load_postprocessor(ref)(probe_records, out_dir, context)
        except Exception as exc:
            extensions.append(
                {"postprocessor": ref, "status": "failed", "error": str(exc), "generated_files": []}
            )
            continue
        plugin_files = _extract_plugin_files(result)
        generated.extend(plugin_files)
        extensions.append(
            {
                "postprocessor": ref,
                "status": "success",
                "generated_files": plugin_files,
                "result": _json_safe_plugin_result(result),
            }
        )

    return {
        "plot_dir": str(out_dir),
        "generated_files": generated,
        "record_counts": {kind: len(records) for kind, records in probe_records.items()},
        "extensions": extensions,
    }
