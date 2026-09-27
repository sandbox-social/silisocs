"""Build GM components from their YAML slots: one role table, one build function.

Every component role is a ``{built_in | class_path, params}`` slot (resolved by
:func:`silisocs.runtime.class_loading.build_slot`). :data:`ROLE_SPECS` is the single
place each role's built-ins, base class, default and runtime kwargs are written; the
game master (construction and hot-swap) and the exported ``build_<role>_component``
wrappers all go through :func:`build_component` / :func:`build_role_components`.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from silisocs.environments.backends.social.app import SocialBackendApp
from silisocs.environments.gm.components.base import (
    ActionPromptComponent,
    BaseComponent,
    InitializeComponent,
    NextActingComponent,
    ObservationComponent,
    ResolveComponent,
    UpdateComponent,
)
from silisocs.environments.gm.context import GameMasterContext
from silisocs.runtime.class_loading import build_slot, slot_class, slot_parts


@dataclass(frozen=True)
class ComponentWiring:
    """The live game-master wiring every role draws its runtime kwargs from."""

    context: GameMasterContext | None
    action_prompt_template: str = ""
    enable_tool_calling: bool = False
    tool_calling_mode: str = "single"
    sim_roles: Mapping[str, str] = field(default_factory=dict)
    action_mode: str = "custom"

    @property
    def backend(self) -> Any:
        return self.context.backend if self.context is not None else None


@dataclass(frozen=True)
class RoleSpec:
    """One component role: its base class, built-ins, default and runtime kwargs.

    ``runtime_kwargs(wiring)`` are framework-supplied (passed only where the class
    declares them); ``params`` stay the user's strict constructor arguments.
    ``owned_params`` are slot params the game master consumes itself — popped before
    the build and handed to ``bind(component, owned, wiring)`` — so every class in the
    role (custom ones too) gets that behaviour without declaring the param.
    """

    base: type[BaseComponent]
    built_ins: Mapping[str, str]
    default: Callable[[ComponentWiring], str]
    runtime_kwargs: Callable[[ComponentWiring], dict[str, Any]]
    owned_params: frozenset[str] = frozenset()
    bind: Callable[[Any, Mapping[str, Any], ComponentWiring], None] | None = None
    # Built-in names that moved elsewhere -> the migration message.
    retired_built_ins: Mapping[str, str] = field(default_factory=dict)


_GM = "silisocs.environments.gm.components"


def _default_observe(backend: Any) -> str:
    """The observe built-in a slot naming none gets: a timeline only where one exists."""
    backend_cls = backend if isinstance(backend, type) else type(backend)
    return "timeline_every_turn" if issubclass(backend_cls, SocialBackendApp) else "app_observation"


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


def _context_kwargs(wiring: ComponentWiring, *names: str) -> dict[str, Any]:
    context = wiring.context
    if context is None:
        return {"context": None} if "context" in names else {}
    values = {
        "context": context,
        "backend": context.backend,
        "model": context.model,
        "agent_names": list(context.agent_names),
        "agent_flow_tags": dict(context.agent_flow_tags),
        "agents_by_name": {agent.name: agent for agent in context.agents},
    }
    return {name: values[name] for name in names}


def _bind_flow_action_filters(
    component: ResolveComponent, owned: Mapping[str, Any], wiring: ComponentWiring
) -> None:
    if owned.get("flow_action_filters"):
        component.set_flow_action_filters(
            owned["flow_action_filters"],
            backend=wiring.backend,
            agent_flow_tags=wiring.context.agent_flow_tags if wiring.context else None,
        )


_NO_OP_INITIALIZE = f"{_GM}.initialize.NoOpGameMasterInitializer"
_NO_OP_UPDATE = f"{_GM}.base.NoOpUpdateComponent"

ROLE_SPECS: dict[str, RoleSpec] = {
    "initialize": RoleSpec(
        base=InitializeComponent,
        built_ins={
            "none": _NO_OP_INITIALIZE,
            "disabled": _NO_OP_INITIALIZE,
            "social_media": f"{_GM}.social_media.initialize.SocialMediaGameMasterInitializer",
            "app_initialize": f"{_GM}.initialize.AppInitializeGameMasterInitializer",
        },
        default=lambda wiring: "none",
        runtime_kwargs=lambda wiring: _context_kwargs(wiring, "context"),
    ),
    "next_acting": RoleSpec(
        base=NextActingComponent,
        built_ins={
            "all_agents": f"{_GM}.next_acting.AllAgentsNextActing",
            "fixed_order": f"{_GM}.next_acting.FixedOrderNextActing",
        },
        default=lambda wiring: "all_agents",
        runtime_kwargs=lambda wiring: {
            **_context_kwargs(wiring, "context", "agent_names"),
            "sim_roles": dict(wiring.sim_roles),
        },
        # Config-derived activity models moved to the sim layer's participation slot.
        retired_built_ins={
            name: (
                f"env.gm.components.next_acting.built_in='{name}' has moved to the sim "
                f"layer: set sim.engine.participation.built_in='{name}' (same params, "
                "minus agent_names) and use next_acting 'all_agents' or 'fixed_order' here. "
                "Participation filters the step roster before every GM's next_acting runs."
            )
            for name in ("activity_markov", "activity_probability")
        },
    ),
    "action_prompt": RoleSpec(
        base=ActionPromptComponent,
        built_ins={"default": f"{_GM}.action_prompt.DefaultActionPromptComponent"},
        default=lambda wiring: "default",
        runtime_kwargs=lambda wiring: {
            **_context_kwargs(wiring, "context", "backend"),
            "action_prompt_template": wiring.action_prompt_template,
            "enable_tool_calling": wiring.enable_tool_calling,
            "tool_calling_mode": wiring.tool_calling_mode,
        },
    ),
    "observe": RoleSpec(
        base=ObservationComponent,
        built_ins={
            "app_observation": f"{_GM}.observe.AppObservationComponent",
            "timeline_every_turn": f"{_GM}.social_media.observe.TimelineMakeObservation",
            "episode_only": f"{_GM}.observe.EpisodeObservation",
        },
        default=lambda wiring: _default_observe(wiring.backend),
        runtime_kwargs=lambda wiring: _context_kwargs(
            wiring, "context", "model", "agent_names", "backend", "agent_flow_tags"
        ),
    ),
    "resolve": RoleSpec(
        base=ResolveComponent,
        built_ins={
            "parsed_action": f"{_GM}.social_media.resolve.ParsedActionResolveComponent",
            "generic_action": f"{_GM}.resolve.GenericActionResolveComponent",
            "tool_calling": f"{_GM}.resolve.ToolCallingResolveComponent",
        },
        default=lambda wiring: default_resolve_built_in(
            wiring.backend, action_mode=wiring.action_mode
        ),
        runtime_kwargs=lambda wiring: {
            **_context_kwargs(
                wiring, "context", "backend", "model", "agents_by_name", "agent_flow_tags"
            ),
            "action_prompt_template": wiring.action_prompt_template,
        },
        owned_params=frozenset({"flow_action_filters"}),
        bind=_bind_flow_action_filters,
    ),
    "update": RoleSpec(
        base=UpdateComponent,
        built_ins={
            "app_update": f"{_GM}.app_update.AppUpdateComponent",
            "disabled": _NO_OP_UPDATE,
            "none": _NO_OP_UPDATE,
            "social_recommendation": (
                f"{_GM}.social_media.update.SocialRecommendationUpdateComponent"
            ),
        },
        default=lambda wiring: "none",
        runtime_kwargs=lambda wiring: (
            _context_kwargs(wiring, "context", "backend") if wiring.context is not None else {}
        ),
    ),
}

COMPONENT_ROLES: tuple[str, ...] = tuple(ROLE_SPECS)

# Keys of a role slot that are not instance names (flat multi-instance form).
_MULTI_INSTANCE_RESERVED_KEYS = frozenset(
    {"built_in", "class_path", "params", "instances", "flow_map"}
)


def component_built_ins() -> dict[str, tuple[str, ...]]:
    """Return the canonical selectable names for every GM component slot."""
    return {role: tuple(sorted(spec.built_ins)) for role, spec in ROLE_SPECS.items()}


def _config_path(role: str, config_path: str | None) -> str:
    return config_path or f"env.gm.components.{role}"


def build_component(
    role: str,
    slot_cfg: Mapping[str, Any] | None,
    wiring: ComponentWiring,
    *,
    config_path: str | None = None,
) -> Any:
    """Build one ``role`` component from its slot with the GM's live ``wiring``."""
    spec = ROLE_SPECS[role]
    path = _config_path(role, config_path)
    built_in, class_path, params = slot_parts(slot_cfg or {})
    if built_in in spec.retired_built_ins:
        raise ValueError(spec.retired_built_ins[built_in])
    owned = {key: params.pop(key) for key in spec.owned_params if key in params}
    component = build_slot(
        {"built_in": built_in, "class_path": class_path, "params": params},
        built_ins=spec.built_ins,
        base=spec.base,
        config_path=path,
        default=spec.default(wiring),
        runtime_kwargs=spec.runtime_kwargs(wiring),
    )
    if spec.bind is not None:
        spec.bind(component, owned, wiring)
    return component


