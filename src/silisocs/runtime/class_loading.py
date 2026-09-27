"""Shared ``class_path`` loading + signature-filtered instantiation.

Loading a class (or plain factory callable) from a dotted ``class_path`` and calling
it with only the kwargs it accepts is the identical operation behind every
``class_path`` extension seam — engine policies, GM components, backends, LLM
providers, checkpoint strategies, and the agent/GM/simulation initializers. This leaf
module is the one home for it so the seam behaves the same everywhere: the same loud
"unsupported config param" error naming the offending keys, the target, and the config
block they came from. :func:`build_slot` / :func:`slot_class` are the one resolution
rule for every ``{built_in | class_path, params}`` slot built on top of it.

It is a leaf: it imports only the standard library and the bottom-layer
``silisocs.exceptions``, so any layer can depend on it without an import cycle.
"""

from __future__ import annotations

import functools
import importlib
import inspect
import typing
from collections.abc import Collection, Mapping, Sequence
from typing import Any, cast

from silisocs.exceptions import ConfigurationError

# Engine presets retired in the strategy-based refactor. The three RuntimeEngine
# subclasses (once in ``simulation_engines.base_engines``) and the whole
# ``simulation_engines.multi_gm`` module were reachable via ``sim.engine.class_path``
# on older configs; a stale path now dies with a bare ImportError/AttributeError.
# This narrow, named allowlist turns exactly those paths into a migration hint and
# leaves every other ImportError untouched.
_RETIRED_ENGINE_PATHS = frozenset(
    {
        "silisocs.simulation_engines.base_engines.BaseRuntimeEngine",
        "silisocs.simulation_engines.base_engines.FlowRuntimeEngine",
        "silisocs.simulation_engines.base_engines.MultiGMRuntimeEngine",
    }
)
_RETIRED_ENGINE_MODULE = "silisocs.simulation_engines.multi_gm"
_RETIRED_ENGINE_HINT = (
    "Retired engine class_path {path!r}. The BaseRuntimeEngine/FlowRuntimeEngine/"
    "MultiGMRuntimeEngine presets and the silisocs.simulation_engines.multi_gm module "
    "were removed: traversal is now selected by sim.engine.step.built_in "
    "(base | flow | multi_gm | multi_gm_serial | multi_gm_staged) with no engine "
    "class_path. Drop sim.engine.class_path and set sim.engine.step.built_in instead."
)


def _check_retired_engine_path(attr_path: str) -> None:
    """Raise a curated migration error for a known retired engine ``class_path``."""
    if (
        attr_path in _RETIRED_ENGINE_PATHS
        or attr_path == _RETIRED_ENGINE_MODULE
        or attr_path.startswith(_RETIRED_ENGINE_MODULE + ".")
    ):
        raise ValueError(_RETIRED_ENGINE_HINT.format(path=attr_path))


def load_attr(attr_path: str) -> Any:
    """Import and return the attribute named by a fully-qualified dotted path.

    Unlike :func:`load_class` this does not require the target to be a class, so a
    ``class_path`` that points at a plain function (e.g. a branch router written as a
    function rather than a class) resolves too. The caller decides how to treat a
    class vs a function.

    A stale ``sim.engine.class_path`` pointing at a retired engine preset raises a
    curated migration error (see :data:`_RETIRED_ENGINE_PATHS`) instead of a bare
    ImportError.
    """
    _check_retired_engine_path(attr_path)
    module_path, attr_name = attr_path.rsplit(".", 1)
    module = importlib.import_module(module_path)
    return getattr(module, attr_name)


def load_class(class_path: str, *, what: str = "class") -> type[Any]:
    """Import and return the class named by a fully-qualified ``class_path``.

    Raises ``TypeError`` naming ``what`` (the kind of thing being loaded, e.g.
    ``"step strategy"``) if the path resolves to a non-class, so a ``class_path``
    pointing at a function or constant fails loudly at load time.
    """
    loaded = load_attr(class_path)
    if not inspect.isclass(loaded):
        raise TypeError(f"{class_path} is not a {what}.")
    return cast(type[Any], loaded)


def slot_parts(slot: Any) -> tuple[str, str, dict[str, Any]]:
    """Split a ``{built_in | class_path, params}`` slot into its three parts.

    Accepts an OmegaConf node, a plain mapping, or an attribute object (programmatic
    callers). Returns ``(built_in, class_path, params)`` with blank strings for unset
    names and ``{}`` for unset/null params; which one wins, and what an unknown
    ``built_in`` means, stays the caller's decision.
    """
    field = slot.get if isinstance(slot, Mapping) else lambda name: getattr(slot, name, None)
    params = field("params")
    return (
        str(field("built_in") or "").strip(),
        str(field("class_path") or "").strip(),
        {str(key): value for key, value in params.items()} if isinstance(params, Mapping) else {},
    )


