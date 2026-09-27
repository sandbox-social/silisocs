"""Value normalizers shared by probe parsing, the evaluators, and analysis panels.

One implementation each, so a probe answer or an event field reads the same
wherever it is scored: at probe time, in a study evaluator, or in a Studio panel.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

_YES = frozenset({"yes", "y", "true", "1"})
_NO = frozenset({"no", "n", "false", "0"})
_YES_NO_WORD = re.compile(r"\b(yes|no)\b", re.IGNORECASE)
_NUMBER = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")


def normalize_binary(value: Any) -> str | None:
    """Return ``"Yes"``/``"No"`` for a yes/no answer, else ``None``.

    A whole-answer token (``yes``/``y``/``true``/``1``, ``no``/``n``/``false``/``0``)
    wins; otherwise the first standalone yes/no WORD decides. Never a substring:
    "Economy", "None of the above", or "I don't know" are not answers of "No".
    """
    text = str(value if value is not None else "").strip().lower()
    if text in _YES:
        return "Yes"
    if text in _NO:
        return "No"
    match = _YES_NO_WORD.search(text)
    if match is None:
        return None
    return "Yes" if match.group(1).lower() == "yes" else "No"


def match_choice(answer: Any, options: Iterable[str]) -> str | None:
    """Return the one option ``answer`` names, or ``None`` when it names none or several.

    An exact (case-insensitive) answer wins; otherwise options are matched as whole
    words, longest first, each match masked out of the answer — so "Candidate A"
    names only "Candidate A", never also a bare "A" option or "Candidate B". Only
    when no option is named whole does a distinctive token count: a 3+ letter word
    belonging to exactly one option ("Bill" for "Bill Fredrickson").
    """
    choices = [str(option) for option in options if str(option).strip()]
    text = str(answer if answer is not None else "").strip().lower()
    exact = [option for option in choices if option.strip().lower() == text]
    if exact:
        return exact[0]
    named: list[str] = []
    for option in sorted(choices, key=lambda option: len(option.strip()), reverse=True):
        pattern = _whole_word(option.strip().lower())
        if re.search(pattern, text):
            named.append(option)
            text = re.sub(pattern, " ", text)
    if named:
        return named[0] if len(named) == 1 else None
    owners: dict[str, set[str]] = {}
    for option in choices:
        for token in re.findall(r"\w{3,}", option.lower()):
            owners.setdefault(token, set()).add(option)
    hits = {
        next(iter(owned))
        for token, owned in owners.items()
        if len(owned) == 1 and re.search(_whole_word(token), text)
    }
    return hits.pop() if len(hits) == 1 else None


def _whole_word(text: str) -> str:
    return rf"(?<!\w){re.escape(text)}(?!\w)"


def parse_number(value: Any) -> float | None:
    """Return the first number in an answer (``7``, ``.5``, ``7/10``, ``1e3``), or ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = _NUMBER.search(str(value if value is not None else ""))
    return float(match.group(0)) if match else None


def safe_int(value: Any, default: int = 0) -> int:
    """Coerce an event field (an episode or index) to int, or ``default``."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def metric_slug(text: str) -> str:
    """Lowercase, underscore-separated identifier for a flat metric key."""
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", str(text).strip().lower()).strip("_")
    return slug or "unknown"
