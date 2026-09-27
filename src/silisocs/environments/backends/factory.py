"""Factory functions for creating backend app instances.

Provides a single entry point for the game master to instantiate the correct
``BackendApp`` based on configuration.

Built-in backends are registered in ``_BUILTIN_BACKENDS`` by backend type name
to fully-qualified class path. Custom backends can set
``env.gm.backend.class_path`` in config.
"""

import logging
import os
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from silisocs.environments.backends.base import BackendApp
from silisocs.runtime.class_loading import instantiate_with_supported_kwargs, load_attr

if TYPE_CHECKING:
    from silisocs.runtime.io import EventLogger

_LOGGER = logging.getLogger(__name__)

_BUILTIN_BACKENDS: dict[str, str] = {
    "twitter_like": "silisocs.environments.backends.twitter_like.app.TwitterLikeApp",
    "reddit_like": "silisocs.environments.backends.reddit_like.app.RedditLikeApp",
    "mastodon": "silisocs.environments.backends.mastodon.apps.SocialNetworkApp",
    "resource_market": "silisocs.environments.backends.resource_market.app.ResourceMarketApp",
    "virtual_space": "silisocs.environments.backends.virtual_space.app.VirtualSpaceApp",
    "public_goods": "silisocs.environments.backends.public_goods.app.PublicGoodsApp",
    "messaging": "silisocs.environments.backends.messaging.app.MessagingApp",
}


# Backend classes actually instantiated in this process, keyed by the backend type
# that selected them. A custom backend's type is a free-form config string naming no
# importable class, so decorator-derived event semantics reach the class through
# this map.
_RUNTIME_BACKEND_CLASSES: dict[str, type[BackendApp]] = {}


def registered_backend_types() -> tuple[str, ...]:
    """Return built-in selector names for discovery surfaces."""
    return tuple(sorted(_BUILTIN_BACKENDS))


def runtime_backend_class(backend_type: str) -> type[BackendApp] | None:
    """Return the class instantiated for ``backend_type`` in this process, if any."""
    return _RUNTIME_BACKEND_CLASSES.get(str(backend_type or "").strip())


def resolve_backend_class(
    backend_type: str,
    *,
    class_path: str | None = None,
) -> type[BackendApp]:
    """Resolve a configured backend class without instantiating it."""
    resolved = str(class_path or _BUILTIN_BACKENDS.get(backend_type, "")).strip()
    if not resolved:
        available = ", ".join(registered_backend_types())
        raise ValueError(
            f"Unknown environment backend type: {backend_type!r}. "
            f"Available built-in types: {available}. Or provide class_path."
        )
    return _load_app_class(resolved)


def default_backend_db_filename(backend_type: str) -> str:
    """Return the default db filename convention for a backend type."""
    return f"{backend_type}.db"


def resolve_backend_db_path(
    output_dir: str,
    backend_type: str,
    db_path: str | None = None,
) -> str:
    """Compute the resolved backend database path for a game master.

    Single source of truth for the db path so the multi-GM collision guard and
    the actual app instantiation never diverge. An explicit ``db_path`` (e.g. a
    configured ``params.db_path``) is honored: an absolute path is used as-is,
    while a relative one is nested under ``output_dir``. Otherwise the
    default ``<output_dir>/<backend_type>.db`` convention is used.
    """
    root = str(output_dir or "")
    explicit = str(db_path or "").strip()
    if explicit:
        if os.path.isabs(explicit):
            return explicit
        return os.path.join(root, explicit)
    return os.path.join(root, default_backend_db_filename(backend_type))


def _load_app_class(class_path: str) -> type[BackendApp]:
    cls = load_attr(class_path)
    if not issubclass(cls, BackendApp):
        raise TypeError(f"Configured app class is not a BackendApp: {class_path}")
    return cls


def _record_runtime_backend_class(backend_type: str, cls: type[BackendApp]) -> None:
    from silisocs.environments.backends import event_semantics

    key = str(backend_type or "").strip()
    previous = _RUNTIME_BACKEND_CLASSES.get(key)
    if previous is not None and previous is not cls:
        _LOGGER.debug(
            "Backend type %r now resolves to %s.%s (was %s.%s); class-declared "
            "capabilities will read from the newer class.",
            key,
            cls.__module__,
            cls.__name__,
            previous.__module__,
            previous.__name__,
        )
    _RUNTIME_BACKEND_CLASSES[key] = cls
    event_semantics._RESOLVED_EVENT_SEMANTICS.pop(key, None)