def supported_kwargs(target: Any) -> set[str] | None:
    """Return the keyword names ``target`` accepts, or ``None`` for "accepts anything".

    ``None`` means the target declares ``**kwargs`` (or its signature cannot be
    introspected, e.g. a C-implemented callable), so nothing may be filtered out and
    the target itself owns validation. Otherwise the returned set is exactly the
    keyword-passable parameters — the contract every ``class_path`` seam checks a
    config's ``params`` against. A class inheriting a ``Protocol`` base's placeholder
    ``__init__`` declares nothing, although that signature reads ``(*args, **kwargs)``.
    """
    if isinstance(target, type) and getattr(target, "__init__", None) is getattr(
        typing, "_no_init_or_replace_init", None
    ):
        return set()
    try:
        params = inspect.signature(target).parameters
    except (TypeError, ValueError):
        return None
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return None
    return {
        name
        for name, param in params.items()
        if param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }


@functools.lru_cache(maxsize=512)
def _declared_kwargs(function: Any) -> frozenset[str] | None:
    supported = supported_kwargs(function)
    return None if supported is None else frozenset(supported)


def drop_undeclared_optional(
    target: Any, kwargs: Mapping[str, Any], optional: Collection[str]
) -> dict[str, Any]:
    """``kwargs`` minus the ``optional`` names ``target`` does not declare.

    For framework-supplied arguments a contract lists but an implementation may
    omit (e.g. ``verbose`` on a custom ``TurnPolicy.run``): they are passed only
    where declared, so the omission never fails the call. Every other key is kept,
    so a genuinely missing parameter still fails loudly. The signature lookup is
    cached per underlying function (bound methods of one class share it).
    """
    function = getattr(target, "__func__", target)
    try:
        declared = _declared_kwargs(function)
    except TypeError:  # unhashable callable: introspect uncached
        supported = supported_kwargs(function)
        declared = None if supported is None else frozenset(supported)
    if declared is None:
        return dict(kwargs)
    return {key: value for key, value in kwargs.items() if key not in optional or key in declared}


def describe_target(target: Any) -> str:
    """Human-readable ``module.Qualname`` for a class or callable, for error text."""
    module = getattr(target, "__module__", "") or ""
    name = getattr(target, "__qualname__", None) or getattr(target, "__name__", None)
    if name is None:
        name = type(target).__name__
    return f"{module}.{name}" if module else str(name)


