"""Backend app base class and action infrastructure for simulations.

Provides the shared backend action infrastructure for environment backends.
"""

import abc
import contextlib
import dataclasses
import datetime
import functools
import inspect
import logging
import re
import threading
import types
import typing
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextvars import ContextVar
from typing import Any, Literal, get_type_hints

import docstring_parser
import termcolor

from silisocs.environments.backends.event_semantics import (
    EventSemantics,
    resolve_event_semantics,
)
from silisocs.exceptions import ActionError, BackendError
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from silisocs.runtime.types import (
    RUNTIME_AGENT_PARAM,
    RUNTIME_OWNED_ACTION_PARAMS,
    SYSTEM_ACTOR,
    ActionOutput,
)

_LOGGER = logging.getLogger(__name__)
# Reserved checkpoint-payload key holding the committed-events mirror, written
# beside a backend's own get_state() by BackendApp.checkpoint_state().
COMMITTED_EVENTS_KEY = "committed_events"
_ACTION_LOG_SCOPES: ContextVar[tuple[list[bool], ...]] = ContextVar(
    "silisocs_action_log_scopes", default=()
)
# While replaying logged actions (checkpoint restore): ``(original_episode,)``.
_REPLAY_EPISODE: ContextVar[tuple[int | None] | None] = ContextVar(
    "silisocs_replay_episode", default=None
)


@dataclasses.dataclass(frozen=True)
class VisualizerSpec:
    """How a backend's optional read-only visualizer is served.

    Every field is optional; declare the delivery path(s) your viewer has:

    ``app_factory`` (``"module:function"``) names a callable taking a
    :class:`~silisocs.environments.backends.viewer.ViewerSource` (the run
    directory, the game master, and its database if it has one) and returning
    an ASGI app. Studio mounts it in-process: same origin, no subprocess, no
    port, no readiness race. This is the path every shipped visualizer takes,
    and the only one a backend without a database (an in-memory backend
    rendering from checkpoints or event logs; ``requires_database=False``) can
    use.

    ``module``/``env_var``/``default_port``/``port_env`` describe the standalone
    ``python -m <module>`` server: ``env_var`` names the database it opens and
    ``port_env`` (default ``SILISOCS_VIEWER_PORT``) overrides ``default_port``.
    :func:`~silisocs.environments.backends.viewer.run_standalone` serves an
    ``app_factory`` that way; ``module`` is also the fallback Studio launches for
    a viewer that is not an ASGI app.
    """

    env_var: str | None = None
    module: str | None = None
    default_port: int | None = None
    port_env: str = "SILISOCS_VIEWER_PORT"
    app_factory: str | None = None
    requires_database: bool = True


@dataclasses.dataclass(frozen=True)
class ActionResult:
    """Result of an action that needs to describe its commit or logged payload."""

    message: str
    committed: bool = True
    data: Mapping[str, Any] | None = None


# --------------------------------------------------------------------------- #
# Constants & Types
# --------------------------------------------------------------------------- #

_DATE_FORMAT = "%Y-%m-%d %H:%M"

_ARGUMENT_REGEX = re.compile(r"(?P<param>\w+):\s*(?P<value>[^\n]+)")

ParserFunc = Callable[[str], Any]

_ACTION_PROPERTY = "__app_action__"

COLOR_TYPE = (
    Literal[
        "black",
        "grey",
        "red",
        "green",
        "yellow",
        "blue",
        "magenta",
        "cyan",
        "light_grey",
        "dark_grey",
        "light_red",
        "light_green",
        "light_yellow",
        "light_blue",
        "light_magenta",
        "light_cyan",
        "white",
    ]
    | None
)


# --------------------------------------------------------------------------- #
# Literal / Argument Parsing Helpers
# --------------------------------------------------------------------------- #


def parse_literal(literal_type: type) -> ParserFunc:
    """Parse a literal type."""

    def _parse(value: str) -> Any:
        literal_values = typing.get_args(literal_type)
        if value in literal_values:
            return value
        raise ValueError(f"'{value}' is not a valid literal value for {literal_type}")

    return _parse


def _parse_bool(text: str) -> bool:
    lowered = text.strip().lower()
    if lowered in {"true", "yes", "1"}:
        return True
    if lowered in {"false", "no", "0"}:
        return False
    raise ValueError(f"'{text}' is not a boolean")


_ARGUMENT_PARSERS: dict[Any, ParserFunc] = {
    datetime.datetime: lambda date: datetime.datetime.strptime(date, _DATE_FORMAT),  # noqa: DTZ007
    bool: _parse_bool,
}


def _parse_scalar(kind: Any, text: str) -> Any:
    """Parse ``text`` as one non-container type (``Literal`` included)."""
    if typing.get_origin(kind) is Literal:
        return parse_literal(kind)(text)
    return _ARGUMENT_PARSERS.get(kind, kind)(text)


def _parse_list(kind: Any, text: str) -> list[Any]:
    """Parse comma-separated ``text`` as ``list[item_type]``."""
    (item_kind,) = typing.get_args(kind) or (str,)
    return [_parse_scalar(item_kind, item.strip()) for item in text.split(",")]


# --------------------------------------------------------------------------- #
# @app_action Decorator
# --------------------------------------------------------------------------- #


def _require_annotated_parameters(fn: Callable[..., Any], signature: inspect.Signature) -> None:
    """Reject an ``@app_action`` parameter with no type annotation.

    ``ActionDescriptor.from_method`` falls back to ``Any`` for an unannotated
    parameter, which silently degrades to a bare "string" in the generated tool
    schema and to an unparseable argument in generic mode. That is a defect in
    the backend, not something a run can legitimately continue past, so it fails
    at class-definition time where the mistake is.
    """
    unannotated = [
        name
        for name, param in signature.parameters.items()
        if name != "self"
        and param.annotation is inspect.Parameter.empty
        and param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    ]
    if unannotated:
        raise TypeError(
            f"@app_action '{fn.__qualname__}' has unannotated parameter(s): "
            f"{', '.join(unannotated)}. Every action parameter needs a type annotation — "
            "tool schemas and generic-mode argument parsing are derived from it."
        )


