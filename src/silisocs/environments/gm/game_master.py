"""Component-based native game masters."""

from __future__ import annotations

import dataclasses
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, cast

from silisocs.agents.harness.bridge import EVENT_TURN_COMPLETED, ToolSurface
from silisocs.environments.backends.factory import (
    backend_config_type,
    build_game_master_backend,
)
from silisocs.environments.backends.social.app import SocialBackendApp
from silisocs.environments.gm.base_game_master import BaseGameMaster
from silisocs.environments.gm.components.base import (
    HARNESS_TURNS_COUNTER,
    ActionPromptComponent,
    BaseComponent,
    InitializeComponent,
    NextActingComponent,
    ObservationComponent,
    ResolveComponent,
    UpdateComponent,
    is_finish_token,
)
from silisocs.environments.gm.components.factory import (
    ComponentWiring,
    build_component,
    build_role_components,
)
from silisocs.environments.gm.components.observe import episode_observation
from silisocs.environments.gm.components.roles import COMPONENT_ROLES, HOT_SWAPPABLE_ROLES
from silisocs.environments.gm.context import GameMasterContext
from silisocs.runtime.prompts.action_prompts import PromptAdditions, compile_action_prompt
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from silisocs.runtime.types import (
    ACTION_FORMAT_KEY,
    HARNESS_TURN_KEY,
    TOOL_MODE_KEY,
    TOOL_SURFACE_KEY,
    TOOLS_KEY,
    ActionOutput,
    ActionSpec,
    OutputType,
    ResolveReport,
    flow_of,
)

_LOGGER = logging.getLogger(__name__)

_SLOTS = COMPONENT_ROLES

# The typed attribute each role's (default-flow) component is exposed on.
_SLOT_ATTRS = {
    "initialize": "initialize_component",
    "next_acting": "next_acting",
    "action_prompt": "action_prompt_component",
    "observe": "observe_component",
    "resolve": "resolve_component",
    "update": "update_component",
}


def _class_id(obj: Any) -> str:
    """Fully-qualified class name, used to detect a mid-run component swap on resume."""
    cls = type(obj)
    return f"{cls.__module__}.{cls.__qualname__}"


def _component_state(component: Any) -> Mapping[str, Any]:
    getter = getattr(component, "get_state", None)
    return getter() if callable(getter) else {}


def _record_harness_turn(
    backend: Any, agent_name: str, payload: Mapping[str, Any]
) -> ResolveReport:
    """Record a completed harness turn (metric + ``turn_completed`` event).

    The harness already executed its tool calls through the Tool Bridge inside one
    ``act()``, so there is nothing to resolve: report its committed (successful
    calls) and attempted counts — a FINISHED control call is the turn ending, not
    an action, so it counts as neither — and ``finished`` so a multi-action turn
    policy stops after one harness run. The closing text line is for the agent only.
    """
    SimMetricsCollector.get().increment_counter(HARNESS_TURNS_COUNTER)
    executed = [call for call in payload.get("executed") or [] if isinstance(call, Mapping)]
    tool_calls = int(payload.get("tool_calls") or len(executed))
    failures = int(payload.get("failures") or 0)
    if executed:
        actions = [call for call in executed if not is_finish_token(call.get("name"))]
        attempted = len(actions)
        committed = sum(1 for call in actions if call.get("ok"))
    else:
        attempted = tool_calls
        committed = max(0, tool_calls - failures)
    log = getattr(getattr(backend, "harness_logger", None), "log", None)
    if callable(log):
        log(
            {
                "kind": EVENT_TURN_COMPLETED,
                "agent_name": agent_name,
                "tool_calls": tool_calls,
                "failures": failures,
                "usage": dict(payload.get("usage") or {}),
                "finished": bool(payload.get("finished", True)),
            }
        )
    final_text = str(payload.get("final_text") or "").strip()
    summary = final_text or f"Completed a harness turn with {tool_calls} action(s)."
    return ResolveReport(
        f"{summary}\nFINISHED: harness turn complete.",
        committed=committed,
        attempted=attempted,
        finished=True,
    )