def _validate_checkpoint_contract(cls: type[BackendApp]) -> None:
    """Reject a backend that claims checkpoint authority it cannot deliver.

    ``provides_checkpoint_state`` is what makes restore skip the configured restore
    strategy and trust this backend's snapshot, so inheriting the base no-ops would
    silently restore nothing.
    """
    if not cls.provides_checkpoint_state:
        return
    inherited = [
        name
        for name in ("get_state", "set_state")
        if getattr(cls, name) is getattr(BackendApp, name)
    ]
    if not inherited:
        return
    raise ValueError(
        f"{cls.__module__}.{cls.__name__} sets provides_checkpoint_state=True but inherits "
        f"BackendApp's no-op {' and '.join(f'{name}()' for name in inherited)}, so a checkpoint "
        "of this backend would restore nothing. Override both get_state() and set_state(), or "
        "set provides_checkpoint_state=False and configure a sim.checkpoint.restore strategy "
        "(see docs/configuration.md#checkpointing)."
    )


def create_backend_app(backend_type: str, **kwargs: Any) -> BackendApp:
    """Create and return a BackendApp for the given backend type.

    Parameters
    ----------
    backend_type:
        Built-in environment selector (see ``_BUILTIN_BACKENDS``) or any
        string when ``class_path`` is also provided in kwargs.
    **kwargs:
        Common keys: ``action_logger``, ``app_description``, ``db_path``,
        ``perform_operations``, ``class_path``, ``params``.

    Returns
    -------
    BackendApp
        A configured backend instance.
    """
    action_logger = kwargs.get("action_logger")
    app_description = kwargs.get("app_description", "")
    class_path = str(kwargs.get("class_path") or "").strip()
    backend_params = dict(kwargs.get("params") or {})

    cls = resolve_backend_class(backend_type, class_path=class_path)
    _validate_checkpoint_contract(cls)
    _record_runtime_backend_class(backend_type, cls)

    # Resolve the db path from a single source so an explicit ``params.db_path``
    # override and the default ``<backend_type>.db`` convention match exactly what
    # the multi-GM collision guard checks (see ``resolve_backend_db_path``). The
    # caller passes ``db_path`` already nested under the run output dir; a relative
    # ``params.db_path`` override is nested under that same root rather than
    # silently clobbering it with an un-rooted path.
    base_db_path = str(kwargs.get("db_path") or default_backend_db_filename(backend_type))
    output_dir = os.path.dirname(base_db_path)
    params_db_path = backend_params.pop("db_path", None)
    if params_db_path is not None:
        db_path = resolve_backend_db_path(output_dir, backend_type, db_path=params_db_path)
    else:
        db_path = base_db_path

    init_kwargs: dict[str, Any] = {
        "action_logger": action_logger,
        "db_path": db_path,
        "perform_operations": kwargs.get("perform_operations", False),
    }
    # An unset description keeps the backend's own default rather than blanking it.
    if app_description:
        init_kwargs["app_description"] = app_description
    init_kwargs.update(backend_params)

    return cast(
        BackendApp,
        instantiate_with_supported_kwargs(
            cls,
            init_kwargs,
            strict_keys=backend_params.keys(),
            config_path=f"env params for backend '{backend_type}'",
        ),
    )


def backend_config_type(backend_config: Mapping[str, Any]) -> str:
    """Return a game master backend config's required ``backend_type``."""
    backend_type = str(dict(backend_config or {}).get("backend_type") or "").strip()
    if not backend_type:
        raise ValueError("backend_config.backend_type is required.")
    return backend_type


def build_game_master_backend(backend_config: Mapping[str, Any], *, gm_name: str) -> Any:
    """Create one game master's backend, wired with its loggers, aliases, and filters.

    ``backend_config`` is the GM's resolved backend block (``backend_type``,
    ``output_dir``, ``class_path``, ``params``, action aliases/filters, ...).
    """
    cfg = dict(backend_config or {})
    backend_type = backend_config_type(cfg)
    output_dir = str(cfg.get("output_dir") or "")
    static_fields = {"gm_name": gm_name, "backend_type": backend_type}
    action_logger = _event_logger("action", output_dir, static_fields)
    backend = create_backend_app(
        backend_type=backend_type,
        action_logger=action_logger,
        perform_operations=bool(cfg.get("perform_operations", False)),
        app_description=str(cfg.get("app_description") or ""),
        db_path=os.path.join(output_dir, f"{backend_type}.db"),
        class_path=cfg.get("class_path"),
        params=dict(cfg.get("params") or {}),
    )
    # The factory can only pass action_logger to a constructor that names it (the
    # shipped dataclass backends declare the field). A hand-written __init__ that
    # omits it — or swallows it in **kwargs — would otherwise leave the class
    # default None and silently write no action_events.jsonl, so guarantee it here
    # the same way exposure/harness loggers are wired. The guard keeps a logger a
    # custom constructor installed itself.
    if getattr(backend, "action_logger", None) is None:
        backend.action_logger = action_logger
    # Exposure logger (what each agent SAW): a sibling of action_events.jsonl in
    # the same per-GM directory. Written only when an observe component logs to
    # it, so the file/writer-thread never materialize for runs that don't.
    backend.exposure_logger = _event_logger("exposure", output_dir, static_fields)
    # Harness-event logger (per-call detail of harness-agent tool loops): a sibling of
    # action_events.jsonl in the same per-GM directory. Written only when a harness
    # agent's Tool Bridge logs to it, so the file/writer never materialize otherwise.
    backend.harness_logger = _event_logger("harness", output_dir, static_fields)
    # Apply config-driven agent-facing action renames/aliases before filters so
    # enabled/excluded lists may reference either canonical or aliased names.
    action_aliases = cfg.get("action_aliases")
    if action_aliases and hasattr(backend, "set_action_aliases"):
        backend.set_action_aliases(action_aliases)
    _apply_action_filters(backend, cfg, gm_name=gm_name, backend_type=backend_type)
    return backend


