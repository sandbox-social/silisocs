"""Static evaluator presets shared by the study runner and visual composer.

Preset commands start with the :data:`PYTHON_TOKEN` placeholder rather than a
hard-coded launcher: :func:`silisocs.studies.plan._resolve_eval_spec` swaps it
for the interpreter the study itself resolves (``RUN_STUDY_PYTHON`` or
``sys.executable``), so evaluators run under the SAME interpreter as the runs
they evaluate — including pip-installed, non-``uv`` environments. Custom study
commands may use the same ``{python}`` token.
"""

from __future__ import annotations

from typing import Any

from silisocs.evaluations.probe_scoring import PROBE_FILTER_BY_MODE

#: Placeholder for the study's resolved Python interpreter.
PYTHON_TOKEN = "{python}"


def _default_evaluator_preset(mode: str) -> dict[str, Any]:
    """The preset running ``default_evaluators --mode <mode>`` into ``<mode>_detailed.json``."""
    return {
        "command": [
            PYTHON_TOKEN,
            "-m",
            "silisocs.evaluations.default_evaluators",
            "--mode",
            mode,
        ],
        "input_mode": "run_dir",
        "run_dir_arg": "--run-dir",
        "output_arg": "--output",
        "output_subpath": f"{mode}_detailed.json",
    }


BUILTIN_EVAL_PRESETS: dict[str, dict[str, Any]] = {
    "builtin.activity_summary": {
        "command": [PYTHON_TOKEN, "-m", "silisocs.evaluations.activity_summary"],
        "input_mode": "run_dir",
        "run_dir_arg": "--run-dir",
        "output_arg": "--output",
        "output_subpath": "activity_summary.json",
    },
    "builtin.probe_summary": {
        "command": [
            PYTHON_TOKEN,
            "-m",
            "silisocs.evaluations.activity_summary",
            "--mode",
            "probes",
        ],
        "input_mode": "run_dir",
        "run_dir_arg": "--run-dir",
        "output_arg": "--output",
        "output_subpath": "probe_summary.json",
    },
    "builtin.action_metrics_detailed": _default_evaluator_preset("action_metrics"),
    # One detailed preset per probe evaluator mode: probe_metrics (all kinds),
    # then one per analysis kind — generated from PROBE_ANALYSIS_KINDS.
    **{
        f"builtin.{mode}_detailed": _default_evaluator_preset(mode) for mode in PROBE_FILTER_BY_MODE
    },
    "builtin.study_eval": {
        "command": [PYTHON_TOKEN, "./eval.py"],
        "input_mode": "run_dir",
        "run_dir_arg": "--run-dir",
        "output_arg": "--output",
        "output_subpath": "eval.json",
    },
}