def build_generic_action_prompt(
    *,
    backend: Any,
    tool_calling_mode: str,
    prompt_config: Mapping[str, Any] | None = None,
    output_style: str = "",
    add_action_count_guidance: bool = True,
) -> str:
    """Build a generic action prompt from a backend action catalog."""
    prompt_cfg = dict(prompt_config or {})
    resolved_output_style = str(prompt_cfg.get("output_style", "") or "").strip()
    if not resolved_output_style:
        resolved_output_style = str(output_style or "")
    return compile_action_prompt(
        base_prompt=str(backend.generate_generic_action_prompt() or "").strip(),
        output_style=resolved_output_style,
        tool_calling_mode=tool_calling_mode,
        additions=PromptAdditions(add_action_count_guidance=add_action_count_guidance),
    )


@dataclass(frozen=True)
class GameMasterComponentSlots:
    """Typed component slots owned by one game master."""

    initialize: InitializeComponent
    next_acting: NextActingComponent
    action_prompt: ActionPromptComponent
    observe: ObservationComponent
    resolve: ResolveComponent
    update: UpdateComponent


class ComponentGameMaster(BaseGameMaster):
    """Default native game master backed by slottable components.

    Owns what every component shares, so concrete and custom components stay thin:
    the per-role build (``components/factory.py``), the resolve format stamp and a
    harness agent's Tool Bridge on every action spec, the harness-turn short-circuit
    before resolve, the per-flow action filter, hot-swap and runtime retuning.
    """

    # Whether components are routed per agent flow (``instances`` + ``flow_map``);
    # the plain GM builds one component per role and ignores both.
    routes_flows: ClassVar[bool] = False

    # Each role's default-flow component (set from the registry via _SLOT_ATTRS).
    initialize_component: InitializeComponent
    next_acting: NextActingComponent
    action_prompt_component: ActionPromptComponent
    observe_component: ObservationComponent
    resolve_component: ResolveComponent
    update_component: UpdateComponent

    def __init__(
        self,
        *,
        name: str,
        backend_config: Mapping[str, Any] | None = None,
        components: Mapping[str, Any] | None = None,
        backend: Any | None = None,
        backend_type: str | None = None,
        component_slots: GameMasterComponentSlots | None = None,
        model: Any | None = None,
        agents: Sequence[Any] = (),
        action_prompt_template: str = "",
        action_mode: str = "custom",
        tool_calling_mode: str = "none",
        sim_roles: Mapping[str, str] | None = None,
        agent_flow_tags: Mapping[str, str] | None = None,
        owned_flows: Sequence[str] = (),
        prompt_config: Mapping[str, Any] | None = None,
        sequence: int = 0,
        mode: str = "shared",
        components_path: str = "env.gm.components",
    ) -> None:
        self._name = str(name)
        # Where ``components`` sit in the run config, so build errors name the slot.
        self.components_path = str(components_path)
        self.model = model
        self.agents = tuple(agents)
        self.sim_roles = dict(sim_roles or {})
        self.agent_flow_tags = dict(agent_flow_tags or {})
        self.owned_flows = tuple(str(flow) for flow in owned_flows)
        self.sequence = int(sequence)
        self.mode = str(mode)
        if backend is None:
            if backend_config is None:
                raise ValueError("ComponentGameMaster requires backend_config or backend.")
            self.backend_type = backend_config_type(backend_config)
            self.backend = build_game_master_backend(backend_config, gm_name=self._name)
        else:
            self.backend = backend
            self.backend_type = str(backend_type or getattr(backend, "backend_type", "") or "")
            if not self.backend_type:
                raise ValueError(
                    "ComponentGameMaster requires backend_type when backend is provided."
                )
        self.action_prompt_template = _resolve_action_prompt_template(
            backend=self.backend,
            action_mode=action_mode,
            action_prompt_template=action_prompt_template,
            tool_calling_mode=tool_calling_mode,
            prompt_config=prompt_config,
        )
        self.action_mode = str(action_mode or "custom")
        self.tool_calling_mode = str(tool_calling_mode or "none").strip().lower()
        self.enable_tool_calling = self.tool_calling_mode in {"single", "multi"}
        self._context_agent_names = tuple(agent.name for agent in self.agents)
        self._agents_by_name = {agent.name: agent for agent in self.agents}
        self.context = GameMasterContext(
            gm_name=self.name,
            backend=self.backend,
            agents=self.agents,
            agent_names=tuple(agent.name for agent in self.agents),
            agent_flow_tags=self.agent_flow_tags,
            model=self.model,
            event_logger=getattr(self.backend, "action_logger", None),
        )
        if component_slots is None:
            registry, flow_map = self._build_components(dict(components or {}))
        else:
            registry = {role: getattr(component_slots, role) for role in _SLOTS}
            flow_map = {}
        self._component_registry = registry
        self.flow_to_component_map = flow_map
        for role in _SLOTS:
            setattr(
                self,
                _SLOT_ATTRS[role],
                registry[_component_key(flow_map, flow="default", role=role)],
            )
        self._initialized = False
        # The step next_acting selects for; set by update(), which the engine runs
        # at every step boundary before any turn selection (None until then).
        self._step: int | None = None

    @property
    def name(self) -> str:
        return self._name

    @property
    def components(self) -> Mapping[str, Any]:
        return dict(self._component_registry)

    def get_component(self, key: str, type_: Any | None = None) -> Any:
        component = self._component_registry[key]
        if type_ is not None and not isinstance(component, type_):
            raise TypeError(f"Component {key!r} is not {type_!r}.")
        return component

    def _wiring(self) -> ComponentWiring:
        """The live wiring components are built (and hot-swapped) with."""
        return ComponentWiring(
            self.context,
            action_prompt_template=self.action_prompt_template,
            enable_tool_calling=self.enable_tool_calling,
            tool_calling_mode=self.tool_calling_mode,
            sim_roles=self.sim_roles,
            action_mode=self.action_mode,
        )

    def set_component_params(
        self, params: Mapping[str, Any], *, role: str | None = None
    ) -> set[str]:
        """Retune components mid-run; return the parameter names some component applied.

        Each routed component (of ``role`` only, when given) applies the names it
        declares in ``runtime_tunable`` (``BaseComponent.set_params``); undeclared names
        are left for the caller to report. The ``set_component_params`` intervention
        and Studio controls go through here.
        """
        applied: set[str] = set()
        seen: set[int] = set()
        for key, component in self._component_registry.items():
            if role is not None and key.split("__", 1)[0] != role:
                continue
            if id(component) in seen:
                continue
            seen.add(id(component))
            set_params = getattr(component, "set_params", None)
            if callable(set_params):
                applied.update(set_params(dict(params)))
        return applied

    def rebuild_component(self, role_key: str, slot_cfg: Mapping[str, Any]) -> Any:
        """Hot-swap one STATELESS component (``observe`` | ``next_acting`` | ``update``).

        Rebuilds the component from ``slot_cfg`` with the same per-role factory and
        live GM wiring the original construction used, then re-points BOTH the typed
        slot attribute and the registry entry (the runtime, the intervention layer,
        and checkpointing all read the registry). Refuses the swap when either the
        outgoing or the freshly built incoming component carries non-empty
        ``get_state()``: a checkpoint round-trip would silently drop that state, so a
        stateful component is retuned via ``set_component_params`` instead of
        replaced. On a MultiFlowGameMaster this targets the role's primary
        (default-flow) component; flow-specialized instances are not individually
        swappable in v1.
        """
        role = str(role_key).strip()
        if role not in HOT_SWAPPABLE_ROLES:
            raise ValueError(
                f"rebuild_component supports {list(HOT_SWAPPABLE_ROLES)}; got {role!r}."
            )
        # The registry key the DEFAULT flow actually routes this role through: the
        # bare role on a plain GM, or the default-flow-mapped key on a
        # MultiFlowGameMaster — so the swap reaches the agents the typed slot serves.
        # Flow-specialized instances of OTHER flows stay put (documented v1 limit).
        target_key = _component_key(self.flow_to_component_map, flow="default", role=role)
        outgoing = self._component_registry.get(target_key)
        if outgoing is not None and dict(_component_state(outgoing)):
            raise ValueError(
                f"Cannot hot-swap stateful '{role}' component {type(outgoing).__name__} "
                "(its get_state() is non-empty); retune it with a set_component_params "
                "intervention instead of replacing it."
            )
        replacement = build_component(
            role,
            dict(slot_cfg or {}),
            self._wiring(),
            config_path="interventions.swap_component.slot",
        )
        if dict(_component_state(replacement)):
            raise ValueError(
                f"Refusing to hot-swap in a stateful '{role}' component "
                f"{type(replacement).__name__} (non-empty get_state() at construction)."
            )
        # The backend-compatibility guard runs only in _build_components; re-run it
        # here so a mid-run swap of a component whose required_backend this backend
        # is not fails at swap time with the actionable TypeError,
        # not with a deep AttributeError on the next scheduled turn/update.
        _validate_backend_compatibility(
            {target_key: replacement}, backend=self.backend, backend_type=self.backend_type
        )
        self._component_registry[target_key] = replacement
        setattr(self, _SLOT_ATTRS[role], replacement)
        return replacement

    def initialize(self, *, agents: Sequence[Any], context: Any) -> None:
        self._refresh_context(agents)
        for component in self._components_for_role(role="initialize"):
            component.initialize(agents=agents, gm_context=self.context, context=context)
        self._initialized = True

    def update(self, *, step: int, agents: Sequence[Any], context: Any | None = None) -> None:
        """Run one pre-turn update with the step's ACTIVE roster.

        The engine applies the sim-level participation filter before GM updates,
        so ``agents`` is who acts this step — per-step update work (e.g. recsys
        refresh) stays O(active). The GM's own roster/context remain bound to the
        full roster from ``initialize()``; an update component that genuinely
        needs the population declares ``requires_full_roster = True`` and receives
        ``self.agents`` instead.
        """
        self._step = int(step)
        for component in self._components_for_role(role="update"):
            component_agents = (
                self.agents if getattr(component, "requires_full_roster", False) else agents
            )
            component.update(step=step, agents=component_agents, context=context)

    def acting_agents(self, candidate_agents: Sequence[Any]) -> list[str]:
        """Names among ``candidate_agents`` that act this step, in selection order.

        Candidates are grouped by the next_acting component their flow routes to
        (a single group on a plain GM), so a batch mixing flows still honors each
        flow's component. Before any ``update(step=...)`` there is no step to pass,
        so components are asked through the step-free ``acting_agent_names()``.
        """
        groups: dict[str, list[str]] = {}
        for agent in candidate_agents:
            flow = self._flow_for_agent(agent.name)
            key = _component_key(self.flow_to_component_map, flow=flow, role="next_acting")
            groups.setdefault(key, []).append(agent.name)
        names: list[str] = []
        for key, candidates in groups.items():
            component = cast(NextActingComponent, self._component_registry[key])
            allowed = set(candidates)
            selected = (
                component.acting_agent_names()
                if self._step is None
                else component.select_acting(candidates, step=self._step)
            )
            for raw_name in selected:
                name = str(raw_name).strip()
                if name in allowed:
                    names.append(name)
                elif name and name not in self.agent_flow_tags:
                    # A known agent outside this batch was excluded by scheduling
                    # (participation or flow subsetting) — expected. A name the GM
                    # has never heard of is a config error worth flagging.
                    _LOGGER.warning(
                        "Ignoring unknown acting agent '%s' from game master '%s'.",
                        name,
                        self.name,
                    )
        return names

    def action_prompt(self, agent_name: str) -> ActionSpec:
        component = cast(
            ActionPromptComponent,
            self._component_for_agent_role(agent_name=agent_name, role="action_prompt"),
        )
        spec = component.action_prompt(agent_name)
        resolve = cast(
            ResolveComponent, self._component_for_agent_role(agent_name=agent_name, role="resolve")
        )
        agent = self._agents_by_name.get(agent_name)
        if getattr(agent, "wants_tool_surface", False):
            return self._harness_spec(spec, agent_name, resolve)
        # Stamp the grammar this agent's resolve component reads, so a non-LLM agent
        # writes that shape without reading the prompt. Every action-prompt component
        # (custom ones too) gets it for free; one that stamped a format keeps it.
        action_format = getattr(resolve, "action_format", None)
        if action_format is None or ACTION_FORMAT_KEY in spec.extra_args:
            return spec
        return dataclasses.replace(
            spec, extra_args={**spec.extra_args, ACTION_FORMAT_KEY: action_format}
        )

    def _harness_spec(
        self, spec: ActionSpec, agent_name: str, resolve: ResolveComponent
    ) -> ActionSpec:
        """Bind this turn's Tool Bridge onto ``spec`` for a harness agent.

        The harness runs its own tool loop over the surface (the backend catalog, with
        the resolve component's per-flow filter applied), so the spec is a plain TEXT
        prompt: tool schemas offered to a native tool-calling agent are dropped.
        """
        surface = ToolSurface(
            backend=self.backend,
            agent_name=agent_name,
            harness_logger=getattr(self.backend, "harness_logger", None),
            action_allowed=resolve.action_allowed,
        )
        extra_args = {
            key: value
            for key, value in spec.extra_args.items()
            if key not in (TOOLS_KEY, TOOL_MODE_KEY, ACTION_FORMAT_KEY)
        }
        return dataclasses.replace(
            spec, output_type=OutputType.TEXT, extra_args={**extra_args, TOOL_SURFACE_KEY: surface}
        )

    def _wants_episode_observation(self, agent_name: str) -> bool:
        agent = self._agents_by_name.get(agent_name)
        return bool(getattr(agent, "wants_episode_observation", False))

    def make_observation(self, agent_name: str) -> str:
        # An agent declaring ``wants_episode_observation`` (a pre-scripted plan keyed
        # by episode, e.g. FixedAgent) observes the bare ``EPISODE: <n>`` line whatever
        # observe component (built-in or custom) serves its flow.
        if self._wants_episode_observation(agent_name):
            return episode_observation(self.backend)
        component = cast(
            ObservationComponent,
            self._component_for_agent_role(agent_name=agent_name, role="observe"),
        )
        return str(component.make_observation(agent_name))

    def observation_is_lock_free(self, agent_name: str) -> bool:
        """Return whether this agent's observe component may run without the GM lock.

        True only when the routed component declares ``read_only = True`` (it
        neither mutates GM/component state nor performs backend writes), letting
        the engine run the step's observation reads concurrently. Components
        default to False, so custom observe components keep the lock unless they
        opt in.
        """
        if self._wants_episode_observation(agent_name):
            return True
        component = self._component_for_agent_role(agent_name=agent_name, role="observe")
        return bool(getattr(component, "read_only", False))

    def resolve_action(self, agent_name: str, action: ActionOutput) -> str:
        # A harness agent's output is self-describing: its ``harness_turn`` payload is a
        # turn already executed through the Tool Bridge, recorded here whatever resolve
        # component (built-in or custom) serves the agent.
        structured = action.structured if isinstance(action, ActionOutput) else None
        payload = (structured or {}).get(HARNESS_TURN_KEY)
        if payload is not None:
            return _record_harness_turn(self.backend, agent_name, dict(payload))
        component = cast(
            ResolveComponent,
            self._component_for_agent_role(agent_name=agent_name, role="resolve"),
        )
        result = component.resolve_action(agent_name, action)
        # Preserve a ResolveReport (a str subclass carrying commit counts) so a
        # committed-counting turn policy can read them; str()-wrap anything else.
        return result if isinstance(result, str) else str(result)

    def get_state(self) -> dict[str, Any]:
        component_states = {
            key: component.get_state()
            for key, component in self._component_registry.items()
            if callable(getattr(component, "get_state", None))
        }
        state: dict[str, Any] = {
            "initialized": self._initialized,
            "components": component_states,
            # All component identities are branch-compatibility metadata. The
            # restore path still uses component_classes below only for stateful
            # swap handling; a branch planner needs to detect stateless swaps too.
            "component_types": {
                key: _class_id(component) for key, component in self._component_registry.items()
            },
            # agent->flow tags are re-materialized from config on resume, not from
            # the checkpoint. Record a fingerprint so a config change that would
            # silently mis-route checkpoint replay (or diverge the second half of a
            # run) is detected on restore. See set_state's validation below. The
            # flow->GM routing topology (flow_chains) is engine config, not GM state.
            "scheduling": {
                "agent_flow_tags": dict(self.agent_flow_tags),
                "owned_flows": list(self.owned_flows),
            },
        }
        # Record the class of each STATEFUL component so set_state can detect a
        # mid-run swap_component that replaced it and skip (not blind-apply) foreign
        # state onto the wrong class. Only stateful entries need it.
        stateful_classes = {
            key: _class_id(self._component_registry[key])
            for key, value in component_states.items()
            if value
        }
        if stateful_classes:
            state["component_classes"] = stateful_classes
        # Use the explicit capability signal, not dict-truthiness: a backend that
        # legitimately has empty state this step must still be marked authoritative,
        # while a non-snapshotable backend (e.g. a live external server) must be
        # left out so the restore path falls through to the configured restore
        # strategy.
        if getattr(self.backend, "provides_checkpoint_state", False):
            state["backend"] = {
                "backend_type": self.backend_type,
                "backend_class": _class_id(self.backend),
                "state": self.backend.checkpoint_state(),
            }
        return state

    def set_state(self, state: Mapping[str, Any]) -> None:
        data = dict(state or {})
        self._initialized = bool(data.get("initialized", self._initialized))
        backend_payload = data.get("backend")
        if backend_payload is not None:
            self._restore_backend_state(backend_payload)
        scheduling = data.get("scheduling")
        if isinstance(scheduling, Mapping):
            self._warn_on_scheduling_drift(scheduling)
        component_states = data.get("components", {})
        if not isinstance(component_states, Mapping):
            return
        saved_classes = data.get("component_classes")
        saved_classes = saved_classes if isinstance(saved_classes, Mapping) else {}
        for key, value in component_states.items():
            component = self._component_registry.get(str(key))
            if component is not None:
                self._restore_component_state(key, component, value, saved_classes.get(str(key)))

    def _restore_backend_state(self, backend_payload: Any) -> None:
        """Apply a checkpoint's authoritative backend snapshot after checking it fits."""
        if not isinstance(backend_payload, Mapping):
            raise TypeError("Game master checkpoint backend state must be a mapping.")
        backend_type = str(backend_payload.get("backend_type") or "")
        if backend_type and backend_type != self.backend_type:
            raise ValueError(
                f"Checkpoint backend type {backend_type!r} does not match "
                f"game master backend type {self.backend_type!r}."
            )
        # Compared only when present, like backend_type: checkpoints written
        # before the class was recorded must still resume.
        backend_class = str(backend_payload.get("backend_class") or "")
        if backend_class and backend_class != _class_id(self.backend):
            raise ValueError(
                f"Checkpoint backend class {backend_class!r} does not match "
                f"game master backend class {_class_id(self.backend)!r}."
            )
        backend_state = backend_payload.get("state")
        if not isinstance(backend_state, Mapping):
            raise TypeError("Game master checkpoint backend.state must be a mapping.")
        self.backend.restore_checkpoint_state(backend_state)

    def _restore_component_state(self, key: Any, component: Any, value: Any, expected: Any) -> None:
        """Restore one component's checkpoint state (``expected``: its saved class id)."""
        if expected and _class_id(component) != str(expected):
            _LOGGER.warning(
                "Skipping checkpoint state for component %r on game master %r: the "
                "checkpoint saved %s but the live component is %s (a mid-run "
                "swap_component changed it). The live component keeps its fresh state.",
                key,
                self.name,
                expected,
                _class_id(component),
            )
            return
        if value and getattr(type(component), "set_state", None) is BaseComponent.set_state:
            raise ValueError(
                f"Component {key!r} on game master {self.name!r} saved non-empty state, "
                f"but {type(component).__name__} only inherits the no-op set_state(); "
                "implement set_state() so a resume restores it."
            )
        component.set_state(value)

    def _warn_on_scheduling_drift(self, checkpointed: Mapping[str, Any]) -> None:
        """Warn loudly if resume-time agent->flow tags diverge from the checkpoint.

        The agent->flow mapping (this GM's component-routing surface) is rebuilt
        from the live config, not restored from the checkpoint. If a tag changed,
        checkpoint replay routes historical events by the *new* tag, which can
        mis-route or raise. We warn rather than hard-fail because some changes
        (e.g. adding agents) are legitimate, but the divergence must be visible.
        We compare only agents present in BOTH maps, so a legitimate roster change
        (an agent added or removed) does not warn — only a changed existing tag.
        (The flow->GM routing topology is engine config, owned by the step strategy
        and the restore router; it is not checkpointed here.)
        """
        saved_tags = dict(checkpointed.get("agent_flow_tags") or {})
        live_tags = {str(k): str(v) for k, v in self.agent_flow_tags.items()}
        changed_tags = {
            agent: (saved_tags.get(agent), live_tags.get(agent))
            for agent in set(saved_tags) & set(live_tags)
            if str(saved_tags.get(agent)) != str(live_tags.get(agent))
        }
        if changed_tags:
            _LOGGER.warning(
                "Game master %r resumed with agent->flow tags that differ from the "
                "checkpoint (changed: %s). Checkpoint replay routes historical events "
                "by the current config, so this can mis-route actions. Resume with the "
                "original flow configuration unless the change is intentional.",
                self.name,
                changed_tags,
            )

    def _build_components(
        self, components: Mapping[str, Any]
    ) -> tuple[dict[str, Any], dict[str, dict[str, str]]]:
        """Build every role's components; return ``(registry, flow_to_component_map)``.

        The plain GM builds one component per role (keyed by the role) and an empty
        flow map; a flow-routing GM also builds each role's named instances and keeps
        only the components some flow routes to (an unrouted instance would otherwise
        be checkpointed and could absorb set_component_params).
        """
        _require_component_slot(components, "initialize")
        wiring = self._wiring()
        built = {
            role: build_role_components(
                role,
                components.get(role),
                wiring,
                instances=self.routes_flows,
                config_path=f"{self.components_path}.{role}",
            )
            for role in _SLOTS
        }
        if self.routes_flows:
            flow_map = _build_flow_to_component_map(self.agent_flow_tags, built, components)
            routed = {key for role_map in flow_map.values() for key in role_map.values()}
        else:
            flow_map, routed = {}, set(_SLOTS)
        registry = {
            key: component
            for role_components in built.values()
            for key, component in role_components.items()
            if key in routed
        }
        _validate_backend_compatibility(
            registry, backend=self.backend, backend_type=self.backend_type
        )
        return registry, flow_map

    def _refresh_context(self, agents: Sequence[Any]) -> None:
        """Rebind the GM roster/context, rebuilding only when the roster changed.

        Rebuilding N-sized tuples every call is O(population) work; comparing the
        name tuple first makes the steady-state (unchanged roster) a cheap no-op.
        Agent names are unique per run, so an identical name tuple means an
        identical roster.
        """
        incoming = tuple(agents)
        names = tuple(agent.name for agent in incoming)
        if names == self._context_agent_names:
            return
        self.agents = incoming
        self._context_agent_names = names
        self._agents_by_name = {agent.name: agent for agent in incoming}
        self.context = GameMasterContext(
            gm_name=self.name,
            backend=self.backend,
            agents=self.agents,
            agent_names=names,
            agent_flow_tags=self.agent_flow_tags,
            model=self.model,
            event_logger=getattr(self.backend, "action_logger", None),
        )

    def _flow_for_agent(self, agent_name: str) -> str:
        return flow_of(self.agent_flow_tags, agent_name)

    def _component_for_agent_role(self, *, agent_name: str, role: str) -> Any:
        flow = self._flow_for_agent(agent_name)
        key = _component_key(self.flow_to_component_map, flow=flow, role=role)
        return self._component_registry[key]

    def _components_for_role(self, *, role: str) -> list[Any]:
        if not self.flow_to_component_map:
            return [self._component_registry[role]]
        keys = [
            role_map[role] for role_map in self.flow_to_component_map.values() if role in role_map
        ]
        if not keys:
            keys = [role]
        seen: set[str] = set()
        result: list[Any] = []
        for key in keys:
            if key in seen:
                continue
            if key not in self._component_registry:
                raise KeyError(f"Unknown {role} component key {key!r}.")
            seen.add(key)
            result.append(self._component_registry[key])
        return result


