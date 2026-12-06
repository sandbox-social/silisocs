"""Component-based native game masters."""

from __future__ import annotations

import dataclasses
import functools
import logging
import threading
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar, cast

from silisocs.agents.harness.bridge import (
    EVENT_SIDE_TOOL_USED,
    EVENT_TURN_COMPLETED,
    ToolSurface,
)
from silisocs.environments.backends.event_log import EventRecorder, attached_recorder
from silisocs.environments.backends.factory import backend_config_type, build_game_master_backend
from silisocs.environments.gm.backend_set import BACKEND_SET_TYPE, BackendSet
from silisocs.environments.gm.base_game_master import BaseGameMaster
from silisocs.environments.gm.checkpoint import game_master_state, restore_game_master_state
from silisocs.environments.gm.components.backend_use import context_for
from silisocs.environments.gm.components.base import (
    HARNESS_TURNS_COUNTER,
    ActionPromptComponent,
    InitializeComponent,
    NextActingComponent,
    ObservationComponent,
    ResolveComponent,
    UpdateComponent,
    is_finish_token,
)
from silisocs.environments.gm.components.compose import leaf_components, on_backend
from silisocs.environments.gm.components.factory import (
    ComponentWiring,
    build_component,
    build_role_components,
)
from silisocs.environments.gm.components.observe import episode_observation
from silisocs.environments.gm.components.resolve import execute_tool_calls
from silisocs.environments.gm.components.roles import (
    COMPONENT_ROLES,
    HOT_SWAPPABLE_ROLES,
)
from silisocs.environments.gm.context import GameMasterContext
from silisocs.environments.gm.routing import build_flow_to_component_map, component_key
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

# The typed attribute each role's (default-flow) component is exposed on.
_SLOT_ATTRS = {
    "initialize": "initialize_component",
    "next_acting": "next_acting",
    "action_prompt": "action_prompt_component",
    "observe": "observe_component",
    "resolve": "resolve_component",
    "update": "update_component",
}


def _component_state(component: Any) -> Mapping[str, Any]:
    getter = getattr(component, "get_state", None)
    return getter() if callable(getter) else {}


