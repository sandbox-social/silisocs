"""Evaluator presets shared by the study runner and visual composer: one registry.

A preset is a named, reusable evaluator entry (``command``, ``input_mode``,
``run_dir_arg``, ``output_arg``, ``output_subpath``) a study selects with
``preset: <name>``. The built-ins register through :func:`register_eval_preset`
exactly like a plugin's own (a ``silisocs.plugins`` entry-point module that
registers at import); :data:`EVAL_PRESETS` is the live read-only view both the
planner and Studio read.

Preset commands start with the :data:`PYTHON_TOKEN` placeholder rather than a
hard-coded launcher: :func:`silisocs.studies.plan._resolve_eval_spec` swaps it
for the interpreter the study itself resolves (``RUN_STUDY_PYTHON`` or
``sys.executable``), so evaluators run under the SAME interpreter as the runs
they evaluate — including pip-installed, non-``uv`` environments. Custom study
commands may use the same ``{python}`` token.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from silisocs.evaluations.probe_scoring import PROBE_FILTER_BY_MODE

#: Placeholder for the study's resolved Python interpreter.
PYTHON_TOKEN = "{python}"


def _run_dir_preset(command: list[str], output_subpath: str) -> dict[str, Any]:
    """A preset for a ``--run-dir``/``--output`` evaluator writing ``output_subpath``."""
    return {
        "command": command,
        "input_mode": "run_dir",
        "run_dir_arg": "--run-dir",
        "output_arg": "--output",
        "output_subpath": output_subpath,
    }


def _default_evaluator_preset(mode: str) -> dict[str, Any]:
    """The preset running ``default_evaluators --mode <mode>`` into ``<mode>_detailed.json``."""
    return _run_dir_preset(
        [PYTHON_TOKEN, "-m", "silisocs.evaluations.default_evaluators", "--mode", mode],
        f"{mode}_detailed.json",
    )


_EVAL_PRESETS: dict[str, dict[str, Any]] = {}
#: Every registered preset (built-in and plugin), name -> spec. A live view.
EVAL_PRESETS: Mapping[str, dict[str, Any]] = MappingProxyType(_EVAL_PRESETS)
#: Backwards-compatible name for :data:`EVAL_PRESETS`.
BUILTIN_EVAL_PRESETS = EVAL_PRESETS


#: The evaluator-entry keys a preset may set (the ``EvalSpec`` fields a study reads;
#: ``id``/``preset`` belong to the study entry itself).
EVAL_PRESET_KEYS: frozenset[str] = frozenset(
    {
        "command",
        "enabled",
        "input_mode",
        "output_arg",
        "run_dir_arg",
        "static_args",
        "explicit_args",
        "include_run_dir_in_explicit",
        "output_subpath",
        "manage_io_args",
    }
)


def register_eval_preset(name: str, spec: Mapping[str, Any]) -> None:
    """Register an evaluator preset a study can select with ``preset: <name>``.

    ``spec`` is an evaluator entry: at least ``command`` (a list of tokens, which
    may start with :data:`PYTHON_TOKEN`), usually ``input_mode``/``run_dir_arg``/
    ``output_arg``/``output_subpath``; a study's own keys override it. A
    :func:`silisocs.evaluations.cli.run_evaluator` script fits the ``run_dir``
    contract as-is. A key outside :data:`EVAL_PRESET_KEYS` raises (a typo would
    otherwise be ignored by every study using the preset). Re-registering a name
    with a different spec raises.
    """
    key = str(name).strip()
    if not key:
        raise ValueError("Evaluation preset name must be a non-empty string.")
    if not isinstance(spec, Mapping):
        raise TypeError(f"Evaluation preset {key!r} spec must be a mapping.")
    unknown = sorted(str(k) for k in spec if k not in EVAL_PRESET_KEYS)
    if unknown:
        raise ValueError(
            f"Evaluation preset {key!r} has unknown key(s) {unknown}; allowed: "
            f"{sorted(EVAL_PRESET_KEYS)}."
        )
    command = spec.get("command")
    if not isinstance(command, (list, tuple)) or not command:
        raise ValueError(f"Evaluation preset {key!r} needs a non-empty 'command' list.")
    normalized = {**dict(spec), "command": [str(token) for token in command]}
    existing = _EVAL_PRESETS.get(key)
    if existing is not None and existing != normalized:
        raise ValueError(f"Evaluation preset {key!r} is already registered with a different spec.")
    _EVAL_PRESETS[key] = normalized


register_eval_preset(
    "builtin.activity_summary",
    _run_dir_preset(
        [PYTHON_TOKEN, "-m", "silisocs.evaluations.activity_summary"], "activity_summary.json"
    ),
)
register_eval_preset(
    "builtin.probe_summary",
    _run_dir_preset(
        [PYTHON_TOKEN, "-m", "silisocs.evaluations.activity_summary", "--mode", "probes"],
        "probe_summary.json",
    ),
)
register_eval_preset("builtin.action_metrics_detailed", _default_evaluator_preset("action_metrics"))
# One detailed preset per probe evaluator mode: probe_metrics (all kinds), then
# one per analysis kind — generated from PROBE_ANALYSIS_KINDS.
for _mode in PROBE_FILTER_BY_MODE:
    register_eval_preset(f"builtin.{_mode}_detailed", _default_evaluator_preset(_mode))
register_eval_preset(
    "builtin.study_eval", _run_dir_preset([PYTHON_TOKEN, "./eval.py"], "eval.json")
)