class MultiFlowGameMaster(ComponentGameMaster):
    """Native game master that routes component slots by agent flow."""

    routes_flows = True


def _resolve_action_prompt_template(
    *,
    backend: Any,
    action_mode: str,
    action_prompt_template: str,
    tool_calling_mode: str,
    prompt_config: Mapping[str, Any] | None,
) -> str:
    if str(action_mode or "custom").strip().lower() != "generic":
        return str(action_prompt_template or "")
    prompt_cfg = dict(prompt_config or {})
    return build_generic_action_prompt(
        backend=backend,
        tool_calling_mode=tool_calling_mode,
        prompt_config=prompt_cfg,
        add_action_count_guidance=bool(prompt_cfg.get("add_action_count_guidance", True)),
    )


def _require_component_slot(components: Mapping[str, Any], slot: str) -> None:
    if not dict(components or {}).get(slot):
        raise ValueError(f"Native game masters require env.gm.components.{slot}.")


# Backend-agnostic built-ins for each slot, named in the error below so a run whose
# backend lacks a component's required interface is told what to pick instead.
_GENERIC_SLOT_ALTERNATIVES = {
    "initialize": "app_initialize",
    "observe": "app_observation",
    "resolve": "generic_action or tool_calling",
    "update": "app_update (or none)",
}


