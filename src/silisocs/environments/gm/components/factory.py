"""Build GM components from their YAML slots: one role table, one build function.

Every component role is a ``{built_in | class_path, params}`` slot (resolved by
:func:`silisocs.runtime.class_loading.build_slot`). :data:`ROLE_SPECS` is the single
place each role's built-ins, base class, default and runtime kwargs are written; the
game master (construction and hot-swap) and the exported ``build_<role>_component``
wrappers all go through :func:`build_component` / :func:`build_role_components`.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from silisocs.environments.gm.backend_set import BackendSet
from silisocs.environments.gm.components.backend_use import component_backend
from silisocs.environments.gm.components.base import (
    ActionPromptComponent,
    BaseComponent,
    InitializeComponent,
    NextActingComponent,
    ObservationComponent,
    ResolveComponent,
    UpdateComponent,
)
from silisocs.environments.gm.components.compose import ComposedComponent, backends_run_on
from silisocs.environments.gm.components.roles import COMPONENT_ROLES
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
    # Compiles a slot's own prompt text like the template (None: the template is
    # the backend's catalog, which a slot's own text does not replace).
    compile_prompt: Callable[[str, str], str] | None = None

    @property
    def backend(self) -> Any:
        return self.context.backend if self.context is not None else None


@dataclass(frozen=True)
class RoleSpec:
    """One component role: its base class, built-ins, default and runtime kwargs.

    ``default`` is the backend-neutral built-in an empty slot gets: it uses only what
    every backend has (``BackendApp``'s hooks and catalog), so it serves one backend
    or several alike.

    ``runtime_kwargs(wiring)`` are framework-supplied (passed only where the class
    declares them); ``params`` stay the user's strict constructor arguments.
    ``owned_params`` are slot params the game master consumes itself — popped before
    the build and handed to ``bind(component, owned, wiring)`` — so every class in the
    role (custom ones too) gets that behaviour without declaring the param.
    """

    base: type[BaseComponent]
    built_ins: Mapping[str, str]
    default: str
    runtime_kwargs: Callable[[ComponentWiring], dict[str, Any]]
    owned_params: frozenset[str] = frozenset()
    bind: Callable[[Any, Mapping[str, Any], ComponentWiring], None] | None = None
    # Built-in names that moved elsewhere -> the migration message.
    retired_built_ins: Mapping[str, str] = field(default_factory=dict)


_GM = "silisocs.environments.gm.components"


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
            "compose": f"{_GM}.compose.ComposedInitialize",
        },
        default="app_initialize",
        runtime_kwargs=lambda wiring: _context_kwargs(wiring, "context"),
    ),
    "next_acting": RoleSpec(
        base=NextActingComponent,
        built_ins={
            "all_agents": f"{_GM}.next_acting.AllAgentsNextActing",
            "fixed_order": f"{_GM}.next_acting.FixedOrderNextActing",
        },
        default="all_agents",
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
        default="default",
        runtime_kwargs=lambda wiring: {
            **_context_kwargs(wiring, "context", "backend"),
            "action_prompt_template": wiring.action_prompt_template,
            "compile_prompt": wiring.compile_prompt,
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
            "none": f"{_GM}.observe.NoObservation",
            "compose": f"{_GM}.compose.ComposedObservation",
        },
        default="app_observation",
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
        default="generic_action",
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
            "compose": f"{_GM}.compose.ComposedUpdate",
        },
        default="app_update",
        runtime_kwargs=lambda wiring: (
            _context_kwargs(wiring, "context", "backend") if wiring.context is not None else {}
        ),
    ),
}

if tuple(ROLE_SPECS) != COMPONENT_ROLES:  # pragma: no cover - import-time contract
    raise RuntimeError(f"ROLE_SPECS {tuple(ROLE_SPECS)} must list roles.COMPONENT_ROLES in order.")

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
    """Build one ``role`` component from its slot with the GM's live ``wiring``.

    The component gets the game master's backend, or the one of several it can run on
    (``backend_use.component_backend``, which refuses a backend lacking what the
    component's code uses). A ``compose``'s ``parts`` are built here, as components
    of the same role. On several backends, an initialize, observe or update component
    must run on every one of them (each backend's world is set up, shown and advanced).
    """
    component = _build(role, slot_cfg, wiring, config_path=config_path)
    if role in _LIFECYCLE_ROLES and isinstance(wiring.backend, BackendSet):
        _require_every_backend(role, component, wiring.backend, _config_path(role, config_path))
    return component


def _build(
    role: str,
    slot_cfg: Mapping[str, Any] | None,
    wiring: ComponentWiring,
    *,
    config_path: str | None = None,
) -> Any:
    spec = ROLE_SPECS[role]
    path = _config_path(role, config_path)
    built_in, class_path, params = slot_parts(slot_cfg or {})
    if built_in in spec.retired_built_ins:
        raise ValueError(spec.retired_built_ins[built_in])
    owned = {key: params.pop(key) for key in spec.owned_params if key in params}
    slot = {"built_in": built_in, "class_path": class_path, "params": params}
    cls = slot_class(
        slot, built_ins=spec.built_ins, base=spec.base, config_path=path, default=spec.default
    )
    backend = component_backend(cls, wiring.backend, path=path)
    if backend is not wiring.backend and role in _ACTING_ROLES:
        raise TypeError(_acting_on_one(role, cls, wiring.backend, backend, path))
    if backend is not wiring.backend and wiring.context is not None:
        wiring = dataclasses.replace(
            wiring, context=dataclasses.replace(wiring.context, backend=backend)
        )
    if issubclass(cls, ComposedComponent):
        params["parts"] = _build_parts(role, params.get("parts"), wiring, path=path)
    component = build_slot(
        slot,
        built_ins=spec.built_ins,
        base=spec.base,
        config_path=path,
        default=spec.default,
        runtime_kwargs=spec.runtime_kwargs(wiring),
    )
    if spec.bind is not None:
        spec.bind(component, owned, wiring)
    return component


# Roles that run each backend's own hook by default: their component must reach
# every backend, or that backend's world is never set up, shown or advanced.
_LIFECYCLE_ROLES = frozenset({"initialize", "observe", "update"})


def _require_every_backend(role: str, component: Any, backends: BackendSet, path: str) -> None:
    reached = {id(backend) for backend in backends_run_on(component, backends)}
    missing = [name for name, backend in backends.backends.items() if id(backend) not in reached]
    if not missing:
        return
    on = [name for name, backend in backends.backends.items() if id(backend) in reached]
    parts = ", ".join(f"{{backend: {name}}}" for name in missing)
    if isinstance(component, ComposedComponent):
        fix = f"add a part for each: {parts}"
    else:
        named = ", ".join(f"{{backend: {name}, <this slot>}}" for name in on)
        fix = f"make it a compose: built_in: compose, params: {{parts: [{named}, {parts}]}}"
    raise ValueError(
        f"{path}: {type(component).__name__} runs on backend(s) {on} only, so this game "
        f"master's backend(s) {missing} would get no {role}. To give each backend its own, "
        f"{fix} (a part naming only a backend runs that backend's own {role}; "
        f"{{backend: <name>, built_in: none}} leaves it out on purpose)."
    )


# Roles whose actions the agent's prompt, its Tool Bridge and resolve must name alike
# (``<backend>__<action>`` on several backends), so they run on all of them.
_ACTING_ROLES = frozenset({"action_prompt", "resolve"})


def _acting_on_one(role: str, cls: type, backends: Any, member: Any, path: str) -> str:
    name = next(key for key, value in backends.backends.items() if value is member)
    return (
        f"{path}: {cls.__name__} only fits backend {name!r} of this game master's "
        f"backends {sorted(backends.backends)}, but a {role} component handles the "
        "actions of all of them (named <backend>__<action>); write it for the game "
        f"master's backends and reach that one as backend.backends[{name!r}]."
    )


def _build_parts(
    role: str, raw: Any, wiring: ComponentWiring, *, path: str
) -> list[tuple[str, Any]]:
    """A ``compose``'s parts: ``(named backend or "", component)``, each an ordinary slot.

    A part naming a ``backend`` is built on that one of the game master's several
    backends; any other is given the game master's backend, like any component.
    """
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence) or not raw:
        raise TypeError(f"{path}.params.parts must list the component slots it runs.")
    members = dict(getattr(wiring.backend, "backends", None) or {})
    parts: list[tuple[str, Any]] = []
    for index, raw_part in enumerate(raw):
        part_path = f"{path}.params.parts[{index}]"
        part_cfg = dict(raw_part or {})
        name = str(part_cfg.pop("backend", "") or "").strip()
        part_wiring = wiring
        if name:
            if name not in members or wiring.context is None:
                held = f"its backends are {sorted(members)}" if members else "it has one"
                raise ValueError(
                    f"{part_path}.backend: {name!r} is not one of this game master's "
                    f"backends ({held})."
                )
            part_wiring = dataclasses.replace(
                wiring, context=dataclasses.replace(wiring.context, backend=members[name])
            )
        parts.append((name, _build(role, part_cfg, part_wiring, config_path=part_path)))
    return parts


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


def resolve_component_class(slot_cfg: Mapping[str, Any] | None) -> type[ResolveComponent]:
    """Return the resolve class a slot selects, without building it.

    ``class_path`` wins over ``built_in``; a slot naming neither gets the role's
    default. Lets config validation ask the selected class for its declared
    capabilities (``consumes_tool_calls``) before any game master exists.
    """
    spec = ROLE_SPECS["resolve"]
    return cast(
        type[ResolveComponent],
        slot_class(
            slot_cfg or {},
            built_ins=spec.built_ins,
            base=spec.base,
            config_path="env.gm.components.resolve",
            default=spec.default,
        ),
    )


def generic_component_defaults(*, tool_calling_mode: str = "none") -> dict[str, str]:
    """The component built-in, per role, an empty slot gets (Studio's composer writes these).

    ``resolve`` is ``tool_calling`` when ``tool_calling_mode`` is ``single``/``multi``.
    """
    tool_calling = str(tool_calling_mode or "none").strip().lower() in {"single", "multi"}
    defaults = {role: spec.default for role, spec in ROLE_SPECS.items()}
    return {**defaults, "resolve": "tool_calling" if tool_calling else defaults["resolve"]}
