"""Typed probe definitions for structured questionnaire probes.

Each probe type handles its own prompt generation and answer parsing.
New probes can be created from YAML config without writing Python code.

Supported types
---------------
- ``NumericRatingProbe``  -- expects a number in a user-defined range
- ``BinaryProbe``         -- expects yes/no
- ``ChoiceProbe``         -- expects one of a fixed set of choices
- ``StructuredProbe``     -- expects a JSON object matching a schema
- ``FreeTextProbe``       -- accepts any text answer

A config entry names its class by ``probe_type`` (a built-in name, a class in the
run's ``probe_lib_module``, or any imported ``ProbeBase`` subclass's bare name) or
by ``class_path`` (a fully-qualified import path, which wins). Every probe row the
deployer writes carries the class's identity (:func:`probe_row_fields`), so
evaluators score a row from the row itself.
"""

from __future__ import annotations

import importlib
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from silisocs.runtime.class_loading import load_class
from silisocs.runtime.text import match_choice, normalize_binary, parse_numbers
from silisocs.runtime.types import SCHEMA_KEY, ActionSpec, OutputType


def _get_agent_name(agent: Any) -> str:
    """Extract agent name, preferring ``_agent_name`` over ``name``."""
    name = getattr(agent, "_agent_name", None)
    if name is not None:
        return name
    return getattr(agent, "name", "unknown")


PROBE_ANALYSIS_KINDS = ("binary", "numeric", "choice", "freetext")

# Qualified class name -> class, filled by ProbeBase.__init_subclass__. Importing
# a custom probe module (e.g. via the ``plugins:`` config list) registers it, so
# a config may name it by bare ``probe_type`` and the evaluators can read the
# ``analysis_kind`` of an older run's configured type name.
_PROBE_CLASSES: dict[str, type[ProbeBase]] = {}


def probe_class_path(cls: type) -> str:
    """The qualified name probe rows record for ``cls`` (``module.QualName``)."""
    return f"{cls.__module__}.{cls.__qualname__}"


def registered_probe_class(name: str) -> type[ProbeBase] | None:
    """The registered probe class a qualified or bare class name denotes (None = unknown).

    A bare name must be unique among the registered classes: two imported probe
    classes sharing one ``__name__`` raise rather than one silently shadowing the
    other.
    """
    if name in _PROBE_CLASSES:
        return _PROBE_CLASSES[name]
    matches = [cls for cls in _PROBE_CLASSES.values() if cls.__name__ == name]
    if len(matches) > 1:
        paths = sorted(probe_class_path(cls) for cls in matches)
        raise ValueError(
            f"Probe type {name!r} is ambiguous: {paths}. Name the class by its "
            "fully-qualified `class_path` instead."
        )
    return matches[0] if matches else None


def probe_analysis_kind(probe_type: str) -> str | None:
    """The declared analysis kind of a registered probe class name (None = unscored).

    Scoring only needs the kind, so a bare name several registered classes share
    resolves when they all declare the same kind; it raises only when they
    disagree. (Building a probe from config still requires a unique name, see
    :func:`registered_probe_class`.)
    """
    if probe_type in _PROBE_CLASSES:
        return _PROBE_CLASSES[probe_type].analysis_kind
    matches = [cls for cls in _PROBE_CLASSES.values() if cls.__name__ == probe_type]
    kinds = {cls.analysis_kind for cls in matches}
    if len(kinds) > 1:
        paths = sorted(probe_class_path(cls) for cls in matches)
        raise ValueError(
            f"Probe type {probe_type!r} is ambiguous: {paths} declare different "
            f"analysis kinds ({sorted(kinds, key=str)}), so its rows cannot be scored. "
            "Name the class by its fully-qualified `class_path` instead."
        )
    return matches[0].analysis_kind if matches else None


def probe_row_fields(probe: Any) -> dict[str, Any]:
    """The probe's declaration every probe row carries.

    ``probe_class`` (qualified class name), ``analysis_kind`` (how the evaluators
    score it; ``None`` = unscored) and, when the probe declares a fixed answer set,
    ``choices``. Read with ``getattr`` so a duck-typed probe class from a
    ``probe_lib_module`` is stamped too.
    """
    fields: dict[str, Any] = {
        "probe_class": probe_class_path(type(probe)),
        "analysis_kind": getattr(probe, "analysis_kind", None),
    }
    answer_choices = getattr(probe, "answer_choices", None)
    choices = answer_choices() if callable(answer_choices) else None
    if choices is not None:
        fields["choices"] = [str(choice) for choice in choices]
    return fields