def _required_backend(component: Any) -> type | None:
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


def _validate_backend_compatibility(
    registry: Mapping[str, Any],
    *,
    backend: Any,
    backend_type: str,
) -> None:
    """Refuse a component whose declared ``required_backend`` this backend is not.

    Without this check such a component fails on a method its backend lacks at run
    time (an AttributeError deep in a step, or worse, at the first scheduled update),
    long after the config that caused it. Custom components opt in by declaring the
    same class attribute.
    """
    for key, component in registry.items():
        required = _required_backend(component)
        if required is None or isinstance(backend, required):
            continue
        role = key.split("__", 1)[0]
        alternative = _GENERIC_SLOT_ALTERNATIVES.get(role)
        hint = f" Use a generic built-in for this slot ({alternative})." if alternative else ""
        raise TypeError(
            f"Component {key!r} ({type(component).__name__}) requires a "
            f"{required.__name__} backend, but backend {backend_type!r} is "
            f"{type(backend).__name__}.{hint}"
        )


def _component_key(
    flow_map: Mapping[str, Mapping[str, str]],
    *,
    flow: str,
    role: str,
) -> str:
    if not flow_map:
        return role
    role_map = flow_map.get(flow) or flow_map.get("default", {})
    return str(role_map.get(role, role) or role)