def app_action(
    method: Callable[..., Any] | None = None,
    *,
    selectable_name: str | None = None,
    description: str | None = None,
    log: bool = True,
    log_as: str | None = None,
    tags: Sequence[str] = (),
    fields: Mapping[str, str | Sequence[str]] | None = None,
):
    """Mark BackendApp methods as callable actions.

    Decorated methods become discoverable via BackendApp.actions() and can be
    invoked through BackendApp.invoke_action().
    """

    def _decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        signature = inspect.signature(fn)
        _require_annotated_parameters(fn, signature)
        required_params = [
            name
            for name, param in signature.parameters.items()
            if param.default == inspect.Parameter.empty and name != "self"
        ]
        fn_any = typing.cast(Any, fn)
        fn_any.__app_action__ = True
        fn_any.__required_params__ = required_params
        fn_any.__action_selectable_name__ = selectable_name
        fn_any.__action_description_override__ = description
        fn_any.__action_log__ = bool(log)
        fn_any.__action_log_as__ = log_as
        fn_any.__action_tags__ = tuple(dict.fromkeys(str(tag) for tag in tags if str(tag)))
        fn_any.__action_fields__ = {
            str(name): (
                (paths,)
                if isinstance(paths, str)
                else tuple(dict.fromkeys(str(path) for path in paths if str(path)))
            )
            for name, paths in dict(fields or {}).items()
            if str(name)
        }
        return fn

    if method is not None:
        return _decorate(method)
    return _decorate


class ActionArgumentError(ActionError):
    """An error that is raised when argument parsing fails."""


def is_action_rejection(exc: BaseException) -> bool:
    """Whether ``exc`` is a deliberate, agent-facing rejection of an action.

    The rule: any ``ActionError``, or a plain ``ValueError`` (exactly that type —
    ``raise ValueError("...")`` is the idiom a backend author reaches for).
    ValueError *subclasses* (``JSONDecodeError``, ``UnicodeError``, ...) come from
    library code and signal bugs, so they count as unexpected errors.
    """
    return isinstance(exc, ActionError) or type(exc) is ValueError


def record_unexpected_action_error(action_name: str, exc: Exception) -> None:
    """Log and count a non-ActionError escaping a backend action.

    The counted boundary for ``backend_action_errors``: the invoke layer calls it
    for every action. A dispatcher that calls action methods directly (outside
    ``invoke_action_detailed``) should call this and then RE-RAISE, so an
    unexpected failure is counted and never disguised as a friendly message.
    """
    _LOGGER.exception("Backend action '%s' raised unexpectedly: %s", action_name, exc)
    SimMetricsCollector.get().increment_counter("backend_action_errors")


def _record_argument_parse_failure(
    action_name: str, parameter_name: str, value: str, exc: Exception
) -> None:
    """Log and count an action argument the declared parameter type could not parse.

    Its own counter, NOT ``action_parse_failures``: nothing is dropped here. The
    raw string is passed through and the action still executes, so counting it as
    "actions dropped as unparseable" overstated how much of the run was lost.
    """
    _LOGGER.warning(
        "Action '%s' argument '%s'=%r did not parse as its declared type (%s); "
        "passing the raw string through.",
        action_name,
        parameter_name,
        value,
        exc,
    )
    SimMetricsCollector.get().increment_counter("action_argument_coercion_failures")


def is_runtime_owned_parameter(name: str) -> bool:
    """Return whether a backend action parameter is supplied by the runtime."""
    return name in RUNTIME_OWNED_ACTION_PARAMS


# --------------------------------------------------------------------------- #
# Parameter Dataclass
# --------------------------------------------------------------------------- #


@dataclasses.dataclass(frozen=True)
class Parameter:
    """A parameter for an action."""

    name: str
    kind: Any
    description: str | None
    required: bool

    def value_from_text(self, text: str):
        """Parse a value from a string."""
        if text == "" and not self.required:
            return None
        origin = typing.get_origin(self.kind)
        if origin is None or origin is Literal:
            return _parse_scalar(self.kind, text)
        if origin in (typing.Union, types.UnionType):
            return self.parse_union_type(text, typing.get_args(self.kind))
        if origin is list:
            return _parse_list(self.kind, text)
        raise ValueError(
            f"Unsupported parameter type {self.kind!r} for {self.name!r} "
            "(supported: str, int, float, bool, Literal, list, and Optional/Union of these)"
        )

    def parse_union_type(self, value: str, types: tuple[type, ...]) -> Any:
        """Parse a value from a string, trying each non-None type in the union."""
        for t in types:
            if t is type(None):
                continue
            try:
                if typing.get_origin(t) is list:
                    return _parse_list(t, value)
                return _parse_scalar(t, value)
            except (TypeError, ValueError):
                continue
        raise ValueError(f"Cannot parse '{value}' as any of {types}")


# --------------------------------------------------------------------------- #
# ActionDescriptor Dataclass
# --------------------------------------------------------------------------- #


@dataclasses.dataclass(frozen=True)
class ActionDescriptor:
    """Represents an action that can be invoked on a backend app."""

    name: str
    selectable_name: str
    description: str
    parameters: Sequence[Parameter]
    log: bool
    log_as: str
    tags: tuple[str, ...]
    fields: Mapping[str, tuple[str, ...]]

    @property
    def agent_visible_parameters(self) -> Sequence[Parameter]:
        """Parameters an agent may provide in a tool call or generic action."""
        return [p for p in self.parameters if not is_runtime_owned_parameter(p.name)]

    @classmethod
    def from_method(cls, method):
        """Create an ActionDescriptor from a method."""
        doc = docstring_parser.parse(method.__doc__)
        description = f"{doc.short_description}\n{doc.long_description or ''}"
        description_override = getattr(method, "__action_description_override__", None)
        if description_override:
            description = str(description_override)
        signature = inspect.signature(method)
        type_hints = get_type_hints(method)

        method_parameters = []
        for name, param in signature.parameters.items():
            if name == "self":
                continue
            param_type = type_hints.get(name, Any)
            required = param.default == inspect.Parameter.empty
            param_description = next(
                (p.description for p in doc.params if p.arg_name == name), None
            )
            method_parameters.append(Parameter(name, param_type, param_description, required))

        return cls(
            name=method.__name__,
            selectable_name=str(
                getattr(method, "__action_selectable_name__", None) or method.__name__
            ),
            description=description,
            parameters=method_parameters,
            log=bool(getattr(method, "__action_log__", True)),
            log_as=str(getattr(method, "__action_log_as__", None) or method.__name__),
            tags=tuple(getattr(method, "__action_tags__", ())),
            fields=dict(getattr(method, "__action_fields__", {})),
        )


