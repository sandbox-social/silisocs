"""Which backend a component runs on, checked by reading what its code uses.

Every component is given the game master's backend: its one backend, or the
:class:`~silisocs.environments.gm.backend_set.BackendSet` of all of them. When the
game master builds a component, this module reads the component class's source
(each class in its MRO, parsed once and cached) for the attributes it uses on that
backend — ``self.backend.x``, ``self._backend.x``, ``<anything>.backend.x`` and a
local ``backend.x`` — and checks each one exists before anything runs:

- on one backend, every used name must exist on it;
- on several, a component whose names all exist on the set gets the set. One that
  needs names only a single backend has gets that backend (a component written for
  one backend is reused unchanged); when several backends would fit, the build
  fails as ambiguous. ``backend.backends["feed"].x`` is checked on that backend.

A name read through ``hasattr(backend, "x")`` or ``getattr(backend, "x", default)``
is optional. A class may also declare ``required_backend`` (an interface class the
backend must be an instance of). What the source does not show — a name computed at
run time, a call inside a helper elsewhere — is not checked here.
"""

from __future__ import annotations

import ast
import dataclasses
import functools
import inspect
import textwrap
from typing import Any, cast

from silisocs.environments.backends.social.app import SocialBackendApp

_BACKEND_ATTRS = frozenset({"backend", "_backend"})


@dataclasses.dataclass(frozen=True)
class BackendUses:
    """What a component class's code uses on its backend."""

    # Names it reads unguarded, on the backend it is given.
    required: frozenset[str]
    # (backend name, attribute) pairs it reads as ``backend.backends["<name>"].<attribute>``
    # (attribute "" for ``backend.backends["<name>"]`` used otherwise, e.g. assigned).
    members: frozenset[tuple[str, str]]


def required_backend(component: Any) -> type | None:
    """The backend interface ``component`` declares it needs (None: any BackendApp).

    Reads the ``required_backend`` class attribute. The deprecated
    ``requires_social_backend`` flag is honoured where it is declared: the nearest
    class in the MRO that declares either attribute decides (``required_backend``
    wins when one class declares both), so ``requires_social_backend = True`` means
    ``SocialBackendApp`` and an explicit ``requires_social_backend = False`` on a
    subclass of a social component opts out (any backend).
    """
    is_class = isinstance(component, type)
    owner = component if is_class else type(component)
    instance_attrs = [] if is_class else [getattr(component, "__dict__", {})]
    for attrs in (*instance_attrs, *(vars(klass) for klass in owner.__mro__)):
        if "required_backend" in attrs:
            return cast(type | None, attrs["required_backend"])
        if "requires_social_backend" in attrs:
            return SocialBackendApp if attrs["requires_social_backend"] else None
    return None


def _is_backend(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == "backend") or (
        isinstance(node, ast.Attribute) and node.attr in _BACKEND_ATTRS
    )


def _member_name(node: ast.AST) -> str | None:
    """``<name>`` when ``node`` is ``<backend>.backends["<name>"]``."""
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "backends"
        and _is_backend(node.value.value)
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, str)
    ):
        return node.slice.value
    return None


def _optional_name(node: ast.AST) -> str | None:
    """``x`` when ``node`` is ``hasattr(<backend>, "x")`` or ``getattr(<backend>, "x", d)``."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
        return None
    arity = {"hasattr": 2, "getattr": 3}.get(node.func.id)
    args = node.args
    if arity is None or len(args) != arity or not _is_backend(args[0]):
        return None
    name = args[1]
    return name.value if isinstance(name, ast.Constant) and isinstance(name.value, str) else None


def _source_tree(klass: type) -> ast.AST | None:
    try:
        return ast.parse(textwrap.dedent(inspect.getsource(klass)))
    except (OSError, TypeError, SyntaxError):
        return None


@functools.cache
def backend_uses(cls: type) -> BackendUses:
    """What ``cls``'s code (its own and its bases') uses on its backend."""
    used: set[str] = set()
    optional: set[str] = set()
    members: set[tuple[str, str]] = set()
    for klass in cls.__mro__:
        tree = None if klass.__module__ in {"builtins", "abc"} else _source_tree(klass)
        for node in ast.walk(tree) if tree is not None else ():
            if isinstance(node, ast.Attribute):
                if _is_backend(node.value):
                    used.add(node.attr)
                elif (member := _member_name(node.value)) is not None:
                    members.add((member, node.attr))
            elif (member := _member_name(node)) is not None:
                members.add((member, ""))
            elif (name := _optional_name(node)) is not None:
                optional.add(name)
    return BackendUses(required=frozenset(used - optional), members=frozenset(members))


def _has(target: Any, name: str) -> bool:
    try:
        inspect.getattr_static(target, name)
    except AttributeError:
        return False
    return True


def _unfit(cls: type, target: Any) -> str:
    """Why ``target`` cannot run a ``cls`` component ('' when it can)."""
    declared = required_backend(cls)
    reasons = (
        []
        if declared is None or isinstance(target, declared)
        else [f"is not a {declared.__name__}"]
    )
    missing = sorted(name for name in backend_uses(cls).required if not _has(target, name))
    if missing:
        reasons.append(f"lacks {missing}")
    return " and ".join(reasons)


def component_backend(cls: type, backend: Any, *, path: str) -> Any:
    """The backend a ``cls`` component built at ``path`` runs on (see the module docstring).

    Raises ``TypeError`` naming what the component uses that no fitting backend has.
    """
    if backend is None:
        return None
    members = dict(getattr(backend, "backends", None) or {})
    for member, name in sorted(backend_uses(cls).members):
        if member not in members:
            held = (
                f"its backends are {sorted(members)}"
                if members
                else f"it is given one backend ({type(backend).__name__})"
            )
            raise TypeError(
                f"{path}: {cls.__name__} uses backend.backends[{member!r}], but {held}."
            )
        if name and not _has(members[member], name):
            raise TypeError(
                f"{path}: {cls.__name__} uses backend.backends[{member!r}].{name}, which "
                f"{type(members[member]).__name__} lacks."
            )
    if not _unfit(cls, backend):
        return backend
    fitting = [name for name, member in members.items() if not _unfit(cls, member)]
    if len(fitting) == 1:
        return members[fitting[0]]
    if fitting:
        raise TypeError(
            f"{path}: {cls.__name__} could run on backends {fitting}; it is ambiguous "
            "which, so reach the one it acts on as backend.backends[<name>]."
        )
    found = (
        "; ".join(
            f"{name!r} ({type(member).__name__}) {_unfit(cls, member)}"
            for name, member in members.items()
        )
        or f"{type(backend).__name__} {_unfit(cls, backend)}"
    )
    raise TypeError(f"{path}: {cls.__name__} cannot run on this game master's backend: {found}.")


def context_for(component: Any, gm_context: Any) -> Any:
    """``gm_context`` with the backend ``component`` runs on (for call-time contexts)."""
    backend = component_backend(type(component), gm_context.backend, path=type(component).__name__)
    if backend is gm_context.backend:
        return gm_context
    return dataclasses.replace(gm_context, backend=backend)