def _event_logger(kind: str, output_dir: str, static_fields: dict[str, str]) -> "EventLogger":
    """Build a ``<kind>_events.jsonl`` logger in ``output_dir``, starting at episode 0."""
    # Imported here: runtime.io pulls in omegaconf, and Studio imports this module
    # at bind time (registered_backend_types) without building any backend.
    from silisocs.runtime.io import EventLogger

    logger = EventLogger(
        kind,
        os.path.join(output_dir, f"{kind}_events.jsonl"),
        static_fields=static_fields,
    )
    logger.episode_idx = 0
    return logger


def _action_names(value: Any) -> list[str]:
    """Return a configured action-name list (or single name) as stripped strings."""
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [str(action).strip() for action in value]
    return [str(value).strip()]


def _apply_action_filters(
    backend: Any, cfg: Mapping[str, Any], *, gm_name: str, backend_type: str
) -> None:
    """Apply ``enabled_actions``/``excluded_actions``, then check agents can still act."""
    enabled_actions = cfg.get("enabled_actions")
    excluded_actions = cfg.get("excluded_actions")
    excluded = _action_names(excluded_actions) if excluded_actions is not None else None
    # ``keep_finished`` (resolved by the construction layer from every turn policy
    # that can drive this GM) keeps the FINISHED control action callable.
    keep_finished = bool(cfg.get("keep_finished"))
    if keep_finished and excluded and any(name.upper() == "FINISHED" for name in excluded):
        raise ValueError("open_ended turn policy requires FINISHED; do not exclude it.")
    if enabled_actions is not None:
        actions = _action_names(enabled_actions)
        if keep_finished and "FINISHED" not in {name.upper() for name in actions}:
            actions.append("FINISHED")
        backend.set_action_filters(enabled_actions=actions, excluded_actions=excluded)
    elif excluded is not None:
        backend.set_action_filters(enabled_actions=None, excluded_actions=excluded)
    _validate_action_surface(
        backend,
        gm_name=gm_name,
        backend_type=backend_type,
        filtered=enabled_actions is not None or excluded is not None,
        enabled_actions=enabled_actions,
        excluded_actions=excluded_actions,
    )


def _callable_actions(actions: Iterable[Any]) -> list[str]:
    """Action names an agent can actually act with (FINISHED only ends a turn)."""
    return sorted(
        action.selectable_name
        for action in actions
        if str(action.selectable_name).upper() != "FINISHED"
    )


def _validate_action_surface(
    backend: Any,
    *,
    gm_name: str,
    backend_type: str,
    filtered: bool,
    enabled_actions: Any,
    excluded_actions: Any,
) -> None:
    """Fail fast when a game master's agents would have nothing to call.

    FINISHED is a control token rather than a capability, so a catalog holding
    only it leaves agents unable to do anything. Reaching that through filters is
    always a config bug — most often ``enabled_actions: []``, which reads like "no
    filter" but is an empty allow-list. A backend that simply declares no actions
    is only a warning: an update-only world backend is a legitimate (if unusual)
    shape.
    """
    # Every configured backend is a BackendApp (the factory enforces it), so the
    # catalog reader is always there; a duck-typed stub injected past the factory
    # has no catalog to judge.
    catalog = getattr(backend, "actions", None)
    if not callable(catalog):
        return
    if _callable_actions(catalog()):
        return
    declared = sorted(_callable_actions(backend._all_actions()))
    if not filtered:
        _LOGGER.warning(
            "Game master %r: backend %r declares no @app_action methods, so agents on this "
            "game master cannot act. Ignore this if the backend is update-only.",
            gm_name,
            backend_type,
        )
        return
    raise ValueError(
        f"Game master {gm_name!r}: backend {backend_type!r} exposes no callable actions after "
        f"applying action filters (enabled_actions={enabled_actions!r}, "
        f"excluded_actions={excluded_actions!r}), so agents on this game master would have nothing "
        "to do. Note that 'enabled_actions: []' is an empty allow-list meaning 'expose no "
        "actions'; use 'enabled_actions: null' to expose every action. Declared actions: "
        f"{declared}."
    )