@functools.cache
def _class_action_descriptors(cls: type) -> tuple[ActionDescriptor, ...]:
    """Build a backend class's action descriptors once (docstring + type-hint parsing)."""
    return tuple(
        ActionDescriptor.from_method(method)
        for _, method in inspect.getmembers(cls, predicate=inspect.isfunction)
        if hasattr(method, _ACTION_PROPERTY)
    )


@functools.cache
def _authored_text_paths(cls: type) -> tuple[str, ...]:
    """Payload paths of the text a backend's actions author, from its event semantics.

    Every semantic field named ``<namespace>.text`` (``content.text``,
    ``communication.text``, ...) counts, so the committed-events text filter reads
    what the backend class declares rather than a list of payload keys here.
    """
    fields = resolve_event_semantics("", cls).fields
    return tuple(
        dict.fromkeys(
            path
            for name, paths in fields.items()
            if name.rpartition(".")[2] == "text"
            for path in paths
        )
    )


def _payload_text(data: Mapping[str, Any], paths: Sequence[str]) -> str:
    """Join the values found at dotted ``paths`` in an event payload."""
    found: list[str] = []
    for path in paths:
        value: Any = data
        for part in path.split("."):
            value = value.get(part) if isinstance(value, Mapping) else None
        if value not in (None, ""):
            found.append(str(value))
    return " ".join(found)


# --------------------------------------------------------------------------- #
# BackendApp Base Class
# --------------------------------------------------------------------------- #