def _positional_names(target: Any, limit: int) -> set[str]:
    """The first ``limit`` parameter names ``target`` accepts positionally."""
    if limit <= 0:
        return set()
    try:
        params = inspect.signature(target).parameters
    except (TypeError, ValueError):
        return set()
    positional = [
        name
        for name, param in params.items()
        if param.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return set(positional[:limit])


def reject_unsupported_kwargs(
    target: Any,
    keys: Collection[str],
    *,
    config_path: str | None = None,
    supported: set[str] | None = None,
) -> None:
    """Raise unless ``target`` accepts every name in ``keys``.

    The single home for the "unsupported config param" message, so a seam that must
    validate EARLIER than it instantiates (e.g. a per-agent factory validated once at
    build) reports failure identically to
    :func:`instantiate_with_supported_kwargs`. A ``**kwargs`` target accepts anything.
    """
    if supported is None:
        supported = supported_kwargs(target)
    if supported is None:
        return
    unsupported = sorted(set(keys) - supported)
    if unsupported:
        raise ConfigurationError(
            f"Unsupported config param(s) for {describe_target(target)}"
            f"{_at(config_path)}: {unsupported}. Supported params: {sorted(supported)}"
        )


def instantiate_with_supported_kwargs(
    target: Any,
    kwargs: Mapping[str, Any],
    *,
    args: Sequence[Any] = (),
    strict_keys: Collection[str] | None = None,
    config_path: str | None = None,
) -> Any:
    """Call ``target`` (a class or factory callable) with only the kwargs it accepts.

    Any key the target does not declare raises ``ConfigurationError`` (a
    ``ValueError``) naming the offending
    keys, the target, its supported params, and — when the caller supplies
    ``config_path`` — the config block the keys came from, so a mistyped config key
    fails loudly instead of being silently dropped. A ``**kwargs`` target receives
    everything.

    ``strict_keys`` narrows *which* keys must be accepted (default: all of ``kwargs``).
    Callers that also pass framework-injected kwargs a custom class need not declare
    (GM components, backends, LLM providers) list only the user-authored keys there;
    the rest are filtered out silently.

    ``args`` are framework-injected POSITIONAL arguments (e.g. the run-control gate a
    controller is constructed around), passed through so the target may name those
    parameters freely; the names they bind are excluded from the keyword filter.

    A ``TypeError`` raised while *binding* the arguments (missing required param,
    keyword rejected by a ``**kwargs``-free C callable) is re-raised as the same kind
    of config error; a ``TypeError`` raised *inside* a Python target propagates
    untouched. Caveat: a C-implemented target that raises ``TypeError`` in its body
    pushes no Python frame, so it is indistinguishable from a binding failure and is
    reported as the config error (the original message is preserved inside it).
    """
    supported = supported_kwargs(target)
    if supported is not None:
        supported = supported - _positional_names(target, len(args))
        checked = set(kwargs) if strict_keys is None else set(strict_keys)
        reject_unsupported_kwargs(target, checked, config_path=config_path, supported=supported)
        kwargs = {key: value for key, value in kwargs.items() if key in supported}
    try:
        return target(*args, **dict(kwargs))
    except TypeError as exc:
        traceback = exc.__traceback__
        if traceback is not None and traceback.tb_next is not None:
            raise  # raised inside the target's body, not by argument binding
        raise ConfigurationError(
            f"Could not construct {describe_target(target)}{_at(config_path)} with params "
            f"{sorted(kwargs)}: {exc}"
        ) from exc


def _at(config_path: str | None) -> str:
    return f" (configured at {config_path})" if config_path else ""


def slot_class(
    slot: Any,
    *,
    built_ins: Mapping[str, type[Any] | str],
    base: type[Any] | None,
    config_path: str,
    default: str | None = None,
    aliases: Mapping[str, str] | None = None,
) -> type[Any]:
    """Resolve a ``{built_in | class_path, params}`` slot to its class, without building it.

    The one resolution rule every slot shares: a ``class_path`` wins and is imported;
    otherwise ``built_in`` (``default`` when blank) is looked up in ``built_ins`` (a
    class, or a dotted path imported on first use to keep heavy built-ins lazy), with
    ``aliases`` mapping alternate spellings (e.g. ``disabled`` -> ``none``) onto one
    entry. An unknown name raises a ``ConfigurationError`` listing the options at
    ``config_path``; a resolved class that does not subclass ``base`` raises a
    ``TypeError`` (``base=None`` for a structural ``Protocol`` role, checked by use).
    """
    built_in, class_path, _ = slot_parts(slot if slot is not None else {})
    if class_path:
        try:
            cls = load_class(class_path, what=f"class ({config_path}.class_path)")
        except (ImportError, AttributeError) as exc:
            raise ConfigurationError(
                f"Could not import {config_path}.class_path {class_path!r}: {exc}"
            ) from exc
    else:
        name = built_in or (default or "")
        name = (aliases or {}).get(name, name)
        if name not in built_ins:
            options = ", ".join(sorted({*built_ins, *(aliases or {})}))
            raise ConfigurationError(
                f"Unknown {config_path}.built_in {built_in or name!r}. Available: {options}. "
                f"Set {config_path}.class_path for a custom class."
            )
        target = built_ins[name]
        cls = load_class(target) if isinstance(target, str) else target
    if base is not None and not issubclass(cls, base):
        raise TypeError(
            f"{config_path}.class_path {class_path!r} ({describe_target(cls)}) must subclass "
            f"{base.__name__} ({describe_target(base)})."
        )
    return cls


def build_slot(
    slot: Any,
    *,
    built_ins: Mapping[str, type[Any] | str],
    base: type[Any] | None,
    config_path: str,
    default: str | None = None,
    aliases: Mapping[str, str] | None = None,
    runtime_kwargs: Mapping[str, Any] | None = None,
    args: Sequence[Any] = (),
) -> Any:
    """Resolve and instantiate a ``{built_in | class_path, params}`` slot.

    Resolution is :func:`slot_class`. ``params`` are the user's strict constructor
    arguments (an unknown key fails naming ``<config_path>.params``);
    ``runtime_kwargs`` are framework-supplied and passed only where the class declares
    them, so a custom class names just what it needs. A ``params`` key that collides
    with a runtime kwarg is refused rather than silently shadowing it. A class may
    declare ``retired_params: ClassVar[Mapping[str, str]]`` (removed param -> migration
    hint); configuring one fails with that hint instead of the generic error.
    ``args`` are positional arguments the slot's contract fixes (e.g. a controller's
    gate), passed before any keyword.
    """
    cls = slot_class(
        slot,
        built_ins=built_ins,
        base=base,
        config_path=config_path,
        default=default,
        aliases=aliases,
    )
    _, _, params = slot_parts(slot if slot is not None else {})
    params_path = f"{config_path}.params"
    retired = getattr(cls, "retired_params", None) or {}
    hits = sorted(set(params) & set(retired))
    if hits:
        raise ConfigurationError(f"{params_path}.{hits[0]} was removed: {retired[hits[0]]}.")
    injected = dict(runtime_kwargs or {})
    clashes = sorted(set(params) & set(injected))
    if clashes:
        raise ConfigurationError(
            f"{params_path} {clashes} are supplied by the runtime and cannot be configured."
        )
    return instantiate_with_supported_kwargs(
        cls,
        {**injected, **params},
        args=args,
        strict_keys=params.keys(),
        config_path=params_path,
    )
