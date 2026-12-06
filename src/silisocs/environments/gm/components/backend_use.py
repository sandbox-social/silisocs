"""Which backend a component runs on, checked by reading what its code uses.

Every component is given the game master's backend: its one backend, or the
:class:`~silisocs.environments.gm.backend_set.BackendSet` of all of them. When the
game master builds a component, this module reads the methods the component class
actually runs (each from the class in its MRO that defines it, plus what it
reaches through ``super()``; parsed once and cached) for the attributes it uses on
that backend, and checks each one exists before anything runs:

- on one backend, every used name must exist on it;
- on several, a component whose names all exist on the set gets the set. One that
  needs names only a single backend has gets that backend (a component written for
  one backend is reused unchanged); when several backends would fit, the build
  fails as ambiguous. ``backend.backends["feed"].x`` is checked on that backend.

The backend is only the game master's backend as the framework hands it over, so a
method sees it as:

- ``self.backend`` / ``self._backend`` (what the bases and constructors store);
- the ``backend`` and ``context.backend`` constructor params (framework kwargs);
- ``gm_context.backend`` of a ``gm_context`` param (initialize), also spelled
  ``backend_for_context(gm_context)`` or ``getattr(gm_context, "backend", ...)``;
- a param of the class's own method that the class passes it to
  (``self._helper(self.backend)``);
- a local bound only to one of these (``b = self.backend``).

A member reached as ``<backend>.backends[...]`` / ``.backends.get(...)`` /
``.items()`` / ``.values()`` is that member, not the backend: a use on a member named
by a literal (``backends["feed"]``) is checked on that member; a use on one picked at
run time is not checked, and nor is reaching ``.backends`` itself. Anything else
named ``backend`` (``agent.memory.backend``) is not it.

A name a method reads through ``hasattr(<backend>, "x")`` or
``getattr(<backend>, "x", default)`` is optional in that method only. A name the
backend could still have at run time — its class defines ``__getattr__`` or assigns
``self.<name>`` somewhere — counts as present. A class may also declare
``required_backend`` (an interface class the backend must be an instance of). What
the source does not show — a name computed at run time, a call inside a helper
outside the class — is not checked here.
"""

from __future__ import annotations

import ast
import dataclasses
import functools
import inspect
import textwrap
from collections.abc import Iterator
from typing import Any, cast

from silisocs.environments.gm.backend_set import BackendSet

_SELF_ATTRS = frozenset({"backend", "_backend"})
_IT = "\0"  # The game master's backend itself (any other value: a member's name, "" unnamed).
_Bound = dict[str, str]  # local name -> what it holds (_IT or a member)
_Function = ast.FunctionDef | ast.AsyncFunctionDef
# Bound on the fixed-point passes (aliases of aliases, helpers of helpers).
_ROUNDS = 8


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

    A subclass of a social component opts out with ``required_backend = None``.
    """
    return cast(type | None, getattr(component, "required_backend", None))


def _literal(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _call(node: ast.AST, name: str) -> list[ast.expr] | None:
    """The args of ``node`` when it calls the plain function ``name``."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name:
        return node.args
    return None


def _from_context(node: ast.AST, contexts: frozenset[str]) -> bool:
    """``<ctx>.backend``, ``backend_for_context(<ctx>)`` or ``getattr(<ctx>, "backend", d)``."""
    if isinstance(node, ast.Attribute) and node.attr == "backend":
        target: ast.AST | None = node.value
    elif (args := _call(node, "backend_for_context")) is not None and len(args) == 1:
        target = args[0]
    elif (args := _call(node, "getattr")) is not None and len(args) == 3:  # noqa: PLR2004
        target = args[0] if _literal(args[1]) == "backend" else None
    else:
        target = None
    return isinstance(target, ast.Name) and target.id in contexts