def _slot_instances_cfg(slot_cfg: Mapping[str, Any] | None) -> dict[str, Any]:
    cfg = dict(slot_cfg or {})
    if "instances" in cfg:
        if not isinstance(cfg["instances"], Mapping):
            raise TypeError("GM component `instances` must be a mapping.")
        return {str(key): value for key, value in dict(cfg["instances"]).items()}
    return {
        str(key): value for key, value in cfg.items() if key not in _MULTI_INSTANCE_RESERVED_KEYS
    }


def _class_to_snake_case(class_name: str) -> str:
    """``TimelineMakeObservation`` -> ``timeline_make_observation``."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", class_name).lower()


def _instance_key(role: str, instance_name: str, component: Any) -> str:
    raw = str(instance_name or "").strip()
    return f"{role}__{raw or _class_to_snake_case(type(component).__name__)}"


def build_role_components(
    role: str,
    slot_cfg: Mapping[str, Any] | None,
    wiring: ComponentWiring,
    *,
    instances: bool = True,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Build a role's primary component (key ``role``) and, with ``instances``, each
    named instance (key ``role__<name>``) of a multi-instance slot.
    """
    path = _config_path(role, config_path)
    built = {role: build_component(role, slot_cfg, wiring, config_path=path)}
    if not instances:
        return built
    nested = "instances" in dict(slot_cfg or {})
    for name, instance_cfg in _slot_instances_cfg(slot_cfg).items():
        instance_path = f"{path}.instances.{name}" if nested else f"{path}.{name}"
        component = build_component(role, instance_cfg, wiring, config_path=instance_path)
        built[_instance_key(role, name, component)] = component
    return built


