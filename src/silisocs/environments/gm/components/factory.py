"""Factory helpers for configurable GM components loaded from YAML."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, cast

from silisocs.environments.backends.social.app import SocialBackendApp
from silisocs.environments.gm.components.base import (
    ActionPromptComponent,
    InitializeComponent,
    NextActingComponent,
    ObservationComponent,
    ResolveComponent,
    UpdateComponent,
)
from silisocs.environments.gm.context import GameMasterContext
from silisocs.runtime.class_loading import (
    instantiate_with_supported_kwargs,
    slot_parts,
    supported_kwargs,
)
from silisocs.runtime.class_loading import load_class as _load_class

_INITIALIZE_BUILT_INS = {
    "none": "silisocs.environments.gm.components.initialize.NoOpGameMasterInitializer",
    "disabled": "silisocs.environments.gm.components.initialize.NoOpGameMasterInitializer",
    "social_media": (
        "silisocs.environments.gm.components.social_media.initialize."
        "SocialMediaGameMasterInitializer"
    ),
    "app_initialize": (
        "silisocs.environments.gm.components.initialize.AppInitializeGameMasterInitializer"
    ),
}

_ACTION_PROMPT_BUILT_INS = {
    "default": ("silisocs.environments.gm.components.action_prompt.DefaultActionPromptComponent"),
}

_OBSERVE_BUILT_INS = {
    "app_observation": "silisocs.environments.gm.components.observe.AppObservationComponent",
    "timeline_every_turn": (
        "silisocs.environments.gm.components.social_media.observe.TimelineMakeObservation"
    ),
    "episode_only": "silisocs.environments.gm.components.observe.EpisodeObservation",
}

_RESOLVE_BUILT_INS = {
    "parsed_action": (
        "silisocs.environments.gm.components.social_media.resolve.ParsedActionResolveComponent"
    ),
    "generic_action": ("silisocs.environments.gm.components.resolve.GenericActionResolveComponent"),
    "tool_calling": ("silisocs.environments.gm.components.resolve.ToolCallingResolveComponent"),
}

_NEXT_ACTING_BUILT_INS = {
    "all_agents": "silisocs.environments.gm.components.next_acting.AllAgentsNextActing",
    "fixed_order": "silisocs.environments.gm.components.next_acting.FixedOrderNextActing",
}

# Config-derived activity models moved from this (environment) slot to the sim
# layer. A stale config naming them here gets a migration hint instead of a
# generic unknown-built-in error.
_MOVED_TO_PARTICIPATION = ("activity_markov", "activity_probability")


def _reject_moved_next_acting(slot_cfg: Mapping[str, Any] | None) -> None:
    built_in = str((dict(slot_cfg or {})).get("built_in") or "").strip()
    if built_in in _MOVED_TO_PARTICIPATION:
        raise ValueError(
            f"env.gm.components.next_acting.built_in='{built_in}' has moved to the sim "
            f"layer: set sim.engine.participation.built_in='{built_in}' (same params, "
            "minus agent_names) and use next_acting 'all_agents' or 'fixed_order' here. "
            "Participation filters the step roster before every GM's next_acting runs."
        )


_UPDATE_BUILT_INS = {
    "app_update": "silisocs.environments.gm.components.app_update.AppUpdateComponent",
    "disabled": "silisocs.environments.gm.components.base.NoOpUpdateComponent",
    "none": "silisocs.environments.gm.components.base.NoOpUpdateComponent",
    "social_recommendation": (
        "silisocs.environments.gm.components.social_media.update."
        "SocialRecommendationUpdateComponent"
    ),
}


def component_built_ins() -> dict[str, tuple[str, ...]]:
    """Return the canonical selectable names for every GM component slot."""
    return {
        role: tuple(sorted(values))
        for role, values in {
            "initialize": _INITIALIZE_BUILT_INS,
            "action_prompt": _ACTION_PROMPT_BUILT_INS,
            "observe": _OBSERVE_BUILT_INS,
            "resolve": _RESOLVE_BUILT_INS,
            "next_acting": _NEXT_ACTING_BUILT_INS,
            "update": _UPDATE_BUILT_INS,
        }.items()
    }


_MULTI_INSTANCE_RESERVED_KEYS = {
    "built_in",
    "class_path",
    "params",
    "instances",
    "flow_map",
}


def _build_from_slot(
    slot_cfg: Mapping[str, Any] | None,
    *,
    built_ins: Mapping[str, type[Any] | str],
    default_built_in: str,
    runtime_kwargs: Mapping[str, Any] | None = None,
    expected_base: type[Any] | None = None,
) -> Any:
    """Build a component from a slot config, using class_path or a built-in name.

    A ``class_path`` component must subclass ``expected_base`` (the slot's role ABC),
    so naming the wrong kind of class fails loudly at build time — with the required
    role named — instead of as a late ``AttributeError`` mid-run. Built-ins are trusted
    and never re-checked.
    """
    cls = _slot_class(
        slot_cfg,
        built_ins=built_ins,
        default_built_in=default_built_in,
        expected_base=expected_base,
    )
    params = slot_parts(slot_cfg or {})[2]
    all_kwargs = {**(runtime_kwargs or {}), **params}
    return _instantiate_with_supported_kwargs(cls, all_kwargs, config_param_keys=params.keys())


def _slot_class(
    slot_cfg: Mapping[str, Any] | None,
    *,
    built_ins: Mapping[str, type[Any] | str],
    default_built_in: str,
    expected_base: type[Any] | None = None,
) -> type[Any]:
    """Return the class a slot selects (``class_path`` wins over ``built_in``)."""
    built_in, class_path, _ = slot_parts(slot_cfg or {})
    if class_path:
        cls = _load_class(class_path)
        if expected_base is not None and not issubclass(cls, expected_base):
            raise TypeError(
                f"Component class_path '{class_path}' must subclass "
                f"{expected_base.__name__} to fill this slot."
            )
        return cls
    built_in = built_in or default_built_in
    if built_in not in built_ins:
        options = ", ".join(sorted(built_ins))
        raise ValueError(f"Unknown built_in '{built_in}'. Available: {options}")
    target = built_ins[built_in]
    return _load_class(target) if isinstance(target, str) else target


def _instantiate_with_supported_kwargs(
    cls: type[Any],
    kwargs: Mapping[str, Any],
    *,
    config_param_keys: Any = (),
) -> Any:
    """Instantiate a class using only kwargs supported by its constructor.

    Components declaring ``observation_params`` bundle their config into that one
    mapping, so their individual keys are not checkable against the signature.
    """
    supported = supported_kwargs(cls)
    if supported is not None and "observation_params" in supported:
        config_param_keys = ()
    return instantiate_with_supported_kwargs(cls, kwargs, strict_keys=config_param_keys)


def _class_to_kebab_case(class_name: str) -> str:
    """Convert ClassName to kebab-case.

    Examples
    --------
        TimelineMakeObservation -> timeline_make_observation
        EpisodeObservation -> episode_observation
        ParsedActionResolveComponent -> parsed_action_resolve_component
    """
    kebab = re.sub(r"(?<!^)(?=[A-Z])", "_", class_name)
    return kebab.lower()


def _slot_instances_cfg(slot_cfg: Mapping[str, Any] | None) -> dict[str, Any]:
    cfg = dict(slot_cfg or {})
    if "instances" in cfg:
        if not isinstance(cfg["instances"], Mapping):
            raise TypeError("GM component `instances` must be a mapping.")
        return {str(key): value for key, value in dict(cfg["instances"]).items()}
    return {
        str(key): value for key, value in cfg.items() if key not in _MULTI_INSTANCE_RESERVED_KEYS
    }


def _instance_key(role: str, instance_name: str, component: Any) -> str:
    raw = str(instance_name or "").strip()
    if raw:
        return f"{role}__{raw}"
    return f"{role}__{_class_to_kebab_case(component.__class__.__name__)}"


def build_initialize_component(
    slot_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext | None = None,
) -> InitializeComponent:
    """Build one GM initialize component."""
    return cast(
        InitializeComponent,
        _build_from_slot(
            slot_cfg,
            built_ins=_INITIALIZE_BUILT_INS,
            expected_base=InitializeComponent,
            default_built_in="none",
            runtime_kwargs={"context": context},
        ),
    )


def build_initialize_components(
    slots_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext | None = None,
) -> dict[str, InitializeComponent]:
    """Build multiple initialize component instances."""
    components: dict[str, InitializeComponent] = {}
    for instance_name, instance_config in _slot_instances_cfg(slots_cfg).items():
        component = build_initialize_component(instance_config, context=context)
        components[_instance_key("initialize", instance_name, component)] = component
    return components


def build_action_prompt_component(
    slot_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext | None = None,
    action_prompt_template: str,
    enable_tool_calling: bool,
    tool_calling_mode: str = "single",
) -> ActionPromptComponent:
    """Build one action-prompt component."""
    return cast(
        ActionPromptComponent,
        _build_from_slot(
            slot_cfg,
            built_ins=_ACTION_PROMPT_BUILT_INS,
            expected_base=ActionPromptComponent,
            default_built_in="default",
            runtime_kwargs={
                "context": context,
                "backend": context.backend if context is not None else None,
                "action_prompt_template": action_prompt_template,
                "enable_tool_calling": enable_tool_calling,
                "tool_calling_mode": tool_calling_mode,
            },
        ),
    )


def build_action_prompt_components(
    slots_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext | None = None,
    action_prompt_template: str,
    enable_tool_calling: bool,
    tool_calling_mode: str = "single",
) -> dict[str, ActionPromptComponent]:
    """Build multiple action-prompt component instances."""
    components: dict[str, ActionPromptComponent] = {}
    for instance_name, instance_config in _slot_instances_cfg(slots_cfg).items():
        component = build_action_prompt_component(
            instance_config,
            context=context,
            action_prompt_template=action_prompt_template,
            enable_tool_calling=enable_tool_calling,
            tool_calling_mode=tool_calling_mode,
        )
        components[_instance_key("action_prompt", instance_name, component)] = component
    return components


def build_observe_components(
    slots_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext,
    episode_observation_flow: str = "fixed_pre",
) -> dict[str, ObservationComponent]:
    """Build multiple observe component instances from config.

    Args:
        slots_cfg: Dict of {instance_name: instance_config}.
        Other args: Passed as runtime_kwargs to all instances.

    Returns
    -------
        Dict of {component_key: component_instance} where keys are
        "observe__{instance_name}".
    """
    components: dict[str, ObservationComponent] = {}
    for instance_name, instance_config in _slot_instances_cfg(slots_cfg).items():
        component = build_observe_component(
            instance_config,
            context=context,
            episode_observation_flow=episode_observation_flow,
        )

        components[_instance_key("observe", instance_name, component)] = component

    return components


def build_observe_component(
    slot_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext,
    episode_observation_flow: str = "fixed_pre",
) -> ObservationComponent:
    """Build a single observe component from slot config."""
    episode_observation_flows = (
        [episode_observation_flow]
        if isinstance(episode_observation_flow, str)
        else list(episode_observation_flow or [])
    )
    return cast(
        ObservationComponent,
        _build_from_slot(
            slot_cfg,
            built_ins=_OBSERVE_BUILT_INS,
            expected_base=ObservationComponent,
            # The timeline default only makes sense for a backend that has one:
            # it calls SocialBackendApp-only methods, so a config that omits this
            # slot on a generic backend would otherwise crash mid-run. Social
            # backends keep the long-standing default.
            default_built_in=(
                "timeline_every_turn"
                if isinstance(context.backend, SocialBackendApp)
                else "app_observation"
            ),
            runtime_kwargs={
                "context": context,
                "model": context.model,
                "agent_names": list(context.agent_names),
                "backend": context.backend,
                "agent_flow_tags": dict(context.agent_flow_tags),
                "episode_observation_flow": episode_observation_flow,
                "episode_observation_flows": episode_observation_flows,
                # ``or {}`` (not a get default): a slot may set ``params: null`` to
                # clear params a merged config group supplied, and null is a
                # present key.
                "observation_params": dict(
                    (slot_cfg or {}).get("params") or {} if isinstance(slot_cfg, Mapping) else {}
                ),
            },
        ),
    )


def default_resolve_built_in(backend: Any, *, action_mode: str = "custom") -> str:
    """Return the resolve built-in for a slot naming none, chosen by backend capability.

    ``backend`` is a backend instance or class. Generic action mode always reads
    the domain-neutral ``generic_action`` (``ACTION: <name>`` / ``<param>: <value>``).
    Custom mode's ACTION TYPE / TARGET ID / CONTENT format is the social custom
    mode (``parsed_action``, dispatched through the backend's declared custom
    verbs), so it is the default only on a SocialBackendApp; any other backend
    gets ``generic_action`` too — the same capability rule as the observe default.
    """
    if str(action_mode or "custom").strip().lower() == "generic":
        return "generic_action"
    backend_cls = backend if isinstance(backend, type) else type(backend)
    return "parsed_action" if issubclass(backend_cls, SocialBackendApp) else "generic_action"


def resolve_component_class(
    slot_cfg: Mapping[str, Any] | None,
    *,
    backend: Any,
    action_mode: str = "custom",
) -> type[ResolveComponent]:
    """Return the resolve class a slot selects, without building it.

    ``class_path`` wins over ``built_in``; a slot naming neither gets
    :func:`default_resolve_built_in` for ``backend`` (an instance or class). Lets
    config validation ask the selected class for its declared capabilities
    (``consumes_tool_calls``) before any game master exists.
    """
    return cast(
        type[ResolveComponent],
        _slot_class(
            slot_cfg,
            built_ins=_RESOLVE_BUILT_INS,
            default_built_in=default_resolve_built_in(backend, action_mode=action_mode),
            expected_base=ResolveComponent,
        ),
    )


def build_resolve_component(
    slot_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext,
    action_prompt_template: str,
    agents_by_name: Mapping[str, Any] | None = None,
) -> ResolveComponent:
    """Build resolve component from slot config."""
    return cast(
        ResolveComponent,
        _build_from_slot(
            slot_cfg,
            built_ins=_RESOLVE_BUILT_INS,
            expected_base=ResolveComponent,
            default_built_in=default_resolve_built_in(context.backend),
            runtime_kwargs={
                "context": context,
                "backend": context.backend,
                "model": context.model,
                "action_prompt_template": action_prompt_template,
                "agents_by_name": agents_by_name or {agent.name: agent for agent in context.agents},
                "agent_flow_tags": dict(context.agent_flow_tags),
            },
        ),
    )


def build_next_acting_component(
    slot_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext,
    sim_roles: Mapping[str, str] | None = None,
) -> NextActingComponent:
    """Build next-acting component from slot config."""
    _reject_moved_next_acting(slot_cfg)
    return cast(
        NextActingComponent,
        _build_from_slot(
            slot_cfg,
            built_ins=_NEXT_ACTING_BUILT_INS,
            expected_base=NextActingComponent,
            default_built_in="all_agents",
            runtime_kwargs={
                "context": context,
                "agent_names": list(context.agent_names),
                "sim_roles": dict(sim_roles or {}),
                "sequence": list(context.agent_names),
            },
        ),
    )


def build_update_component(
    slot_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext | None = None,
) -> UpdateComponent:
    """Build update component from slot config."""
    return cast(
        UpdateComponent,
        _build_from_slot(
            slot_cfg,
            built_ins=_UPDATE_BUILT_INS,
            expected_base=UpdateComponent,
            default_built_in="none",
            runtime_kwargs=(
                {"context": context, "backend": context.backend} if context is not None else {}
            ),
        ),
    )


def build_resolve_components(
    slots_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext,
    action_prompt_template: str,
    agents_by_name: Mapping[str, Any] | None = None,
) -> dict[str, ResolveComponent]:
    """Build multiple resolve component instances."""
    components: dict[str, ResolveComponent] = {}
    for instance_name, instance_config in _slot_instances_cfg(slots_cfg).items():
        component = build_resolve_component(
            instance_config,
            context=context,
            action_prompt_template=action_prompt_template,
            agents_by_name=agents_by_name,
        )
        components[_instance_key("resolve", instance_name, component)] = component
    return components


def build_next_acting_components(
    slots_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext,
    sim_roles: Mapping[str, str] | None = None,
) -> dict[str, NextActingComponent]:
    """Build multiple next-acting component instances."""
    components: dict[str, NextActingComponent] = {}
    for instance_name, instance_config in _slot_instances_cfg(slots_cfg).items():
        component = build_next_acting_component(
            instance_config,
            context=context,
            sim_roles=sim_roles,
        )
        components[_instance_key("next_acting", instance_name, component)] = component
    return components


def build_update_components(
    slots_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext | None = None,
) -> dict[str, UpdateComponent]:
    """Build multiple update component instances."""
    components: dict[str, UpdateComponent] = {}
    for instance_name, instance_config in _slot_instances_cfg(slots_cfg).items():
        component = build_update_component(instance_config, context=context)
        components[_instance_key("update", instance_name, component)] = component
    return components


def generic_component_defaults(backend: Any, *, tool_calling_mode: str = "none") -> dict[str, str]:
    """Return the component built-in, per role, a backend runs with in generic action mode.

    ``backend`` is a backend instance or class. The domain-neutral set: the
    backend's own ``initialize`` hook (``app_initialize``), the observe default a
    slot naming none gets for this backend, no scheduled update, the default
    action prompt, and :func:`default_resolve_built_in` in ``generic`` action
    mode — or ``tool_calling`` when ``tool_calling_mode`` is ``single``/``multi``.
    Config authors (Studio's composer) write these instead of restating the
    capability rules.
    """
    backend_cls = backend if isinstance(backend, type) else type(backend)
    tool_calling = str(tool_calling_mode or "none").strip().lower() in {"single", "multi"}
    return {
        "initialize": "app_initialize",
        "observe": (
            "timeline_every_turn"
            if issubclass(backend_cls, SocialBackendApp)
            else "app_observation"
        ),
        "update": "none",
        "action_prompt": "default",
        "resolve": (
            "tool_calling"
            if tool_calling
            else default_resolve_built_in(backend_cls, action_mode="generic")
        ),
    }