class ProbeBase(ABC):
    """Abstract base for all probe types.

    Subclasses must set ``name`` and implement ``form_question_for_agent`` and
    ``parse_answer``.  Everything else (prompt formatting, ask, submit) is
    provided by the base class.

    ``analysis_kind`` declares how the built-in evaluators score this probe's
    responses — one of :data:`PROBE_ANALYSIS_KINDS` (``binary`` answers are
    yes/no-normalized, ``numeric`` parsed as floats, ``choice`` counted
    verbatim, ``freetext`` gets length/token stats). Leave ``None`` for a
    probe whose responses should not be aggregated.
    """

    name: str
    analysis_kind: ClassVar[str | None] = None
    # Whether the deployer may fold this probe's question into one text questionnaire
    # with the agent's other probes. A probe whose answer is not text asks alone.
    batchable: ClassVar[bool] = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        kind = cls.analysis_kind
        if kind is not None and kind not in PROBE_ANALYSIS_KINDS:
            raise ValueError(
                f"{cls.__name__}.analysis_kind {kind!r} is not one of {PROBE_ANALYSIS_KINDS}."
            )
        _PROBE_CLASSES[probe_class_path(cls)] = cls

    def answer_choices(self) -> list[str] | None:
        """The fixed answer set, if the probe declares one (``choice`` probes).

        Stamped into each row as ``choices``, it is the vocabulary the evaluators
        zero-fill answer shares over. ``None`` = no fixed set.
        """
        return None

    # ------------------------------------------------------------------
    # Prompt rendering
    # ------------------------------------------------------------------
    @abstractmethod
    def form_question_for_agent(self, agent: Any) -> str:
        """Return the question text with agent-specific placeholders resolved."""

    def _make_action_spec(self, prompt: str) -> ActionSpec:
        return ActionSpec(
            prompt=prompt,
            output_type=OutputType.TEXT,
            tag="probe",
        )

    def form_probe_for_agent(self, agent: Any) -> str:
        """Build the full prompt sent to the model for this probe.

        Wraps the question in a short instruction frame that asks the model
        to answer directly.  This replaces the legacy completion-style prompt
        that assumed the model would continue a dialogue transcript.
        """
        question = self.form_question_for_agent(agent)
        return f"{question}\n\nAnswer the question above directly and concisely."

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------
    def ask(self, agent: Any) -> Any:
        """Send the probe to the agent and return the raw response (text, by default)."""
        prompt = self.form_probe_for_agent(agent)
        return str(agent.act(action_spec=self._make_action_spec(prompt)))

    @abstractmethod
    def parse_answer(self, raw: Any) -> Any:
        """Extract the answer from the raw response."""

    def submit(self, agent: Any) -> dict[str, Any]:
        """Ask the agent and return a structured probe result dict."""
        return self.submit_with_raw_response(self.ask(agent))

    def submit_with_raw_response(self, raw: Any) -> dict[str, Any]:
        """Parse a raw response and return a structured probe result dict."""
        return {
            "probe_type": self.name,
            "raw_response": raw,
            "probe_return": self.parse_answer(raw or ""),
        }


# ======================================================================
# Concrete probe types
# ======================================================================


class NumericRatingProbe(ProbeBase):
    """Probe that asks for an integer in ``[lo, hi]``.

    YAML example::

        probe_type: NumericRatingProbe
        probe_data:
          name: Favorability
          question: "Rate your opinion of {candidate} from {lo} to {hi}."
          lo: 1
          hi: 10
          context: "{agentname} rates election candidate {candidate}."
          labels:
            candidate: Candidate A
    """

    analysis_kind = "numeric"

    def __init__(self, probe_data: dict[str, Any] | None = None):
        cfg = probe_data or {}
        self.name = cfg.get("name", "NumericRating")
        self._question = cfg.get("question", "Return a single numeric value from {lo} to {hi}.")
        self._context = cfg.get("context", "")
        self._lo = int(cfg.get("lo", 1))
        self._hi = int(cfg.get("hi", 10))
        self._labels: dict[str, str] = dict(cfg.get("labels", {}))

    def form_question_for_agent(self, agent: Any) -> str:
        agent_name = _get_agent_name(agent)
        subs = {**self._labels, "agentname": agent_name, "lo": self._lo, "hi": self._hi}
        parts = []
        if self._context:
            parts.append(self._context.format(**subs))
        parts.append(self._question.format(**subs))
        return " ".join(parts)

    def parse_answer(self, raw: str) -> str | None:
        # The first number in range, read whole: "7.5" is 7.5 and "-3" is -3.
        for value in parse_numbers(raw):
            if self._lo <= value <= self._hi:
                return format(value, "g")
        return None