# --------------------------------------------------------------------------- #
# Per-role wrappers (public API kept for tests, docs and programmatic callers)
# --------------------------------------------------------------------------- #


def build_initialize_component(
    slot_cfg: Mapping[str, Any] | None = None, *, context: GameMasterContext | None = None
) -> InitializeComponent:
    """Build one GM initialize component."""
    return cast(
        InitializeComponent, build_component("initialize", slot_cfg, ComponentWiring(context))
    )


def build_action_prompt_component(
    slot_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext | None = None,
    action_prompt_template: str,
    enable_tool_calling: bool,
    tool_calling_mode: str = "single",
) -> ActionPromptComponent:
    """Build one action-prompt component."""
    wiring = ComponentWiring(
        context,
        action_prompt_template=action_prompt_template,
        enable_tool_calling=enable_tool_calling,
        tool_calling_mode=tool_calling_mode,
    )
    return cast(ActionPromptComponent, build_component("action_prompt", slot_cfg, wiring))


def build_observe_component(
    slot_cfg: Mapping[str, Any] | None = None, *, context: GameMasterContext
) -> ObservationComponent:
    """Build a single observe component from slot config."""
    return cast(
        ObservationComponent, build_component("observe", slot_cfg, ComponentWiring(context))
    )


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
    spec = ROLE_SPECS["resolve"]
    return cast(
        type[ResolveComponent],
        slot_class(
            slot_cfg or {},
            built_ins=spec.built_ins,
            base=spec.base,
            config_path="env.gm.components.resolve",
            default=default_resolve_built_in(backend, action_mode=action_mode),
        ),
    )


def build_resolve_component(
    slot_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext,
    action_prompt_template: str = "",
    action_mode: str = "custom",
) -> ResolveComponent:
    """Build resolve component from slot config."""
    wiring = ComponentWiring(
        context, action_prompt_template=action_prompt_template, action_mode=action_mode
    )
    return cast(ResolveComponent, build_component("resolve", slot_cfg, wiring))


def build_next_acting_component(
    slot_cfg: Mapping[str, Any] | None = None,
    *,
    context: GameMasterContext | None,
    sim_roles: Mapping[str, str] | None = None,
) -> NextActingComponent:
    """Build next-acting component from slot config."""
    wiring = ComponentWiring(context, sim_roles=dict(sim_roles or {}))
    return cast(NextActingComponent, build_component("next_acting", slot_cfg, wiring))


def build_update_component(
    slot_cfg: Mapping[str, Any] | None = None, *, context: GameMasterContext | None = None
) -> UpdateComponent:
    """Build update component from slot config."""
    return cast(UpdateComponent, build_component("update", slot_cfg, ComponentWiring(context)))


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
    tool_calling = str(tool_calling_mode or "none").strip().lower() in {"single", "multi"}
    return {
        "initialize": "app_initialize",
        "observe": _default_observe(backend),
        "update": "none",
        "action_prompt": "default",
        "resolve": (
            "tool_calling"
            if tool_calling
            else default_resolve_built_in(backend, action_mode="generic")
        ),
    }
