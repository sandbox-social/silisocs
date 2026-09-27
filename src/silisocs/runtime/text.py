"""Reading a free-text answer as a choice, a yes/no, a number, or a typed output.

The one implementation every layer shares — probe parsing, the study evaluators,
Studio panels, branch routers, harness agents, and the Concordia adapter — so an
answer means the same thing wherever it is read. Pure functions; the only silisocs
import is the kernel's own :mod:`silisocs.runtime.types` (runtime kernel).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

from silisocs.runtime.types import ActionOutput, ActionSpec, OutputType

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


def parse_json_object(value: Any) -> dict[str, Any] | None:
    """Return the JSON object an answer carries, or ``None``.

    The whole answer is tried first, then its outermost ``{...}`` span (a model that
    wraps the object in prose or a code fence). Anything that is not a JSON object
    (a list, a number, malformed JSON) is ``None``.
    """
    raw = _text(value)
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
        if match is None:
            return None
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return parsed if isinstance(parsed, dict) else None


def typed_output_from_text(spec: ActionSpec, text: Any) -> ActionOutput:
    """Read a free-text answer as the typed :class:`ActionOutput` ``spec`` asks for.

    For callers whose answer arrives as text rather than through the matching
    ``LanguageModel`` sampling method (a harness probe, a Concordia entity's act).
    Fails loudly — an answer that is not what the spec asks for raises ``ValueError``
    instead of degrading to plain text:

    - ``CHOICE``: :func:`match_choice` against ``spec.options``; none or several named
      raises.
    - ``FLOAT``: :func:`parse_number`; no number raises.
    - ``STRUCTURED``: :func:`parse_json_object`; no JSON object raises.
    - ``TOOL_CALLS``: text carries no typed tool calls, so it always raises.
    - ``SKIP``: a skip; ``TEXT``: the text unchanged.
    """
    answer = "" if text is None else str(text)
    output_type = OutputType(spec.output_type)
    if output_type == OutputType.SKIP:
        return ActionOutput.skip()
    if output_type == OutputType.CHOICE:
        choice = match_choice(answer, spec.options)
        if choice is None:
            raise ValueError(f"Answer names none or several of {list(spec.options)}: {answer!r}")
        return ActionOutput.choice_response(choice, raw=text)
    if output_type == OutputType.FLOAT:
        number = parse_number(answer)
        if number is None:
            raise ValueError(f"Answer has no number: {answer!r}")
        return ActionOutput.float_response(number, raw=text)
    if output_type == OutputType.STRUCTURED:
        payload = parse_json_object(answer)
        if payload is None:
            raise ValueError(f"Answer is not a JSON object: {answer!r}")
        return ActionOutput.structured_response(payload, raw=text)
    if output_type == OutputType.TOOL_CALLS:
        raise ValueError("A TOOL_CALLS action spec cannot be answered with free text.")
    return ActionOutput.from_text(answer, raw=text)