def _build_flow_to_component_map(
    agent_flow_tags: Mapping[str, str],
    components_by_role: Mapping[str, Mapping[str, Any]],
    slot_cfg_by_role: Mapping[str, Any],
) -> dict[str, dict[str, str]]:
    flow_maps = {
        role: _normalize_flow_map(dict(slot_cfg_by_role.get(role) or {}).get("flow_map"))
        for role in _SLOTS
    }
    flows = {str(flow or "default") for flow in agent_flow_tags.values()}
    for flow_map in flow_maps.values():
        flows.update(flow_map)
    flows.add("default")

    # Sorted, not set order: _components_for_role runs initialize/update components
    # in this mapping's order, which must not depend on PYTHONHASHSEED.
    mapping: dict[str, dict[str, str]] = {}
    for flow in sorted(flows):
        mapping[flow] = {}
        for role in _SLOTS:
            available = set(components_by_role[role])
            default_key = role if role in available else min(available)
            requested = flow_maps[role].get(flow) or flow_maps[role].get("default") or default_key
            mapping[flow][role] = _resolve_component_key(
                role=role,
                requested_key=requested,
                available_keys=available,
                flow=flow,
            )
    return mapping


def _normalize_flow_map(raw_flow_map: Any) -> dict[str, str]:
    if not isinstance(raw_flow_map, Mapping):
        return {}
    return {
        str(flow).strip(): str(component_key).strip()
        for flow, component_key in raw_flow_map.items()
        if str(flow).strip() and str(component_key).strip()
    }


def _resolve_component_key(
    *,
    role: str,
    requested_key: str,
    available_keys: set[str],
    flow: str,
) -> str:
    candidate = str(requested_key).strip()
    candidates = [candidate]
    prefix = f"{role}__"
    if not candidate.startswith(prefix):
        candidates.append(f"{prefix}{candidate}")
        candidates.append(f"{prefix}{re.sub(r'(?<!^)(?=[A-Z])', '_', candidate).lower()}")
    for item in candidates:
        if item in available_keys:
            return item
    raise ValueError(
        f"Invalid {role} flow_map for flow '{flow}': requested '{candidate}', "
        f"available keys are {sorted(available_keys)}."
    )