def _members_of(node: ast.AST, bound: _Bound, contexts: frozenset[str]) -> bool:
    """Whether ``node`` is ``<backend>.backends``."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "backends"
        and _reach(node.value, bound, contexts) == _IT
    )


def _reach(node: ast.AST, bound: _Bound, contexts: frozenset[str]) -> str | None:
    """What ``node`` holds: ``_IT``, a member (its name, "" unnamed), or None."""
    if isinstance(node, ast.Name):
        return bound.get(node.id)
    if (
        isinstance(node, ast.Attribute)
        and node.attr in _SELF_ATTRS
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    ):
        return _IT
    if _from_context(node, contexts):
        return _IT
    if isinstance(node, ast.Subscript) and _members_of(node.value, bound, contexts):
        return _literal(node.slice) or ""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and _members_of(node.func.value, bound, contexts)
    ):
        return ""  # A member that may be absent: not checked.
    return None


def _bindings(fn: _Function, bound: _Bound, contexts: frozenset[str]) -> Iterator[tuple[str, Any]]:
    """Each (local name, what it is bound to: _IT, a member, or None) in ``fn``."""
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            held = _reach(node.value, bound, contexts)
            for target in node.targets:
                yield from ((n.id, held) for n in ast.walk(target) if isinstance(n, ast.Name))
        elif isinstance(node, ast.AnnAssign | ast.NamedExpr) and isinstance(node.target, ast.Name):
            yield (
                node.target.id,
                None if node.value is None else _reach(node.value, bound, contexts),
            )
        elif isinstance(node, ast.For | ast.comprehension):
            yield from _loop_bindings(node.target, node.iter, bound, contexts)
        elif isinstance(node, ast.arg) and node.arg not in bound:
            yield node.arg, None


def _loop_bindings(
    target: ast.AST, source: ast.AST, bound: _Bound, contexts: frozenset[str]
) -> Iterator[tuple[str, Any]]:
    """``for m in <backend>.backends.values()`` / ``for n, m in ....items()``: unnamed members."""
    names = [n.id for n in ast.walk(target) if isinstance(n, ast.Name)]
    member = None
    if (
        isinstance(source, ast.Call)
        and isinstance(source.func, ast.Attribute)
        and _members_of(source.func.value, bound, contexts)
    ):
        if source.func.attr == "values" and isinstance(target, ast.Name):
            member = target.id
        elif (
            source.func.attr == "items"
            and isinstance(target, ast.Tuple)
            and isinstance(target.elts[-1], ast.Name)
        ):
            member = target.elts[-1].id
    for name in names:
        yield name, "" if name == member else None


def _bound(fn: _Function, seeds: _Bound, contexts: frozenset[str]) -> _Bound:
    """The locals of ``fn`` that hold the backend or a member: only ever bound to it."""
    bound = dict(seeds)
    for _ in range(_ROUNDS):
        seen: dict[str, set[Any]] = {}
        for name, held in _bindings(fn, bound, contexts):
            seen.setdefault(name, set()).add(held)
        found = {name: held for name, held in seeds.items() if name not in seen}
        found |= {name: held.pop() for name, held in seen.items() if len(held) == 1}
        found = {name: held for name, held in found.items() if held is not None}
        if found == bound:
            break
        bound = found
    return bound


@dataclasses.dataclass
class _Read:
    """What one method's code does with the backend."""

    uses: set[tuple[str, str]] = dataclasses.field(default_factory=set)  # (holder, name)
    optional: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    # (method, argument position or keyword, what it holds or None) for ``self.<method>(...)``.
    passes: set[tuple[str, int | str, str | None]] = dataclasses.field(default_factory=set)


def _read(fn: _Function, seeds: _Bound) -> _Read:
    """Read ``fn`` given which of its params hold the backend (``seeds``)."""
    contexts = frozenset({"gm_context"} | ({"context"} if fn.name == "__init__" else set()))
    bound = _bound(fn, seeds, contexts)
    read = _Read()
    for node in ast.walk(fn):
        if isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Store | ast.Del):
            held = _reach(node.value, bound, contexts)
            if held is not None and (held != _IT or node.attr != "backends"):
                read.uses.add((held, node.attr))
        elif isinstance(node, ast.Subscript) and (held := _reach(node, bound, contexts)):
            read.uses.add((held, ""))
        elif isinstance(node, ast.Call):
            _read_call(node, bound, contexts, read)
    return read


def _read_call(node: ast.Call, bound: _Bound, contexts: frozenset[str], read: _Read) -> None:
    """Note a ``hasattr``/``getattr(..., default)`` guard, or the backend passed to a method."""
    for guard, arity in (("hasattr", 2), ("getattr", 3)):
        args = _call(node, guard)
        if args is not None and len(args) == arity and (name := _literal(args[1])):
            held = _reach(args[0], bound, contexts)
            if held is not None:
                read.optional.add((held, name))
    func = node.func
    if not (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in {"self", "cls"}
    ):
        return
    for index, arg in enumerate(node.args):
        read.passes.add((func.attr, index, _reach(arg, bound, contexts)))
    for keyword in node.keywords:
        if keyword.arg:
            read.passes.add((func.attr, keyword.arg, _reach(keyword.value, bound, contexts)))


