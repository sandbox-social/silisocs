"""Typed results exchanged between a harness adapter, the Tool Bridge, and the GM.

These are plain frozen dataclasses so they serialize cleanly into checkpoints and the
``harness_events.jsonl`` log and carry no behavior. A harness *turn* runs the harness's
own agentic loop to completion (many model->tool->model calls) and reports its closing
text via :class:`HarnessTurnResult`; each tool call is an :class:`ExecutedToolCall`
recorded by the Tool Bridge. A probe answers a single evaluation question and
is just a plain ``str`` (the adapters' ``run_probe`` return).

:func:`extract_text` / :func:`extract_usage` normalize the str-or-dict shapes real
harnesses return, shared by every adapter so there is one place that shape lives.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


def extract_text(result: Any, keys: tuple[str, ...]) -> str:
    """Best-effort final text from a harness result (a ``str`` or a ``{key: text}`` dict)."""
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in keys:
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return str(result or "")


def extract_usage(result: Any) -> dict[str, Any]:
    """Extract the provider ``usage`` block from a harness result, or ``{}`` if absent."""
    if isinstance(result, dict) and isinstance(result.get("usage"), dict):
        return dict(result["usage"])
    return {}


@dataclass(frozen=True)
class ExecutedToolCall:
    """One backend action the harness attempted through the Tool Bridge this turn.

    ``ok`` is ``True`` only when the backend COMMITTED the call (a state change or a
    deliberate read). Otherwise ``error`` names why — a Bridge refusal (``empty-name``,
    ``reserved-argument``, ``flow-filtered``, ``unknown-action``, ``bad-arguments``,
    ``no-surface`` for a call outside any bound turn) or
    ``not-committed`` (the backend declined a well-formed call, e.g. an idempotent
    re-like) — and ``result`` is the message fed back to the harness either way.
    """

    name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    result: str = ""
    ok: bool = True
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "arguments": dict(self.arguments),
            "result": self.result,
            "ok": self.ok,
            "error": self.error,
        }


@dataclass(frozen=True)
class HarnessTurnResult:
    """The outcome of one full harness turn, returned by an adapter's ``run_turn``.

    ``final_text`` is the harness's closing assistant message (recorded as the turn's
    action text). What the turn executed is not reported here: the Tool Bridge records
    every call itself. ``usage`` is the harness's own token accounting when it reports
    any (``{}`` otherwise; the Model Proxy is the authoritative usage path — do not sum
    the two). ``finished`` says the harness turn ran to completion — the harness owns its
    own loop, so a turn is one complete unit of work. ``transcript`` optionally records
    the turn's own steps (the harness's messages and tool uses, including tools that
    never reach the Tool Bridge); it is written to the turn's ``harness_events.jsonl``
    row.
    """

    final_text: str = ""
    usage: Mapping[str, Any] = field(default_factory=dict)
    finished: bool = True
    raw: Any = None
    transcript: tuple[Mapping[str, Any], ...] = ()