class BinaryProbe(ProbeBase):
    """Probe that asks a yes/no question.

    YAML example::

        probe_type: BinaryProbe
        probe_data:
          name: VoteIntent
          question: "Will you cast a vote? Reply yes or no."
          context: "{agentname} is asked about voting."
    """

    analysis_kind = "binary"

    def __init__(self, probe_data: dict[str, Any] | None = None):
        cfg = probe_data or {}
        self.name = cfg.get("name", "Binary")
        self._question = cfg.get("question", "Reply yes or no.")
        self._context = cfg.get("context", "")
        self._labels: dict[str, str] = dict(cfg.get("labels", {}))

    def form_question_for_agent(self, agent: Any) -> str:
        agent_name = _get_agent_name(agent)
        subs = {**self._labels, "agentname": agent_name}
        parts = []
        if self._context:
            parts.append(self._context.format(**subs))
        parts.append(self._question.format(**subs))
        return " ".join(parts)

    def parse_answer(self, raw: str) -> str | None:
        return normalize_binary(raw)


class ChoiceProbe(ProbeBase):
    """Probe that asks the agent to pick from a fixed set of choices.

    YAML example::

        probe_type: ChoiceProbe
        probe_data:
          name: VotePref
          question: "Name the candidate you want to vote for."
          context: "{agentname} is voting for either {choice1} or {choice2}."
          choices:
            - Candidate A
            - Candidate B
          labels:
            choice1: Candidate A
            choice2: Candidate B
    """

    analysis_kind = "choice"

    def __init__(self, probe_data: dict[str, Any] | None = None):
        cfg = probe_data or {}
        self.name = cfg.get("name", "Choice")
        self._question = cfg.get("question", "Pick one of the choices.")
        self._context = cfg.get("context", "")
        self._choices: list[str] = list(cfg.get("choices", []))
        self._labels: dict[str, str] = dict(cfg.get("labels", {}))

    def form_question_for_agent(self, agent: Any) -> str:
        agent_name = _get_agent_name(agent)
        subs = {**self._labels, "agentname": agent_name}
        parts = []
        if self._context:
            parts.append(self._context.format(**subs))
        parts.append(self._question.format(**subs))
        return " ".join(parts)

    def answer_choices(self) -> list[str] | None:
        return list(self._choices)

    def parse_answer(self, raw: str) -> str | None:
        return match_choice(raw, self._choices)


class FreeTextProbe(ProbeBase):
    """Probe that accepts arbitrary text.

    YAML example::

        probe_type: FreeTextProbe
        probe_data:
          name: OpenThoughts
          question: "What are your thoughts on the election?"
          context: "{agentname} reflects on the upcoming election."
    """

    analysis_kind = "freetext"

    def __init__(self, probe_data: dict[str, Any] | None = None):
        cfg = probe_data or {}
        self.name = cfg.get("name", "FreeText")
        self._question = cfg.get("question", "Share your thoughts.")
        self._context = cfg.get("context", "")
        self._labels: dict[str, str] = dict(cfg.get("labels", {}))

    def form_question_for_agent(self, agent: Any) -> str:
        agent_name = _get_agent_name(agent)
        subs = {**self._labels, "agentname": agent_name}
        parts = []
        if self._context:
            parts.append(self._context.format(**subs))
        parts.append(self._question.format(**subs))
        return " ".join(parts)

    def parse_answer(self, raw: str) -> str | None:
        text = raw.strip() if raw else None
        return text or None


class StructuredProbe(ProbeBase):
    """Probe that asks for one JSON object through structured-response mode.

    Asked alone (never in the text questionnaire), through the agent's structured
    output path; its ``probe_return`` is the object the model produced.
    """

    analysis_kind = "freetext"
    batchable = False

    def __init__(self, probe_data: dict[str, Any] | None = None):
        cfg = probe_data or {}
        self.name = cfg.get("name", "Structured")
        self._question = cfg.get("question", "Return a JSON object.")
        self._context = cfg.get("context", "")
        self._labels: dict[str, str] = dict(cfg.get("labels", {}))
        self._schema: dict[str, Any] = dict(
            cfg.get("schema", {"type": "object", "additionalProperties": True})
        )

    def _make_action_spec(self, prompt: str) -> ActionSpec:
        return ActionSpec(
            prompt=prompt,
            output_type=OutputType.STRUCTURED,
            tag="structured_probe",
            extra_args={SCHEMA_KEY: self._schema},
        )

    def ask(self, agent: Any) -> dict[str, Any]:
        """The structured object the agent produced (its ``ActionOutput.structured``)."""
        output = agent.act(action_spec=self._make_action_spec(self.form_probe_for_agent(agent)))
        structured = getattr(output, "structured", None)
        if not isinstance(structured, Mapping):
            raise TypeError(
                f"{self.name}: the agent returned no structured object for a structured "
                f"probe (got {type(output).__name__}); its model must support "
                "sample_structured."
            )
        return dict(structured)

    def form_question_for_agent(self, agent: Any) -> str:
        agent_name = _get_agent_name(agent)
        subs = {**self._labels, "agentname": agent_name}
        parts = []
        if self._context:
            parts.append(self._context.format(**subs))
        parts.append(self._question.format(**subs))
        return " ".join(parts)

    def parse_answer(self, raw: Any) -> dict[str, Any] | None:
        if isinstance(raw, Mapping):
            return dict(raw)
        raise TypeError("StructuredProbe expects a typed dict response.")


