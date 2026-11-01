"""Several named backends seen as one, for a game master configured with ``backends:``.

The game master's components get a :class:`BackendSet` in their ``backend`` slot, and
the backend-neutral ones work unchanged on top of it (a component written for one
backend gets that backend instead, see ``components.backend_use``):

- the catalog is every backend's actions, named ``<backend>__<action>`` (the shared
  ``FINISHED`` control action stays unprefixed), as tool schemas or a generic prompt;
- executing an action routes it to its backend, which validates and commits it
  exactly as it would alone, reporting to the game master's recorder;
- the neutral hooks (``initialize``, ``update``, ``observe``) and ``finalize`` run on
  every backend; an observation shows each one's under ``[<backend>]``; the episode
  clock is the recorder's.

It holds no state and records nothing itself. Cross-backend behaviour (a rule
spanning two backends, one backend's activity moving another's state) belongs in the
game master's resolve and update components, which reach each backend through
:attr:`backends`.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from itertools import chain
from types import MappingProxyType
from typing import Any

from silisocs.environments.backends.action_surface import GENERIC_OUTPUT_STYLE
from silisocs.runtime.types import FINISH_TOKENS, ToolCall

# Between a backend's name and its action's name in the set's catalog.
SEPARATOR = "__"
# The backend_type a game master of several backends reports.
BACKEND_SET_TYPE = "backend_set"
# Lowercase words joined by single underscores, so ``<name>__<action>`` splits cleanly.
_BACKEND_NAME = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
# The longest tool name the model APIs accept.
_MAX_TOOL_NAME = 64
_FINISH = "FINISHED"


def validate_backend_name(name: str, *, path: str) -> None:
    """Refuse a backend name that would not split cleanly out of ``<name>__<action>``."""
    if not _BACKEND_NAME.fullmatch(str(name)):
        raise ValueError(
            f"{path}: backend name {name!r} must be lowercase words joined by single "
            "underscores (e.g. 'feed', 'town_square'), since actions are named "
            f"<backend>{SEPARATOR}<action>."
        )


def _schema_name(schema: Mapping[str, Any]) -> str:
    return str((schema.get("function") or {}).get("name") or "")


def _is_finish(name: str) -> bool:
    return str(name or "").strip().upper().rstrip(".!") in FINISH_TOKENS


class BackendSet:
    """Several named backends, presented to a game master's components as one."""

    backend_type = BACKEND_SET_TYPE
    # Members checkpoint their own backends; the set has nothing of its own to save.
    provides_checkpoint_state = False
    # Each backend locks its own state when the set calls it (see observe).
    state_lock = contextlib.nullcontext()

    def __init__(
        self,
        backends: Mapping[str, Any],
        *,
        backend_types: Mapping[str, str] | None = None,
        path: str = "backends",
    ) -> None:
        if len(backends) < 2:
            raise ValueError(f"{path}: list at least two backends (or use backend: for one).")
        for name in backends:
            validate_backend_name(name, path=path)
        self.backends: Mapping[str, Any] = MappingProxyType(dict(backends))
        # The type each backend was selected by (``type:`` in config), by name.
        self.backend_types: Mapping[str, str] = MappingProxyType(
            {name: str((backend_types or {}).get(name, "")) for name in backends}
        )
        # FINISHED runs on the first backend offering it (a no-op every backend has).
        self._finish_backend = next(
            (b for b in self.backends.values() if b.canonical_action_name(_FINISH)), None
        )
        self._schemas = self._prefixed_schemas(path)
        self._reads = frozenset(
            f"{name}{SEPARATOR}{action}"
            for name, backend in self.backends.items()
            for action in backend.read_actions()
        )

    # ---- identity ------------------------------------------------------------ #

    def name(self) -> str:
        return " + ".join(self.backends)

    def description(self) -> str:
        return "Several connected environments, each named before its actions."

    def __getattr__(self, name: str) -> Any:
        # A clear error for what a component's code reaches for but the set lacks.
        names = ", ".join(self.__dict__.get("backends") or ())
        if name.startswith("__") or not names:
            raise AttributeError(name)
        raise AttributeError(
            f"{name!r}: the game master has several backends ({names}); reach the one "
            f"you mean as backend.backends[<name>].{name}."
        )

    # ---- routing ------------------------------------------------------------- #

    def route(self, action_name: str) -> tuple[Any, str] | None:
        """The backend and its own name for one of the set's actions (``None``: unknown)."""
        name = str(action_name or "").strip()
        if _is_finish(name):
            return (self._finish_backend, name) if self._finish_backend is not None else None
        prefix, separator, action = name.partition(SEPARATOR)
        backend = self.backends.get(prefix) if separator else None
        if backend is None or backend.canonical_action_name(action) is None:
            return None
        return backend, action

    def qualify(self, name: str, call: ToolCall) -> ToolCall:
        """``call``, made for backend ``name``, renamed to the set's ``<name>__<action>``."""
        if _is_finish(call.name):
            return call
        return ToolCall(f"{name}{SEPARATOR}{call.name}", call.arguments)

    def _unknown(self, action_name: str) -> str:
        available = ", ".join(_schema_name(schema) for schema in self._schemas)
        return f"Unknown action '{action_name}'. Available actions: {available}"

    # ---- catalog ------------------------------------------------------------- #

    def generate_tool_schemas(self) -> list[dict[str, Any]]:
        """Every backend's tool schemas, renamed ``<backend>__<action>``; FINISHED once."""
        return [dict(schema) for schema in self._schemas]

    def generate_generic_action_prompt(self) -> str:
        lines = [self.description(), "", "Available actions:"]
        for name, backend in self.backends.items():
            lines += ["", f"[{name}] {str(backend.description() or '').strip()}"]
            lines += backend.generic_action_lines(prefix=f"{name}{SEPARATOR}", include_finish=False)
        if self._finish_backend is not None:
            lines += ["", f"  {_FINISH}()", "    End your actions for now."]
        return "\n".join([*lines, "", *GENERIC_OUTPUT_STYLE])

    def read_actions(self) -> frozenset[str]:
        return self._reads

    def action_aliases(self) -> list[set[str]]:
        """Each action's names (canonical, selectable, configured aliases), prefixed.

        What a per-flow action filter matches against, so a filter may name an action
        either way: ``feed__create_post`` or ``feed__post``.
        """
        groups: list[set[str]] = []
        for name, backend in self.backends.items():
            prefix = f"{name}{SEPARATOR}"
            for action in backend.actions():
                if not _is_finish(action.selectable_name):
                    groups.append({prefix + action.name, prefix + action.selectable_name})
            for group in (*backend.action_aliases(), *backend.configured_action_aliases()):
                groups.append({prefix + str(alias) for alias in group})
        return groups

    def action_accepts_param(self, action_name: str, parameter_name: str) -> bool:
        routed = self.route(action_name)
        return routed is not None and routed[0].action_accepts_param(routed[1], parameter_name)

    def _prefixed_schemas(self, path: str) -> list[dict[str, Any]]:
        schemas: list[dict[str, Any]] = []
        finish: dict[str, Any] | None = None
        for name, backend in self.backends.items():
            for schema in backend.generate_tool_schemas():
                function = dict(schema.get("function") or {})
                action = str(function.get("name") or "")
                if _is_finish(action):
                    finish = finish or schema
                    continue
                tool_name = f"{name}{SEPARATOR}{action}"
                if len(tool_name) > _MAX_TOOL_NAME:
                    raise ValueError(
                        f"{path}.{name}: action name {tool_name!r} exceeds the "
                        f"{_MAX_TOOL_NAME}-character tool-name limit; shorten the backend "
                        "name or alias the action (action_aliases)."
                    )
                description = str(function.get("description") or "").strip()
                function.update(name=tool_name, description=f"[{name}] {description}".strip())
                schemas.append({**schema, "function": function})
        if finish is not None and self._finish_backend is not None:
            schemas.append(finish)
        return schemas

    # ---- execution (each backend validates, commits and reports) ---------- #

    def invoke_action_detailed(self, action_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        routed = self.route(action_name)
        if routed is None:
            return False, self._unknown(action_name)
        backend, action = routed
        committed, result = backend.invoke_action_detailed(action, args)
        return bool(committed), str(result)

    def invoke_action_with_kwargs(self, action_name: str, args: dict[str, Any]) -> str:
        return self.invoke_action_detailed(action_name, args)[1]

    def invoke_action_by_name(self, action_name: str, args_text: str) -> str:
        routed = self.route(action_name)
        if routed is None:
            return self._unknown(action_name)
        backend, action = routed
        return str(backend.invoke_action_by_name(action, args_text))

    # ---- lifecycle --------------------------------------------------------- #

    @property
    def episode_index(self) -> int | None:
        """The game master's stamped episode (every backend shares its recorder's clock)."""
        return next(iter(self.backends.values())).episode_index

    def current_episode(self) -> int:
        return self.episode_index or 0

    def initialize(self, agent_names: list[str], **kwargs: Any) -> None:
        for backend in self.backends.values():
            backend.initialize(agent_names=agent_names, **kwargs)

    def update(self, *, step: int, agent_names: Sequence[str], context: Any | None = None) -> None:
        for backend in self.backends.values():
            backend.update(step=step, agent_names=agent_names, context=context)

    def observe(
        self, actor_name: str, *, step: int | None = None, flow_tag: str = "default"
    ) -> str:
        """Each backend's observation of ``actor_name`` under its ``[<backend>]`` heading."""
        sections = []
        for name, backend in self.backends.items():
            with backend.state_lock:
                text = str(backend.observe(actor_name, step=step, flow_tag=flow_tag)).strip()
            if text:
                sections.append(f"[{name}]\n{text}")
        return "\n\n".join(sections)

    def finalize(self) -> None:
        for backend in self.backends.values():
            backend.finalize()

    @property
    def supports_checkpoint_branching(self) -> bool:
        return all(backend.supports_checkpoint_branching for backend in self.backends.values())

    def iter_committed_events(self, **filters: Any) -> Iterator[dict[str, Any]]:
        """Every backend's committed events (backend by backend), matching ``filters``."""
        return chain.from_iterable(
            backend.iter_committed_events(**filters) for backend in self.backends.values()
        )

    def count_committed_events(self, **filters: Any) -> int:
        return sum(backend.count_committed_events(**filters) for backend in self.backends.values())


def posting_backend(gm: Any, name: Any = None) -> tuple[Any, Callable[[ToolCall], ToolCall]]:
    """The backend a post goes to, and how its call becomes the game master's action.

    A single-backend game master posts to its backend. One of several posts to the
    backend named ``name``, or to its one backend that takes posts (``post_action``)
    when no name is given; the call is renamed ``<backend>__<action>``.
    """
    backends = getattr(gm.backend, "backends", None)
    if not backends:
        if name:
            raise ValueError(f"'backend: {name}' names a backend, but {gm.name!r} has only one.")
        return gm.backend, lambda call: call
    if name:
        if str(name) not in backends:
            raise ValueError(f"{gm.name!r} has no backend {name!r} (it has {sorted(backends)}).")
        chosen = str(name)
    else:
        posting = [key for key, value in backends.items() if hasattr(value, "post_action")]
        if len(posting) != 1:
            raise ValueError(
                f"{gm.name!r} has {len(posting)} backends that take posts ({posting}); "
                "name one with 'backend'."
            )
        chosen = posting[0]
    return backends[chosen], lambda call: gm.backend.qualify(chosen, call)
