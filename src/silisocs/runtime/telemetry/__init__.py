"""Runtime telemetry: the run metrics collector and readers over model telemetry."""

from typing import Any

from silisocs.runtime.telemetry.collector import SimMetricsCollector

# ``model_metrics`` imports the language-model package; importing it eagerly would
# drag that into every consumer of the light collector (notably the Studio bind
# path via backends/base.py). PEP 562 keeps the re-exports while deferring the cost.
__all__ = [
    "SimMetricsCollector",
    "capture_retry_counters",
    "collect_retry_telemetry",
    "collect_unique_models",
    "collect_usage_summary",
    "set_model_retry_phase",
    "summarize_retry_delta",
]

_MODEL_METRIC_NAMES = frozenset(__all__) - {"SimMetricsCollector"}


def __getattr__(name: str) -> Any:
    if name in _MODEL_METRIC_NAMES:
        from silisocs.runtime.telemetry import model_metrics  # noqa: PLC0415

        return getattr(model_metrics, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
