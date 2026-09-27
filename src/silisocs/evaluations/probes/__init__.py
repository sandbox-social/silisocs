"""Probe types, answer scoring, and in-loop deployment.

Names resolve lazily: importing ``probes.types`` (probe classes, analysis kinds)
must not pull ``probes.deployment`` and the engine tree it depends on, which
Studio and the evaluators never need.
"""

from __future__ import annotations

import importlib
from typing import Any

_EXPORTS = {
    "DefaultProbeRunner": "deployment",
    "ProbeDeploymentOrchestrator": "deployment",
    "PROBE_TYPES": "types",
    "BinaryProbe": "types",
    "ChoiceProbe": "types",
    "FreeTextProbe": "types",
    "NumericRatingProbe": "types",
    "ProbeBase": "types",
    "StructuredProbe": "types",
}

__all__ = [
    "PROBE_TYPES",
    "BinaryProbe",
    "ChoiceProbe",
    "DefaultProbeRunner",
    "FreeTextProbe",
    "NumericRatingProbe",
    "ProbeBase",
    "ProbeDeploymentOrchestrator",
    "StructuredProbe",
]


def __getattr__(name: str) -> Any:
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(f"{__name__}.{_EXPORTS[name]}"), name)
