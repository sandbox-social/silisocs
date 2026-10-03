"""Declaring backend actions: ``@app_action``, ``ActionResult``, and the descriptors,
argument parsing and JSON schemas derived from a decorated method.

Pure functions over decorated methods; nothing here touches a backend instance.
"""

from __future__ import annotations

import dataclasses
import datetime
import functools
import inspect
import logging
import re
import types
import typing
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, get_type_hints

import docstring_parser

from silisocs.exceptions import ActionError
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from silisocs.runtime.types import RUNTIME_OWNED_ACTION_PARAMS

_LOGGER = logging.getLogger("silisocs.environments.backends.base")


@dataclasses.dataclass(frozen=True)
class ActionResult:
    """Result of an action that needs to describe its commit or logged payload."""

    message: str
    committed: bool = True
    data: Mapping[str, Any] | None = None


_DATE_FORMAT = "%Y-%m-%d %H:%M"

_ARGUMENT_REGEX = re.compile(r"(?P<param>\w+):\s*(?P<value>[^\n]+)")

ParserFunc = Callable[[str], Any]

_ACTION_PROPERTY = "__app_action__"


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


def _param_to_json_schema(param: Parameter) -> dict:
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