@functools.cache
def _methods(klass: type) -> dict[str, list[_Function]]:
    """``klass``'s own methods by attribute name (none when its source is unreadable)."""
    if klass.__module__ in {"builtins", "abc"}:
        return {}
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(klass)))
    except (OSError, TypeError, SyntaxError):
        return {}
    body = tree.body[0].body if tree.body and isinstance(tree.body[0], ast.ClassDef) else []
    methods: dict[str, list[_Function]] = {}
    for fn in body:
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            name = fn.name
            if name.startswith("__") and not name.endswith("__"):
                name = f"_{klass.__name__.lstrip('_')}{name}"
            methods.setdefault(name, []).append(fn)
    return methods


def _calls_super(fns: list[_Function]) -> bool:
    return any(_call(node, "super") is not None for fn in fns for node in ast.walk(fn))


def _live_methods(cls: type) -> dict[str, list[_Function]]:
    """Each method ``cls`` runs: the definition it resolves to, and those reached by ``super()``."""
    live: dict[str, list[_Function]] = {}
    names = {name for klass in cls.__mro__ for name in _methods(klass)}
    for name in names:
        for klass in (k for k in cls.__mro__ if name in vars(k)):
            fns = _methods(klass).get(name, [])
            live.setdefault(name, []).extend(fns)
            if not _calls_super(fns):
                break
    return live


def _param(fn: _Function, at: int | str) -> str | None:
    """The param of ``fn`` a call's argument ``at`` (position or keyword) binds."""
    params = [arg.arg for arg in (*fn.args.posonlyargs, *fn.args.args)]
    if not any(isinstance(d, ast.Name) and d.id == "staticmethod" for d in fn.decorator_list):
        params = params[1:]
    if isinstance(at, int):
        return params[at] if at < len(params) else None
    return at if at in params or at in {arg.arg for arg in fn.args.kwonlyargs} else None


def _passed(live: dict[str, list[_Function]], reads: list[_Read]) -> dict[str, _Bound]:
    """Each method's params that every call in the class passes the same backend (or member)."""
    given: dict[tuple[str, str], set[str | None]] = {}
    for method, at, held in (passed for read in reads for passed in read.passes):
        for fn in live.get(method, ()):
            if (param := _param(fn, at)) is not None:
                given.setdefault((method, param), set()).add(held)
    seeds: dict[str, _Bound] = {name: {} for name in live}
    if "__init__" in seeds:
        seeds["__init__"]["backend"] = _IT  # The framework's ``backend`` kwarg.
    for (method, param), holds in given.items():
        if len(holds) == 1 and (held := next(iter(holds))) is not None:
            seeds[method][param] = held
    return seeds


@functools.cache
def backend_uses(cls: type) -> BackendUses:
    """What ``cls``'s code (the methods it runs, its own or its bases') uses on its backend."""
    live = _live_methods(cls)
    reads: list[_Read] = []
    seeds = _passed(live, reads)
    for _ in range(_ROUNDS):
        reads = [_read(fn, seeds[name]) for name, fns in live.items() for fn in fns]
        found = _passed(live, reads)
        if found == seeds:
            break
        seeds = found
    required: set[str] = set()
    members: set[tuple[str, str]] = set()
    for read in reads:
        for held, name in read.uses - read.optional:
            if held == _IT:
                required.add(name)
            elif held:
                members.add((held, name))
    return BackendUses(required=frozenset(required), members=frozenset(members))


@functools.cache
def _assigned(klass: type) -> frozenset[str]:
    """Names ``klass``'s code assigns as ``self.<name>`` (attributes made at run time)."""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(klass)))
    except (OSError, TypeError, SyntaxError):
        return frozenset()
    return frozenset(
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.ctx, ast.Store)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    )


def _has(target: Any, name: str) -> bool:
    """Whether ``target`` has, or could have at run time, attribute ``name``.

    The set is strict: its ``__getattr__`` only refuses.
    """
    try:
        inspect.getattr_static(target, name)
    except AttributeError:
        if isinstance(target, BackendSet):
            return False
        mro = type(target).__mro__
        return any(
            "__getattr__" in vars(klass) or name in _assigned(klass)
            for klass in mro
            if klass is not object
        )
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
