"""The one model-telemetry primitive: token usage and retry accounting per phase.

Every :class:`~silisocs.runtime.language_models.base.LanguageModel` owns a
:class:`ModelTelemetry` (created lazily, so providers need not call
``super().__init__``), and the harness Model Proxy's usage accumulators are the same
class. The run-level readers (``runtime/telemetry/engine_metrics.py``) therefore read
one public surface off every model: ``get_usage_counters(phase)``,
``get_retry_counters(phase)``, ``retry_history()`` and ``max_retries``.

Counters are bucketed by phase — ``probe`` / ``action`` / ``other`` — plus a run
total (``phase="all"``; any unknown phase also reads the total). A phase that is not
one of the three (``routing``, ``""``) is booked as ``other``.
"""

from __future__ import annotations

import threading
from collections import deque

PHASES = ("probe", "action", "other")
USAGE_TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")
USAGE_FIELDS = (*USAGE_TOKEN_FIELDS, "calls_with_usage", "calls_without_usage")
# The canonical retry-counter keys every model's ``get_retry_counters`` returns (the
# engine's adaptive concurrency and retry telemetry read exactly these).
RETRY_FIELDS = ("calls_total", "failed_calls_total", "retries_total")
RETRY_HISTORY_WINDOW = 500


def normalize_phase(phase: str | None) -> str:
    """The bucket a phase books into: ``probe``/``action``/``other``."""
    normalized = str(phase or "").strip().lower()
    return normalized if normalized in PHASES else "other"


class ModelTelemetry:
    """Thread-safe usage + retry buckets (per phase and total) for one model.

    ``model_name`` labels the source in run summaries; a ``LanguageModel`` reports its
    own name instead, so it is only meaningful for a stand-alone accumulator such as
    the harness proxy's.
    """

    max_retries: int | None = None  # a stand-alone accumulator runs no retry loop

    def __init__(self, model_name: str = "", *, history_window: int = RETRY_HISTORY_WINDOW):
        self.model_name = str(model_name)
        self._lock = threading.Lock()
        self._usage: dict[str, dict[str, int]] = {
            key: dict.fromkeys(USAGE_FIELDS, 0) for key in ("all", *PHASES)
        }
        self._retries: dict[str, dict[str, int]] = {
            key: dict.fromkeys(RETRY_FIELDS, 0) for key in ("all", *PHASES)
        }
        self._retry_history: deque[int] = deque(maxlen=history_window)

    # --- recording ---------------------------------------------------------

    def record_usage(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        *,
        total_tokens: int | None = None,
        phase: str | None = None,
    ) -> None:
        """Book one call that reported token usage (``total`` defaults to the sum)."""
        prompt = int(prompt_tokens or 0)
        completion = int(completion_tokens or 0)
        total = int(total_tokens or 0) or (prompt + completion)
        with self._lock:
            for bucket in self._buckets(self._usage, phase):
                bucket["prompt_tokens"] += prompt
                bucket["completion_tokens"] += completion
                bucket["total_tokens"] += total
                bucket["calls_with_usage"] += 1

    def record_call_without_usage(self, *, phase: str | None = None) -> None:
        """Book one call whose provider reported no usage (counted, never guessed)."""
        with self._lock:
            for bucket in self._buckets(self._usage, phase):
                bucket["calls_without_usage"] += 1

    def record_retry(self, retries: int, *, success: bool, phase: str | None = None) -> None:
        """Book one finished call: how many retries it took and whether it succeeded."""
        retries = int(retries or 0)
        with self._lock:
            self._retry_history.append(retries)
            for bucket in self._buckets(self._retries, phase):
                bucket["calls_total"] += 1
                bucket["retries_total"] += retries
                bucket["failed_calls_total"] += 0 if success else 1

    # --- reading -----------------------------------------------------------

    def get_usage_counters(self, phase: str = "all") -> dict[str, int]:
        """Token totals for a phase (``probe``/``action``/``other``) or the run (``all``)."""
        with self._lock:
            return dict(self._read(self._usage, phase))

    def get_retry_counters(self, phase: str = "all") -> dict[str, int]:
        """``calls_total``/``failed_calls_total``/``retries_total`` for a phase or ``all``."""
        with self._lock:
            return dict(self._read(self._retries, phase))

    def retry_history(self) -> list[int]:
        """Retries per call over the most recent calls (a bounded rolling window)."""
        with self._lock:
            return list(self._retry_history)

    @staticmethod
    def _buckets(table: dict[str, dict[str, int]], phase: str | None) -> tuple[dict[str, int], ...]:
        return table["all"], table[normalize_phase(phase)]

    @staticmethod
    def _read(table: dict[str, dict[str, int]], phase: str) -> dict[str, int]:
        return table.get(str(phase).strip().lower(), table["all"])