class BackendApp(metaclass=abc.ABCMeta):
    """Base class for environment backends that agents can interact with.

    Extend this class and decorate any method that should be callable from the
    simulation with ``@app_action``. The base contract is intentionally
    domain-neutral: apps expose callable actions, can provide observations, and
    may opt into a generic initialization hook. Social backends layer timeline
    behavior on top through :class:`SocialBackendApp`.
    """

    action_logger: Any = None
    # Optional EventLogger for exposure_events.jsonl (what each agent SAW). Wired
    # by build_game_master_backend next to action_logger; None if the run isn't logging
    # exposures. See environments/gm/components/social_media/observe.py.
    exposure_logger: Any = None
    # Optional EventLogger for harness_events.jsonl (per-call detail of harness-agent
    # tool loops). Wired by build_game_master_backend next to action_logger; read by the harness
    # Tool Bridge and the harness resolve component. None for runs without harness agents.
    harness_logger: Any = None
    # Every event logger the backend owns, by attribute: set_episode_index stamps
    # each one, so every row the backend writes carries the engine's episode. A
    # backend adding a logger extends this tuple; nothing else stamps loggers.
    episode_loggers: typing.ClassVar[tuple[str, ...]] = (
        "action_logger",
        "exposure_logger",
        "harness_logger",
    )
    _log_color: COLOR_TYPE = "blue"

    # Checkpoint capability contract (see docs/configuration.md#checkpointing).
    # ``provides_checkpoint_state``: get_state/set_state round-trip authoritative
    # state, so a checkpoint restores this backend directly from its snapshot.
    # Backends that leave it False (e.g. live external servers) must rely on a
    # configured ``sim.checkpoint.restore`` strategy instead. Action-event replay
    # is one such strategy: a backend opts in by declaring ``replay_mapper`` below
    # (or registering one for its backend_type, runtime/checkpointing/replay_mappers.py).
    # Declared on the base (not left to each subclass), so every read is a plain
    # attribute access: `backend.provides_checkpoint_state`, never a getattr default.
    provides_checkpoint_state: typing.ClassVar[bool] = False
    # Opt-in guarantee that restoring a checkpoint creates an independent world
    # instead of reconnecting to, mutating, or replaying into shared external
    # state. Branch planners use this capability, not backend type names.
    supports_checkpoint_branching: typing.ClassVar[bool] = False
    visualizer: typing.ClassVar[VisualizerSpec | None] = None
    # Optional aggregate semantics for shared or externally declared event
    # shapes: an EventSemantics instance or the portable {roles, fields, labels}
    # mapping. Most backends declare tags and fields directly on each
    # @app_action; decorator declarations MERGE with this (declared wins per
    # entry), so a subclass adding a tagged action extends the semantics.
    event_semantics: typing.ClassVar[
        Mapping[str, Mapping[str, Sequence[str]]] | EventSemantics | None
    ] = None
    # Labels this class logs that change no replayable state (reads, setup rows,
    # the finish no-op). Declare only your own: the replay restore strategy skips
    # every label in replay_skipped_labels() (the union over the class's MRO)
    # before a replay mapper sees the row.
    non_replayable_labels: typing.ClassVar[frozenset[str]] = frozenset({"finish_action_episode"})
    # Replay opt-in for the built-in action-event replay restore strategy: a plain
    # function ``(label, data) -> ActionOutput | None`` mapping one logged event to
    # the action that redoes it (declare with ``staticmethod``). Subclasses inherit it.
    replay_mapper: typing.ClassVar[
        "staticmethod[[str, Mapping[str, Any]], ActionOutput | None] | None"
    ] = None

    @classmethod
    def replay_skipped_labels(cls) -> frozenset[str]:
        """Return every ``non_replayable_labels`` declared by this class and its bases."""
        return frozenset().union(*(vars(k).get("non_replayable_labels", ()) for k in cls.__mro__))

    def __init__(self) -> None:
        self._enabled_actions: set[str] | None = None
        self._excluded_actions: set[str] = set()
        # Config-driven agent-facing action aliases: canonical method name ->
        # [agent-facing names], first is the displayed selectable name. Empty by
        # default (agents see canonical/decorator names). See set_action_aliases.
        self._action_aliases: dict[str, list[str]] = {}

    @abc.abstractmethod
    def name(self) -> str:
        """Return the name of the app."""
        raise NotImplementedError

    @abc.abstractmethod
    def description(self) -> str:
        """Return a description of the app."""
        raise NotImplementedError

    def initialize(self, agent_names: list[str], **kwargs: Any) -> None:
        """Optional generic app setup hook.

        Game-master-owned backend initializers call this only for backends that
        opt into the generic ``app_initialize`` path. Social backends should
        prefer explicit setup helpers consumed by the social backend
        initializer.
        """
        del agent_names, kwargs

    def update(self, *, step: int, agent_names: Sequence[str], context: Any | None = None) -> None:
        """Optional per-step world update hook for backend-owned state."""
        del step, agent_names, context

    def get_state(self) -> dict[str, Any]:
        """Return serializable backend state for checkpoints.

        Only the backend's OWN state: the committed-events mirror is saved beside
        it by :meth:`checkpoint_state`, so no backend writes it.
        """
        return {}

    def set_state(self, state: dict[str, Any]) -> None:
        """Restore backend state from a checkpoint payload (what ``get_state`` returned)."""
        del state

    @typing.final
    def checkpoint_state(self) -> dict[str, Any]:
        """Return the checkpoint payload: :meth:`get_state` plus the committed-events mirror.

        The one entry point a checkpoint uses (never ``get_state`` directly), so
        every snapshot backend round-trips its mirror (labels AND episodes) without
        writing a line for it. The mirror sits under the reserved
        :data:`COMMITTED_EVENTS_KEY`, which ``get_state`` must not use.
        """
        state = dict(self.get_state())
        if COMMITTED_EVENTS_KEY in state:
            raise ValueError(
                f"{type(self).__name__}.get_state() returned the reserved key "
                f"{COMMITTED_EVENTS_KEY!r}: the committed-events mirror is checkpointed "
                "for you by checkpoint_state(); drop it from get_state()."
            )
        state[COMMITTED_EVENTS_KEY] = self._committed_events_state()
        return state

    @typing.final
    def restore_checkpoint_state(self, state: Mapping[str, Any]) -> None:
        """Restore a :meth:`checkpoint_state` payload: :meth:`set_state`, then the mirror.

        The mirror is restored before ``set_state`` (so a replaying backend can
        read the history it re-executes through :meth:`iter_committed_events`) and
        again after it (so actions re-fired during that replay leave the mirror
        exactly as checkpointed).
        """
        if not isinstance(state, Mapping):
            raise TypeError(f"{type(self).__name__} checkpoint state must be a mapping.")
        own_state = dict(state)
        events = own_state.pop(COMMITTED_EVENTS_KEY, None)
        self._restore_committed_events(events)
        self.set_state(own_state)
        self._restore_committed_events(events)

    def observe(
        self, actor_name: str, *, step: int | None = None, flow_tag: str = "default"
    ) -> str:
        """Return a domain-specific observation string for an actor.

        The ``app_observation`` component calls it with the current episode ``step``
        and the actor's ``flow_tag``. An override declares any extra keyword params it
        reads (e.g. ``limit``); the component forwards its config ``params`` to them
        and refuses, at build, a param the signature does not declare.
        """
        del actor_name, step, flow_tag
        return ""

    def shutdown(self) -> None:
        """Release held resources (threads, connections) at run end; safe to call twice."""

    @property
    def state_lock(self) -> threading.RLock:
        """Reentrant lock the framework holds around every action and generic ``observe()``.

        Created lazily so no subclass constructor has to change; backend authors
        never need to take it themselves.
        """
        lock = self.__dict__.get("_state_lock")
        if lock is None:
            lock = self.__dict__.setdefault("_state_lock", threading.RLock())
        return lock

    def set_episode_index(self, step: int) -> None:
        """Stamp the engine's episode ``step`` on every logger in :attr:`episode_loggers`.

        The one episode-stamping seam: the engine calls it at each step boundary
        and interventions (which fire before the step) through
        ``InterventionContext.stamp_episode``.
        """
        for attr in self.episode_loggers:
            event_logger = getattr(self, attr, None)
            if event_logger is not None:
                event_logger.episode_idx = int(step)

    @property
    def episode_index(self) -> int | None:
        """The stamped episode index, or ``None`` before stamping (or with no logger)."""
        episode = getattr(self.action_logger, "episode_idx", None)
        return None if episode is None else int(episode)

    def current_episode(self) -> int:
        """The engine's current episode index (:attr:`episode_index`), 0 when unstamped.

        The seam turn-structured backends and observe components use to key
        per-round state without holding their own step counter.
        """
        return self.episode_index or 0

    def _print(
        self,
        entry: str,
        emoji: str = "",
        color: COLOR_TYPE = None,
    ) -> None:
        formatted_entry = f"{emoji} {entry}" if emoji else entry
        print(termcolor.colored(formatted_entry, color or self._log_color))

    def _emit_event_log(self, message: str, *, event_type: str) -> None:
        """Emit a typed backend event to the action logger, when one is configured.

        Message-shaped and unstructured: use it for narration a human reads. An
        action an agent took is a committed event — log it with
        :meth:`log_event` so analysis can attribute and group it.
        """
        log_fn = getattr(self.action_logger, "log", None)
        if callable(log_fn):
            log_fn({"event_type": event_type, "message": message})

    def log_event(self, source_user: str, label: str, data: Mapping[str, Any]) -> None:
        """Record a committed event outside an ``@app_action`` (setup, seeding, a direct commit).

        Invoked actions are logged for you; this is the public seam for every
        other commit point (an initializer's setup rows, a dispatcher that
        bypasses invoke). Same semantics as the internal :meth:`_log_action_event`.
        """
        self._log_action_event(source_user, label, dict(data))

    def _log_action_event(self, source_user: str, label: str, data: dict[str, Any]) -> None:
        """Record a committed action event: mirror it in memory and persist to disk.

        This is the single commit point for the committed-only action log — call it
        (or the public :meth:`log_event`) only on an action's success path (never
        after a swallowed error or an idempotent no-op). Both the on-disk ``action_events.jsonl`` and the in-memory
        mirror (:meth:`iter_committed_events`) get exactly one record per committed
        action, so the mirror is a lock-free runtime read path over the same events
        scenario code (routers, interventions, committed-counting policies) would
        otherwise have to scrape from the log file.

        ``label`` names the action (match the ``@app_action`` name) and
        ``source_user`` the actor: the structure every generic panel groups and
        attributes by, which is why this lives on the domain-neutral base rather
        than on the social subclass.
        """
        for scope in _ACTION_LOG_SCOPES.get():
            scope[0] = True
        replay = _REPLAY_EPISODE.get()
        self._committed_event_log().append(
            {
                "label": label,
                "source_user": source_user,
                "episode": replay[0] if replay else self.episode_index,
                "data": dict(data),
            }
        )
        # A replayed action is already in action_events.jsonl: writing it again
        # would duplicate the row on every resume.
        if self.action_logger and replay is None:
            self.action_logger.log({"source_user": source_user, "label": label, "data": data})

    @contextlib.contextmanager
    def replaying(self, episode: int | None) -> Iterator[None]:
        """Re-execute already-logged actions (checkpoint replay) without re-logging them.

        Inside the block, committed actions update the in-memory mirror, stamped
        with their original ``episode``, but write nothing to the action log.
        """
        token = _REPLAY_EPISODE.set((episode,))
        try:
            yield
        finally:
            _REPLAY_EPISODE.reset(token)

    def _committed_event_log(self) -> list[dict[str, Any]]:
        """Return the in-memory committed-events mirror, created lazily on first use.

        Lazy so no subclass constructor has to change. The fast path is a plain
        attribute read; first use falls back to ``dict.setdefault``, which is atomic
        under the GIL, so two concurrent first-ever turns share one list instead of
        racing to install (and lose) separate ones. After init, ``list.append`` is
        atomic and readers iterate a snapshot, so the mirror needs no lock.
        """
        log = self.__dict__.get("_committed_events")
        if log is None:
            log = self.__dict__.setdefault("_committed_events", [])
        return log

    def iter_committed_events(
        self,
        *,
        labels: Collection[str] | None = None,
        agent: str | None = None,
        since_episode: int | None = None,
        before_episode: int | None = None,
        text_contains_any: Collection[str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Iterate committed action events (commit order) matching every given filter.

        Each record is ``{label, source_user, episode, data}`` — one per committed
        action. The mirror reflects the on-disk log exactly, so system/bookkeeping
        labels (``init_*``, recsys events) appear too; pass ``labels`` to scope to
        agent actions. In multi-GM runs the mirror is per-backend (per game master),
        matching the per-GM ``action_events.jsonl`` isolation.

        Filters are conjunctive: ``labels`` keeps listed labels; ``agent`` keeps one
        ``source_user``; ``since_episode``/``before_episode`` bound the episode
        (inclusive lower, exclusive upper — an unstamped ``episode is None`` event is
        excluded whenever either bound is set); ``text_contains_any`` keeps events
        whose authored text contains a needle (case-insensitive) — the payload paths
        of every ``*.text`` semantic field the class declares (``content.text``,
        ``communication.text``, ...), so a backend declaring none never matches. Yielded records are copies (mutating one — including
        its ``data`` — does not touch the mirror). Iteration is commit order, which is
        scheduling-dependent under concurrent turns, so don't rely on it for ordering.
        """
        for event in self._iter_matching_committed_events(
            labels=labels,
            agent=agent,
            since_episode=since_episode,
            before_episode=before_episode,
            text_contains_any=text_contains_any,
        ):
            yield {**event, "data": dict(event.get("data") or {})}

    def _iter_matching_committed_events(
        self,
        *,
        labels: Collection[str] | None,
        agent: str | None,
        since_episode: int | None,
        before_episode: int | None,
        text_contains_any: Collection[str] | None,
    ) -> Iterator[dict[str, Any]]:
        """Yield mirror events (no per-row copy) matching every given filter.

        Shared filter core for :meth:`iter_committed_events` (which copies each
        yielded record) and :meth:`count_committed_events` (which only counts, so it
        skips the copy). Iterates the same lock-free snapshot (``tuple(...)``).
        """
        label_set = None if labels is None else {str(x) for x in labels}
        needles = None if not text_contains_any else [str(x).lower() for x in text_contains_any]
        text_paths = _authored_text_paths(type(self)) if needles else ()
        for event in tuple(self._committed_event_log()):
            if label_set is not None and str(event.get("label", "")) not in label_set:
                continue
            if agent is not None and str(event.get("source_user", "")) != str(agent):
                continue
            episode = event.get("episode")
            if since_episode is not None and (episode is None or episode < since_episode):
                continue
            if before_episode is not None and (episode is None or episode >= before_episode):
                continue
            if needles is not None:
                text = _payload_text(event.get("data") or {}, text_paths).lower()
                if not any(needle in text for needle in needles):
                    continue
            yield event

    def count_committed_events(
        self,
        *,
        labels: Collection[str] | None = None,
        agent: str | None = None,
        since_episode: int | None = None,
        before_episode: int | None = None,
        text_contains_any: Collection[str] | None = None,
    ) -> int:
        """Count committed events matching the filters of :meth:`iter_committed_events`.

        With no ``labels`` filter this includes every committed row, including
        control-tagged actions such as ``finish_action_episode``.
        Fast path: shares the filter core but skips the per-row copy
        ``iter_committed_events`` makes, since a count never exposes the records.
        """
        return sum(
            1
            for _ in self._iter_matching_committed_events(
                labels=labels,
                agent=agent,
                since_episode=since_episode,
                before_episode=before_episode,
                text_contains_any=text_contains_any,
            )
        )

    def _committed_events_state(self) -> list[dict[str, Any]]:
        """Snapshot the committed-events mirror (written by :meth:`checkpoint_state`).

        The snapshot round-trip is the only way to restore an EXACT mirror (correct
        labels + episodes), so every snapshot backend gets it from the checkpoint
        wrapper. A backend restored purely by action-event replay instead rebuilds
        mirror *content* as the log path re-fires, but only for replayable labels and
        with episodes reflecting the replay.
        """
        return [
            {**event, "data": dict(event.get("data") or {})}
            for event in self._committed_event_log()
        ]

    def _restore_committed_events(self, events: Any) -> None:
        """Replace the committed-events mirror from a checkpoint payload."""
        log = self._committed_event_log()
        log.clear()
        if events:
            log.extend(dict(event) for event in events if isinstance(event, Mapping))

    def actions(self) -> Sequence[ActionDescriptor]:
        """Return this app's callable actions."""
        actions = self._all_actions()
        if self._enabled_actions is not None:
            actions = [
                action
                for action in actions
                if self._action_matches_filter(action, self._enabled_actions)
            ]
        if self._excluded_actions:
            actions = [
                action
                for action in actions
                if not self._action_matches_filter(action, self._excluded_actions)
            ]
        return actions

    @classmethod
    def declared_action_catalog(cls) -> list[dict[str, Any]]:
        """Describe class-declared actions without constructing a backend.

        This is the read-only introspection seam used by config editors and
        documentation generators. Runtime filters and instance-specific aliases
        are intentionally absent because no configured instance exists yet.
        """
        return [
            {
                "name": action.name,
                "selectable_name": action.selectable_name,
                "description": action.description.strip(),
                "parameters": [
                    {
                        "name": parameter.name,
                        "required": parameter.required,
                        "kind": str(parameter.kind),
                        "description": parameter.description,
                    }
                    for parameter in action.agent_visible_parameters
                ],
                "log": action.log,
                "log_as": action.log_as,
                "tags": list(action.tags),
                "fields": {name: list(paths) for name, paths in action.fields.items()},
            }
            for action in _class_action_descriptors(cls)
        ]

    def _raw_actions(self) -> list[ActionDescriptor]:
        """Return all declared backend actions with their built-in names."""
        return list(_class_action_descriptors(type(self)))

    def _all_actions(self) -> list[ActionDescriptor]:
        """Return declared actions with config aliases applied (before filtering).

        When ``set_action_aliases`` has been configured, an action's displayed
        ``selectable_name`` is replaced by its first configured agent-facing name,
        so prompts/catalogs present the simplified vocabulary. The canonical
        method name and every configured alias still resolve (see
        ``configured_action_aliases`` and the resolve alias index).
        """
        actions = self._raw_actions()
        if not self._action_aliases:
            return actions
        applied: list[ActionDescriptor] = []
        for action in actions:
            names = self._action_aliases.get(action.name)
            applied.append(
                dataclasses.replace(action, selectable_name=names[0])
                if names and names[0] != action.selectable_name
                else action
            )
        return applied

    def set_action_aliases(self, aliases: Mapping[str, Any] | None) -> None:
        """Configure agent-facing names for backend actions (config-driven rename).

        ``aliases`` maps an existing action (referenced by its canonical method
        name or current selectable name) to either a single new agent-facing name
        (rename) or a list of names (the first is shown to agents; all are
        accepted by the parser). This lets scenario authors simplify the agent
        action vocabulary in YAML without editing backend code. Unknown actions,
        empty names, or names that collide with another action fail loudly.
        """
        if not aliases:
            self._action_aliases = {}
            return
        token_to_canonical: dict[str, str] = {}
        for action in self._raw_actions():
            for token in (action.name, action.selectable_name):
                normalized = str(token).strip().lower()
                if normalized:
                    token_to_canonical[normalized] = action.name
        resolved: dict[str, list[str]] = {}
        new_name_owner: dict[str, str] = {}
        for key, value in dict(aliases).items():
            canonical = token_to_canonical.get(str(key).strip().lower())
            if canonical is None:
                known = sorted({action.name for action in self._raw_actions()})
                raise ValueError(
                    f"action_aliases references unknown action {key!r}. Known actions: {known}."
                )
            names = [value] if isinstance(value, str) else list(value)
            names = [str(name).strip() for name in names if str(name).strip()]
            if not names:
                raise ValueError(f"action_aliases for {key!r} must provide at least one name.")
            self._validate_alias_names(names, canonical, token_to_canonical, new_name_owner)
            resolved[canonical] = names
        self._action_aliases = resolved

    @staticmethod
    def _validate_alias_names(
        names: list[str],
        canonical: str,
        token_to_canonical: dict[str, str],
        new_name_owner: dict[str, str],
    ) -> None:
        """Reject alias names that collide with another action; record ownership."""
        for name in names:
            low = name.lower()
            if token_to_canonical.get(low, canonical) != canonical:
                raise ValueError(f"action_aliases name {name!r} collides with another action.")
            if new_name_owner.get(low, canonical) != canonical:
                raise ValueError(f"action_aliases name {name!r} is assigned to multiple actions.")
            new_name_owner[low] = canonical

    def configured_action_aliases(self) -> list[set[str]]:
        """Return config-defined alias groups for the resolve/alias index.

        Each group unions an action's canonical name, its built-in selectable
        name, and every configured agent-facing alias, so the parser accepts any
        of them regardless of which one the prompt displays. Empty when no
        aliases are configured.
        """
        if not self._action_aliases:
            return []
        raw_by_name = {action.name: action for action in self._raw_actions()}
        groups: list[set[str]] = []
        for canonical, names in self._action_aliases.items():
            group = {canonical, *names}
            descriptor = raw_by_name.get(canonical)
            if descriptor is not None:
                group.add(descriptor.selectable_name)
            groups.append(group)
        return groups

    @staticmethod
    def _action_matches_filter(action: ActionDescriptor, names: set[str]) -> bool:
        return action.name in names or action.selectable_name in names

    def action_aliases(self) -> list[set[str]]:
        """Return groups of synonymous action tokens for per-flow filtering.

        Each group lists tokens that name the same logical action across the
        vocabularies an agent may emit — e.g. the custom-mode domain verb
        (``post``) and the canonical backend method (``create_tweet``). Per-flow
        action filters union these groups so a filter written in either
        vocabulary matches regardless of which synonym the agent uses. Backends
        with no synonyms (the default) return an empty list.
        """
        return []

    def read_actions(self) -> frozenset[str]:
        """Actions this backend declares as reads (its event semantics' ``reads`` role).

        A read changes no state; generic callers (a scripted harness, a dry run) ask
        this instead of guessing from action names.
        """
        return frozenset(resolve_event_semantics("", type(self)).roles.get("reads", ()))

    def action_catalog(self) -> list[dict[str, Any]]:
        """Return a normalized action catalog for prompting/UI/config validation."""
        catalog: list[dict[str, Any]] = []
        for action in self.actions():
            catalog.append(
                {
                    "name": action.name,
                    "selectable_name": action.selectable_name,
                    "description": action.description.strip(),
                    "parameters": [
                        {
                            "name": p.name,
                            "required": p.required,
                            "kind": str(p.kind),
                            "description": p.description,
                        }
                        for p in action.agent_visible_parameters
                    ],
                }
            )
        return catalog

    def set_enabled_actions(self, enabled_actions: Sequence[str] | None) -> None:
        """Restrict actions exposed to prompts/parsers/tool-calling.

        If ``enabled_actions`` is None, all actions are exposed.
        """
        self.set_action_filters(
            enabled_actions=enabled_actions, excluded_actions=self._excluded_actions
        )

    def set_excluded_actions(self, excluded_actions: Sequence[str] | None) -> None:
        """Remove actions from prompts/parsers/tool-calling."""
        self.set_action_filters(
            enabled_actions=self._enabled_actions, excluded_actions=excluded_actions
        )

    def set_action_filters(
        self,
        *,
        enabled_actions: Collection[str] | None,
        excluded_actions: Collection[str] | None = None,
    ) -> None:
        """Configure backend action allow/deny lists.

        Action names may be canonical backend method names or selectable aliases.
        Unknown names and contradictory allow/deny filters fail loudly.
        """
        enabled = self._normalize_action_filter(enabled_actions)
        excluded = self._normalize_action_filter(excluded_actions) or set()

        self._validate_action_filter(enabled, "enabled")
        self._validate_action_filter(excluded, "excluded")

        if enabled is not None and excluded:
            conflicts = [
                action.selectable_name
                for action in self._all_actions()
                if self._action_matches_filter(action, enabled)
                and self._action_matches_filter(action, excluded)
            ]
            if conflicts:
                raise ValueError(
                    "Actions cannot be both enabled and excluded: " + ", ".join(sorted(conflicts))
                )

        self._enabled_actions = enabled
        self._excluded_actions = excluded

    @staticmethod
    def _normalize_action_filter(actions: Collection[str] | None) -> set[str] | None:
        if actions is None:
            return None
        return {str(name).strip() for name in actions if str(name).strip()}

    def _validate_action_filter(self, actions: set[str] | None, label: str) -> None:
        if actions is None:
            return
        all_action_names = {action.name for action in self._all_actions()} | {
            action.selectable_name for action in self._all_actions()
        }
        unknown = sorted(name for name in actions if name not in all_action_names)
        if unknown:
            available = ", ".join(sorted(all_action_names))
            raise ValueError(
                f"Unknown {label} action(s): "
                + ", ".join(unknown)
                + f". Available actions: {available}"
            )

    def _handle_action_invocation_error(
        self, action_name: str, exc: Exception, *, record_unexpected: bool
    ) -> str:
        """Format, print, and (optionally) record an action invocation error."""
        if record_unexpected:
            record_unexpected_action_error(action_name, exc)
        message = f"Error invoking action {action_name}: {exc}"
        self._print(message, color="red")
        return message

    def invoke_action(self, action: ActionDescriptor, args_text: str) -> str | None:
        """Invoke the given action with the given arguments."""
        args = _parse_argument_text(args_text)
        self._print(f"Invoking action {action.name} with arguments {args}", color="yellow")
        problem = _argument_problem(action, args)
        if problem:
            raise ActionArgumentError(problem)
        return self._invoke(action, self._coerce_arguments(action, args))[1]

    def _coerce_arguments(
        self, action: ActionDescriptor, supplied: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Parse text values to their declared types; omitted optionals keep their defaults.

        An omitted, null, or empty optional argument is simply not passed, so the
        action method's own default applies. A text value that does not parse as
        its declared type is passed through raw and counted (the action still runs).
        """
        processed: dict[str, Any] = {}
        for param in action.parameters:
            value = supplied.get(param.name)
            if value is None or (value == "" and not param.required):
                continue
            if isinstance(value, str):
                try:
                    value = param.value_from_text(value)
                except Exception as exc:
                    _record_argument_parse_failure(action.name, param.name, value, exc)
            processed[param.name] = value
        return processed

    def _invoke(self, action: ActionDescriptor, processed: Mapping[str, Any]) -> tuple[bool, str]:
        """Dispatch a validated call; a rejection (see ``is_action_rejection``) is uncommitted."""
        try:
            committed, message = self._dispatch_action(action, processed)
            return committed, message or ""
        except Exception as exc:
            return False, self._handle_action_invocation_error(
                action.name, exc, record_unexpected=not is_action_rejection(exc)
            )

    def _action_lookup(self) -> dict[str, ActionDescriptor]:
        lookup: dict[str, ActionDescriptor] = {}
        for action in self.actions():
            # Canonical name, displayed selectable name, and any extra configured
            # agent-facing aliases all dispatch to the same action.
            keys = {action.name, action.selectable_name}
            keys.update(self._action_aliases.get(action.name, ()))
            for key in keys:
                existing = lookup.get(key)
                if existing is not None and existing.name != action.name:
                    raise BackendError(
                        f"Action name collision in {type(self).__name__}: "
                        f"'{key}' maps to both '{existing.name}' and '{action.name}'. "
                        "Action names and selectable_names must be unique per backend."
                    )
                lookup[key] = action
        return lookup

    def canonical_action_name(self, action_name: str) -> str | None:
        """Return the canonical method name for any agent-facing action token.

        Resolves a displayed selectable name or configured alias back to the
        backend method name (used to normalize custom-mode action tokens before
        dispatch). Returns None when the token names no known action.
        """
        descriptor = self._action_lookup().get(str(action_name))
        return descriptor.name if descriptor is not None else None

    def invoke_action_by_name(self, action_name: str, args_text: str) -> str:
        """Find an action by name and invoke it with the given argument text.

        Used by the 'generic' action_mode to dispatch LLM output directly.
        """
        action_map = self._action_lookup()
        if action_name not in action_map:
            available = ", ".join(sorted(action_map.keys()))
            return f"Unknown action '{action_name}'. Available actions: {available}"
        return self.invoke_action(action_map[action_name], args_text) or ""

    def invoke_action_with_kwargs(self, action_name: str, args: dict[str, Any]) -> str:
        """Invoke action by name using structured kwargs payload."""
        return self.invoke_action_detailed(action_name, args)[1]

    def invoke_action_detailed(self, action_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        """Invoke an action, returning ``(committed, result_string)``.

        ``ActionResult(committed=False)`` lets a backend report a rejected or
        idempotent call without raising; so does raising ``ValueError``. Plain
        return values are committed successes. Validation failures and raised
        exceptions return ``(False, message)``; only unexpected exception types
        count as ``backend_action_errors``. ``invoke_action_with_kwargs`` is the
        string-only view.
        """
        action_map = self._action_lookup()
        if action_name not in action_map:
            available = ", ".join(sorted(action_map.keys()))
            return False, f"Unknown action '{action_name}'. Available actions: {available}"
        action = action_map[action_name]
        payload = dict(args or {})
        problem = _argument_problem(action, payload)
        if problem:
            return False, problem
        return self._invoke(action, self._coerce_arguments(action, payload))

    def _dispatch_action(
        self,
        descriptor: ActionDescriptor,
        processed: Mapping[str, Any],
    ) -> tuple[bool, str | None]:
        """Call one validated action and auto-log a committed result exactly once.

        Runs under the backend state lock, so every action (native resolve, harness
        tool call, replay) and every framework ``observe()`` see consistent state.
        """
        # The auto-logged row is written under the same lock hold as the action, so
        # the log's order is the order state actually changed.
        with self.state_lock:
            scope = [False]
            token = _ACTION_LOG_SCOPES.set((*_ACTION_LOG_SCOPES.get(), scope))
            try:
                raw = getattr(self, descriptor.name)(**processed)
            finally:
                _ACTION_LOG_SCOPES.reset(token)

            committed: bool
            message: str | None
            extra: Mapping[str, Any] | None
            if isinstance(raw, ActionResult):
                committed, message, extra = raw.committed, raw.message, raw.data
            else:
                committed, message, extra = True, None if raw is None else str(raw), None

            if committed and descriptor.log and not scope[0]:
                data = {
                    key: value
                    for key, value in processed.items()
                    if key != RUNTIME_AGENT_PARAM and value is not None
                }
                data.update(dict(extra or {}))
                if "message" not in data:
                    data["message"] = message
                source_user = str(processed.get(RUNTIME_AGENT_PARAM) or SYSTEM_ACTOR)
                self._log_action_event(source_user, descriptor.log_as, data)
            return committed, message

    def action_accepts_param(self, action_name: str, parameter_name: str) -> bool:
        """Return whether an action accepts the named parameter.

        Used to decide whether to inject the runtime-owned actor argument
        (``agent_name``) into a call: the backend owns its action metadata, so both the
        resolve components and the harness Tool Bridge ask it rather than re-deriving.
        Accepts any name the action dispatches under, configured aliases included.
        """
        action = self._action_lookup().get(action_name)
        return action is not None and any(
            param.name == parameter_name for param in action.parameters
        )

    def generate_generic_action_prompt(self) -> str:
        """Build a call-to-action prompt auto-generated from @app_action methods.

        Used when action_mode='generic'.  The LLM must respond in the format::

            ACTION: <action_name>
            <param>: <value>
            <param>: <value>
        """
        description = str(self.description() or "").strip()
        lines = [description] if description else []
        lines += ["", "Available actions:"]
        actions = list(self.actions())
        for action in actions:
            params_desc = ", ".join(
                f"{p.name} ({'required' if p.required else 'optional'}, {p.kind})"
                for p in action.agent_visible_parameters
            )
            lines.append(f"  {action.selectable_name}({params_desc})")
            lines.append(f"    {action.description.strip()}")

        lines += [
            "",
            "[OUTPUT STYLE]",
            "Respond with EXACTLY ONE action using this format:",
            "ACTION: <action_name>",
            "<param_name>: <value>",
            "<param_name>: <value>",
        ]
        return "\n".join(lines)

    def generate_tool_schemas(self) -> list[dict]:
        """Return OpenAI-compatible tool schemas for all @app_action methods.

        Used when resolve mode is 'tool_calling'.
        """
        schemas = []
        for action in self.actions():
            properties: dict[str, Any] = {}
            required: list[str] = []
            for param in action.agent_visible_parameters:
                prop = _param_to_json_schema(param)
                if param.description:
                    prop = dict(prop, description=param.description)
                properties[param.name] = prop
                if param.required:
                    required.append(param.name)
            schemas.append(
                {
                    "type": "function",
                    "function": {
                        "name": action.selectable_name,
                        "description": action.description.strip(),
                        "parameters": {
                            "type": "object",
                            "properties": properties,
                            "required": required,
                        },
                    },
                }
            )
        return schemas

    @app_action(
        selectable_name="FINISHED",
        description="To be used when desirable actions for current timestep have been conducted.",
        tags=("control",),
    )
    def finish_action_episode(self, agent_name: str = "") -> str:
        """No-op terminal action for open-ended loops and constrained action sets."""
        del agent_name
        return "Finished action episode"


# --------------------------------------------------------------------------- #
# Argument Text Parser
# --------------------------------------------------------------------------- #


def _argument_problem(action: ActionDescriptor, supplied: Mapping[str, Any]) -> str | None:
    """Describe missing or unexpected arguments for a call, or ``None`` when they fit."""
    expected = {param.name: param for param in action.parameters}
    missing = [
        name for name, param in expected.items() if param.required and supplied.get(name) is None
    ]
    if missing:
        return f"Missing required argument(s): {', '.join(missing)}"
    unexpected = sorted(set(supplied) - set(expected))
    if unexpected:
        return f"Unexpected argument(s): {', '.join(unexpected)}"
    return None


def _parse_argument_text(args_text: str) -> dict[str, str]:
    r"""Parse multiline argument text to a dict.

    'param1: value1\n param2: value2' -> {'param1': 'value1', 'param2': 'value2'}
    """
    matches = _ARGUMENT_REGEX.finditer(args_text)
    return {m.group("param"): m.group("value").strip() for m in matches if m.group("value").strip()}


# JSON Schema ``type`` for each plain scalar annotation.
_SCALAR_JSON_TYPES: dict[type, str] = {
    str: "string",
    int: "integer",
    bool: "boolean",
    float: "number",
}


def _param_to_json_schema(param: "Parameter") -> dict:
    """Convert a Parameter's type annotation to a JSON Schema property dict."""
    kind = param.kind
    origin = typing.get_origin(kind)

    if isinstance(kind, type) and kind in _SCALAR_JSON_TYPES:
        return {"type": _SCALAR_JSON_TYPES[kind]}

    if origin in (typing.Union, types.UnionType):
        non_none = [t for t in typing.get_args(kind) if t is not type(None)]
        if len(non_none) == 1:
            return _param_to_json_schema(
                Parameter(param.name, non_none[0], param.description, param.required)
            )

    if origin is list:
        inner = typing.get_args(kind)
        inner_type = "integer" if inner and inner[0] is int else "string"
        return {"type": "array", "items": {"type": inner_type}}

    if origin is Literal:
        return {"type": "string", "enum": list(typing.get_args(kind))}

    if kind is dict or origin is dict:
        return {"type": "object"}

    return {"type": "string"}  # fallback


# The social tier used to live here; it moved to ``backends.social.app``. The old
# import path keeps working through this pointer (import from the new home).
_MOVED_TO_SOCIAL = frozenset(
    {"CustomVerb", "PlatformBackedSocialApp", "SocialBackendApp", "record_invalid_action_target"}
)


def __getattr__(name: str) -> Any:
    if name in _MOVED_TO_SOCIAL:
        from silisocs.environments.backends.social import app  # noqa: PLC0415

        return getattr(app, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
