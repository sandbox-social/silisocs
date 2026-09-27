"""Reading a free-text answer as a choice, a yes/no, or a number.

The one implementation every layer shares — probe parsing, the study evaluators,
Studio panels, branch routers, and harness agents — so an answer means the same
thing wherever it is read. Pure functions, no silisocs imports (runtime kernel).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

_YES = frozenset({"yes", "y", "true", "1"})
_NO = frozenset({"no", "n", "false", "0"})
_YES_NO_WORD = re.compile(r"\b(yes|no)\b", re.IGNORECASE)
_NUMBER = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")


def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _whole_word(text: str) -> str:
    return rf"(?<!\w){re.escape(text)}(?!\w)"


def match_choice(answer: Any, options: Iterable[str]) -> str | None:
    """Return the one option ``answer`` names, or ``None`` when it names none or several.

    1. An exact (case-insensitive) answer wins.
    2. Otherwise options are matched as whole words, longest first, each match
       masked out of the answer: "Candidate A" names only "Candidate A", never also
       a bare "A" option or "Candidate B", and "unknown" names neither "no" nor "yes".
    3. Only when no option is named whole, a *name* counts by one of its words: for
       an option whose every word is capitalized ("Bill Fredrickson"), a 4+ letter
       word no other option contains ("Bill", "Fredrickson"). Ordinary phrases
       ("Vote for Alice") never match on a common word such as "vote".
    """
    choices = [str(option) for option in options if str(option).strip()]
    text = _text(answer).lower()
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
        for token in re.findall(r"\w{4,}", option.lower()):
            owners.setdefault(token, set()).add(option)
    hits = {
        option
        for token, (option, *others) in owners.items()
        if not others
        and all(word[0].isupper() for word in option.split())
        and re.search(_whole_word(token), text)
    }
    return hits.pop() if len(hits) == 1 else None


def normalize_binary(value: Any) -> str | None:
    """Return ``"Yes"``/``"No"`` for a yes/no answer, else ``None``.

    A whole-answer token (``yes``/``y``/``true``/``1``, ``no``/``n``/``false``/``0``)
    wins; otherwise the first standalone yes/no WORD decides. Never a substring:
    "Economy", "None of the above", or "I don't know" are not answers of "No".
    """
    text = _text(value).lower()
    if text in _YES:
        return "Yes"
    if text in _NO:
        return "No"
    match = _YES_NO_WORD.search(text)
    if match is None:
        return None
    return "Yes" if match.group(1).lower() == "yes" else "No"


def parse_numbers(value: Any) -> list[float]:
    """Every number in an answer, in order (``7.5``, ``-3``, ``.5``, ``1e3``)."""
    if isinstance(value, bool):
        return []
    if isinstance(value, (int, float)):
        return [float(value)]
    return [float(match) for match in _NUMBER.findall(_text(value))]


def parse_number(value: Any) -> float | None:
    """Return the first number in an answer (``7``, ``.5``, ``7/10``, ``1e3``), or ``None``."""
    numbers = parse_numbers(value)
    return numbers[0] if numbers else None