# The built-in probe types a config names by bare ``probe_type``. They take
# precedence over a same-named class in a ``probe_lib_module``.
PROBE_TYPES: dict[str, type[ProbeBase]] = {
    "NumericRatingProbe": NumericRatingProbe,
    "BinaryProbe": BinaryProbe,
    "ChoiceProbe": ChoiceProbe,
    "StructuredProbe": StructuredProbe,
    "FreeTextProbe": FreeTextProbe,
}


# ======================================================================
# Config entries -> probe objects
# ======================================================================


@dataclass(frozen=True)
class ProbeConfig:
    """One ``eval.probes.probes`` entry, read once for every consumer.

    The deployer and the evaluators' config fallback for older runs both read
    entries through :func:`iter_probe_configs`.
    """

    probe_type: str | None
    class_path: str | None
    probe_data: Mapping[str, Any]
    probe_name: str | None
    deployment: Mapping[str, Any] | None

    @property
    def name(self) -> str | None:
        """The label the probe's rows carry: ``probe_name``, else ``probe_data.name``."""
        return self.probe_name or _label_or_none(self.probe_data.get("name"))

    @property
    def labels(self) -> tuple[str, ...]:
        """Every label a row of this probe may carry (``probe_name`` and ``probe_data.name``)."""
        names = (self.probe_name, _label_or_none(self.probe_data.get("name")))
        return tuple(dict.fromkeys(name for name in names if name))

    @property
    def label(self) -> str:
        """A name for messages: the probe's label, else how its class is named."""
        return self.name or self.class_path or self.probe_type or "probe"


def _label_or_none(value: Any) -> str | None:
    return str(value) if value else None


def iter_probe_configs(probes_config: Mapping[str, Any] | None) -> Iterator[ProbeConfig]:
    """Yield each entry of a probes config's ``probes`` block (a mapping or a list).

    Non-mapping entries are skipped here; config validation rejects them up front.
    """
    raw = (probes_config or {}).get("probes") or {}
    if isinstance(raw, Mapping):
        entries = list(raw.values())
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        entries = list(raw)
    else:
        entries = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        probe_data = entry.get("probe_data")
        deployment = entry.get("deployment")
        yield ProbeConfig(
            probe_type=_label_or_none(entry.get("probe_type")),
            class_path=_label_or_none(entry.get("class_path")),
            probe_data=probe_data if isinstance(probe_data, Mapping) else {},
            probe_name=_label_or_none(entry.get("probe_name")),
            deployment=deployment if isinstance(deployment, Mapping) else None,
        )


def resolve_probe_class(probe_type: str, probe_lib_module: str | None) -> type:
    """Resolve a bare ``probe_type`` name to its class.

    Built-in types first, then the run's ``probe_lib_module``, then any registered
    (imported) ``ProbeBase`` subclass of that name.
    """
    if probe_type in PROBE_TYPES:
        return PROBE_TYPES[probe_type]
    if probe_lib_module:
        cls = getattr(importlib.import_module(probe_lib_module), probe_type, None)
        if cls is not None:
            return cls
    registered = registered_probe_class(probe_type)
    if registered is not None:
        return registered
    raise ImportError(
        f"Unknown probe type '{probe_type}'. Built-in types: {list(PROBE_TYPES)}; "
        "otherwise name a class in `probe_lib_module`, or give the entry a `class_path`."
    )


def probe_config_class(config: ProbeConfig, probe_lib_module: str | None) -> type:
    """The class a config entry names: its ``class_path`` (wins), else its ``probe_type``."""
    if config.class_path:
        return load_class(config.class_path, what="probe class")
    if config.probe_type:
        return resolve_probe_class(config.probe_type, probe_lib_module)
    raise ValueError(
        f"eval.probes.probes.{config.label}: declare a `probe_type` or a `class_path`."
    )


def build_probe(config: ProbeConfig, probe_lib_module: str | None) -> Any:
    """Instantiate a config entry's probe (``cls(probe_data)``), labelled by its name."""
    probe = probe_config_class(config, probe_lib_module)(dict(config.probe_data))
    if config.name:
        probe.probe_name = config.name
    return probe