def _record_harness_turn(
    recorder: EventRecorder, agent_name: str, payload: Mapping[str, Any]
) -> ResolveReport:
    """Record a completed harness turn (metric, side-tool uses, ``turn_completed``).

    The harness already executed its backend actions through the Tool Bridge inside
    one ``act()``, so there is nothing to resolve: report its committed (successful
    calls) and attempted counts — a FINISHED control call is the turn ending, not
    an action, so it counts as neither — and ``finished`` so a multi-action turn
    policy stops after one harness run. The tools the harness used that are not
    backend actions (its own shell, web or file tools, marked by the adapter in the
    transcript) are recorded as the agent's side actions, one ``side_tool_used`` row
    each, apart from the action log. The closing text line is for the agent.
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
    log = getattr(recorder.harness_logger, "log", None)
    if callable(log):
        for step in payload.get("transcript") or ():
            if isinstance(step, Mapping) and step.get("type") == "tool_use" and step.get("side"):
                log(
                    {
                        "kind": EVENT_SIDE_TOOL_USED,
                        "agent_name": agent_name,
                        "tool": step.get("name"),
                        "input": step.get("input"),
                    }
                )
        row = {
            "kind": EVENT_TURN_COMPLETED,
            "agent_name": agent_name,
            "tool_calls": tool_calls,
            "failures": failures,
            "usage": dict(payload.get("usage") or {}),
            "finished": bool(payload.get("finished", True)),
        }
        if payload.get("transcript"):
            row["transcript"] = list(payload["transcript"])
        log(row)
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


class ComponentGameMaster(BaseGameMaster):
    """Default native game master backed by slottable components.

    A game master is a backend, or several (``backends``), plus the components that
    make it playable, plus the record of what happens in it (its
    :class:`EventRecorder`, which every backend reports into). With several backends,
    its components act on a :class:`BackendSet` over them: one catalog with actions
    named ``<backend>__<action>``, executed on that backend. A ``compose`` component
    (``components.compose``) runs existing components on one backend each.

    Owns what every component shares, so concrete and custom components stay thin:
    the per-role build (``components/factory.py``), the resolve format stamp and a
    harness agent's Tool Bridge on every action spec, the harness-turn short-circuit
    before resolve, the per-flow action filter, hot-swap and runtime retuning.
    """

    # Whether components are routed per agent flow (``instances`` + ``flow_map``);
    # the plain GM builds one component per role and ignores both.
    routes_flows: ClassVar[bool] = False
    # The backend this GM's components act on: a BackendApp, or a BackendSet of several.
    backend: Any
    # The record of everything that happens here (logs, clock, committed events).
    recorder: EventRecorder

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
        backends: Mapping[str, Mapping[str, Any]] | None = None,
        output_dir: str = "",
        recorder: EventRecorder | None = None,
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
        if backends:
            if backend is not None or backend_config is not None:
                raise ValueError(
                    "ComponentGameMaster takes backend_config/backend or backends, not both."
                )
            self.backend_type = BACKEND_SET_TYPE
            self.recorder = recorder or EventRecorder.in_directory(
                output_dir, {"gm_name": self._name}
            )
            self.backend = self._build_backends(backends)
        else:
            if backend is None:
                if backend_config is None:
                    raise ValueError("ComponentGameMaster requires backend_config or backend.")
                self.backend_type = backend_config_type(backend_config)
                backend = build_game_master_backend(backend_config, gm_name=self._name)
                self.recorder = recorder or EventRecorder.in_directory(
                    str(backend_config.get("output_dir") or ""),
                    {"gm_name": self._name, "backend_type": self.backend_type},
                )
            else:
                self.backend_type = str(backend_type or getattr(backend, "backend_type", "") or "")
                if not self.backend_type:
                    raise ValueError(
                        "ComponentGameMaster requires backend_type when backend is provided."
                    )
                # A backend handed in keeps the recorder it already reports to.
                self.recorder = recorder or attached_recorder(backend) or EventRecorder()
            self.backend = self.recorder.attach(backend, backend_type=self.backend_type)
        self.action_prompt_template = _resolve_action_prompt_template(
            backend=self.backend,
            action_mode=action_mode,
            action_prompt_template=action_prompt_template,
            tool_calling_mode=tool_calling_mode,
            prompt_config=prompt_config,
        )
        self.action_mode = str(action_mode or "custom")
        self.tool_calling_mode = str(tool_calling_mode or "none").strip().lower()
        self._generic_prompt = self.action_mode.strip().lower() == "generic"
        self._count_guidance = bool((prompt_config or {}).get("add_action_count_guidance", True))
        self._output_style = str((prompt_config or {}).get("output_style") or "")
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
            recorder=self.recorder,
        )
        registry, flow_map = self._build_components(dict(components or {}))
        self._component_registry = registry
        self.flow_to_component_map = flow_map
        for role in COMPONENT_ROLES:
            setattr(
                self,
                _SLOT_ATTRS[role],
                registry[component_key(flow_map, flow="default", role=role)],
            )
        self._initialized = False
        # The step next_acting selects for; set by update(), which the engine runs
        # at every step boundary before any turn selection (None until then).
        self._step: int | None = None
        # Serializes everything that mutates this GM's backends: the engine holds it around
        # observe (unless read-only), resolve and update, and a harness agent's Tool
        # Bridge holds it around each tool call it executes mid-turn.
        self.turn_lock = threading.Lock()

    @property
    def name(self) -> str:
        return self._name

    @property
    def _backends_path(self) -> str:
        """Where this game master's ``backends`` sit in the run config (for errors)."""
        return f"{self.components_path.rsplit('.', 1)[0]}.backends"

    def _build_backends(self, backends: Mapping[str, Mapping[str, Any]]) -> BackendSet:
        """Build each named backend config, reporting to this game master's recorder."""
        built: dict[str, Any] = {}
        types: dict[str, str] = {}
        for raw_name, config in backends.items():
            name = str(raw_name)
            types[name] = backend_config_type(config)
            backend = build_game_master_backend(config, gm_name=f"{self._name}.{name}")
            built[name] = self.recorder.attach(backend, name, backend_type=types[name])
        return BackendSet(built, backend_types=types, path=self._backends_path)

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
            compile_prompt=None if self._generic_prompt else self._compile_prompt,
        )

    def _compile_prompt(self, text: str, output_style: str) -> str:
        return compile_action_prompt(
            base_prompt=text,
            # The output style describes the resolve grammar, which the slots share.
            output_style=output_style or self._output_style,
            tool_calling_mode=self.tool_calling_mode,
            additions=PromptAdditions(add_action_count_guidance=self._count_guidance),
        )

    def set_component_params(
        self,
        params: Mapping[str, Any],
        *,
        role: str | None = None,
        backend: str | None = None,
        dry_run: bool = False,
    ) -> set[str]:
        """Retune components mid-run; return the parameter names some component applied.

        Each routed component (of ``role`` only, when given) applies the names it
        declares in ``runtime_tunable`` (``BaseComponent.set_params``); undeclared
        names are left for the caller to report. With ``backend``, only the
        components running on that one of the game master's backends are retuned —
        a compose's parts naming it, or a component written for it alone. With
        ``dry_run``, nothing changes: each component only checks the values
        (``check_params``, raising on one it refuses), so a scheduled retune fails
        before the run's first step. A retune always checks first, so one a
        component refuses changes no component. The ``set_component_params``
        intervention goes through here.
        """
        if not dry_run:
            self.set_component_params(params, role=role, backend=backend, dry_run=True)
        member = self._backend_named(backend) if backend else None
        applied: set[str] = set()
        seen: set[int] = set()
        for key, component in self._component_registry.items():
            if role is not None and key.split("__", 1)[0] != role:
                continue
            targets = [component] if member is None else on_backend(component, self.backend, member)
            for target in targets:
                if id(target) in seen:
                    continue
                seen.add(id(target))
                set_params = getattr(target, "check_params" if dry_run else "set_params", None)
                if callable(set_params):
                    applied.update(set_params(dict(params)))
        return applied

    def _backend_named(self, name: str) -> Any:
        members = getattr(self.backend, "backends", None) or {}
        if name not in members:
            held = f"it has {sorted(members)}" if members else "it has one backend"
            raise ValueError(f"game master {self.name!r} has no backend {name!r} ({held}).")
        return members[name]

    def rebuild_component(
        self, role_key: str, slot_cfg: Mapping[str, Any], *, dry_run: bool = False
    ) -> Any:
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
        swappable in v1. ``dry_run`` builds and checks the replacement without
        installing it (the swap intervention's pre-run check).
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
        target_key = component_key(self.flow_to_component_map, flow="default", role=role)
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
        if dry_run:
            return replacement
        self._component_registry[target_key] = replacement
        setattr(self, _SLOT_ATTRS[role], replacement)
        return replacement

    def initialize(self, *, agents: Sequence[Any], context: Any) -> None:
        self._refresh_context(agents)
        for component in self._components_for_role(role="initialize"):
            component.initialize(
                agents=agents, gm_context=context_for(component, self.context), context=context
            )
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
        # A compose's parts run one by one, so each gets the roster it declares.
        for component in self._components_for_role(role="update"):
            for part in leaf_components(component):
                part_agents = (
                    self.agents if getattr(part, "requires_full_roster", False) else agents
                )
                part.update(step=step, agents=part_agents, context=context)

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
            key = component_key(self.flow_to_component_map, flow=flow, role="next_acting")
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
            harness_logger=self.recorder.harness_logger,
            action_allowed=resolve.action_allowed,
            dispatch=functools.partial(self.execute_tool_call, agent_name),
        )
        extra_args = {
            key: value
            for key, value in spec.extra_args.items()
            if key not in (TOOLS_KEY, TOOL_MODE_KEY, ACTION_FORMAT_KEY)
        }
        return dataclasses.replace(
            spec, output_type=OutputType.TEXT, extra_args={**extra_args, TOOL_SURFACE_KEY: surface}
        )

    def action_allowed(self, agent_name: str, action_name: str) -> bool:
        """Whether the resolve component serving ``agent_name``'s flow permits ``action_name``."""
        resolve = self._component_for_agent_role(agent_name=agent_name, role="resolve")
        return bool(resolve.action_allowed(agent_name, action_name))

    def execute_tool_call(
        self, agent_name: str, name: str, arguments: Mapping[str, Any]
    ) -> tuple[bool, str]:
        """Run one tool call a harness agent makes mid-turn; return ``(committed, result)``.

        The call is resolved exactly like a native agent's typed tool call — through
        the agent's resolve component, under the turn lock — so a resolver's rules bind
        every kind of agent. A resolver that reports no commit count (a plain-string
        custom resolve) is taken to have committed what it was asked to do.
        """
        action = ActionOutput.from_tool_calls([(name, dict(arguments))])
        with self.turn_lock:
            report = self.resolve_action(agent_name, action)
        committed = getattr(report, "committed", None)
        return (committed is None or committed > 0), str(report)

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
        if payload is not None and getattr(
            self._agents_by_name.get(agent_name), "wants_tool_surface", False
        ):
            return _record_harness_turn(self.recorder, agent_name, dict(payload))
        component = cast(
            ResolveComponent,
            self._component_for_agent_role(agent_name=agent_name, role="resolve"),
        )
        # A typed tool call (a seed post, an injected action) needs no text grammar:
        # when the agent's resolver reads text only, run it through the shared
        # tool-call path under that resolver's flow filter instead of dropping it.
        if (
            isinstance(action, ActionOutput)
            and action.output_type == OutputType.TOOL_CALLS
            and not component.consumes_tool_calls
        ):
            return execute_tool_calls(component, self.backend, agent_name, action)
        result = component.resolve_action(agent_name, action)
        # Preserve a ResolveReport (a str subclass carrying commit counts) so a
        # committed-counting turn policy can read them; str()-wrap anything else.
        return result if isinstance(result, str) else str(result)

    def get_state(self) -> dict[str, Any]:
        return game_master_state(self)

    def set_state(self, state: Mapping[str, Any]) -> None:
        restore_game_master_state(self, state)

    def _build_components(
        self, components: Mapping[str, Any]
    ) -> tuple[dict[str, Any], dict[str, dict[str, str]]]:
        """Build every role's components; return ``(registry, flow_to_component_map)``.

        The plain GM builds one component per role (keyed by the role) and an empty
        flow map; a flow-routing GM also builds each role's named instances and keeps
        only the components some flow routes to (an unrouted instance would otherwise
        be checkpointed and could absorb set_component_params).
        """
        wiring = self._wiring()
        built = {
            role: build_role_components(
                role,
                components.get(role),
                wiring,
                instances=self.routes_flows,
                config_path=f"{self.components_path}.{role}",
            )
            for role in COMPONENT_ROLES
        }
        if self.routes_flows:
            flow_map = build_flow_to_component_map(self.agent_flow_tags, built, components)
            routed = {key for role_map in flow_map.values() for key in role_map.values()}
        else:
            flow_map, routed = {}, set(COMPONENT_ROLES)
        registry = {
            key: component
            for role_components in built.values()
            for key, component in role_components.items()
            if key in routed
        }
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
            recorder=self.recorder,
        )

    def _flow_for_agent(self, agent_name: str) -> str:
        return flow_of(self.agent_flow_tags, agent_name)

    def _component_for_agent_role(self, *, agent_name: str, role: str) -> Any:
        flow = self._flow_for_agent(agent_name)
        key = component_key(self.flow_to_component_map, flow=flow, role=role)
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
