# Simulation Extensibility API Reference

This page is a developer-facing API reference for extending simulation
structure in code. It is separate from workflow guides such as
[Environment Layer](environment_layer.md) and [Building Agents](building_agents.md).

Use this reference when adding new agent runtimes, backend apps, game masters,
GM components, engines, engine policies, or probe/evaluator code.

## Reference Map

| Layer | Primary modules |
|---|---|
| Agents | `src/silisocs/agents/base_agent.py`, `agents/native.py`, `agents/fixed.py` |
| Agent builders | `src/silisocs/runtime/construction/agent_builders/` |
| Environment apps | `src/silisocs/environments/backends/base.py`, `environments/backends/factory.py` |
| GMs | `src/silisocs/environments/gm/base_game_master.py`, `gm/game_master.py` |
| GM components | `src/silisocs/environments/gm/components/` |
| Engines | `src/silisocs/simulation_engines/base_engines.py`, `simulation_engines/runtime_base.py` |
| Engine policies | `src/silisocs/simulation_engines/policies/loops.py`, `steps.py`, `turns.py`, `routers.py`, `probe_schedule.py` |

## 1) Agents API

All agent runtimes must implement `silisocs.agents.base_agent.Agent`:

```python
class Agent(ABC):
    @property
    def name(self) -> str: ...

    def observe(self, observation: str) -> None: ...

    def act(self, action_spec: ActionSpec) -> ActionOutput: ...
```

`act()` returns an `ActionOutput`. Native agents usually assemble their context
inside `act()` and call `self._call_model(context, action_spec)`, which routes
the typed `ActionSpec` to the configured `LanguageModel`. Custom runtimes with
internal state should also implement
`get_state()` and `set_state(state)` for checkpoint resume.

Native configs instantiate runtime classes directly with `class_path` and
`params`. Reference implementations live in `src/silisocs/agents/native.py`
and `src/silisocs/agents/fixed.py`. Concordia-style prefab agents are supported
only behind `compat: concordia` and the optional Concordia adapter.

### Language Model API

All model providers implement `silisocs.runtime.language_models.LanguageModel`.
Agents do not call provider-specific clients directly; they use `_call_model(...)`
or, for custom low-level behavior, the typed model methods:

```python
sample_text(prompt, **kwargs) -> str
sample_choice(prompt, responses, **kwargs) -> tuple[int, str, dict[str, float]]
sample_tool_calls(prompt, tools, *, mode="single", **kwargs) -> list[ToolCall]
sample_structured(prompt, schema, **kwargs) -> dict[str, Any]
```

Use `ScriptedLanguageModel` for deterministic tests, `OpenAILanguageModel` for
the OpenAI API, `OpenAICompatibleLanguageModel` for compatible local or hosted
endpoints, and `NoLanguageModel` only when an agent never needs model output.
Unsupported typed outputs should raise rather than silently returning dummy data.

### Agent Builder API

Agent builders translate config into construction specs. They do not instantiate
live agents and they do not receive the model. Subclass
`silisocs.runtime.construction.agent_builders.AgentBuilder` and implement:

```python
def build_agent_configs(self) -> list[AgentConfig]: ...
```

The default `PersonaPipelineAgentBuilder` handles inline/config/file/Hugging Face
records, field mapping, shared/specific memories, and fixed-action plan rendering.
Custom builders may call it internally, then append additional `AgentConfig`
records. Runtime assembly remains responsible for loading classes, injecting the
`LanguageModel`, and wrapping explicit Concordia-compatible agents.

## 2) Environment App API

The core backend contract is `BackendApp` in
`src/silisocs/environments/backends/base.py`.

Common backend setup hook:

```python
def initialize(self, agent_names: list[str], **kwargs: Any) -> None: ...
```

Common optional hooks:

- `observe(actor_name: str, **kwargs) -> str`
- `update(step: int, agent_names: Sequence[str], context=None) -> None`

Timeline/recommendation capability methods live on `SocialBackendApp`, not on
plain `BackendApp`:

- `setup_social_state(*, agent_names: list[str], sim_roles=None, graph_config=None, following_graph=None, agent_bios=None) -> None`
- `get_timeline(user_name: str, limit: int = 10) -> list[dict]`
- `get_timeline_mode(timeline_mode: str, user_name: str, limit: int = 10, recsys_type: str | None = None, **timeline_config) -> list[dict]`
- `format_timeline_for_observation(timeline: list[dict]) -> str`
- `custom_verbs() -> Mapping[str, CustomVerb]` — the custom-mode verb table
  (`CustomVerb(action, arguments, needs_target)`); the base derives
  `parse_and_resolve_action`, `action_aliases()`, `verb_needs_target()` and
  `post_action(author, text, **arguments)` (used by seed posts and `inject_post`)
  from it, dispatching through `invoke_action_detailed`. Declare verbs; don't
  override the dispatcher.
- `ensure_account(display_name, bio="")` — accept or create the account a
  non-agent `inject_post` author posts from (default: known names only)
- `supported_recsys_types() -> frozenset[str]` / `init_recsys(recsys_type, **options)`
- `update_recommendations(max_posts: int = 10, active_agent_names: Sequence[str] | None = None) -> None`
- `recsys_active_types() -> set[str]` — recsys algorithm types currently live on
  the backend, so the recommendation-update component can detect a recsys that
  was rebuilt empty by checkpoint restore. Unlike the others this one does not
  raise by default; it returns an empty `set()`.

Expose executable actions with `@app_action`. `generic_action` and
`tool_calling` resolve modes discover those actions automatically.
If an action needs the acting identity, include an `agent_name: str` parameter;
the resolver injects it from the active Agent Name and omits it from
agent-facing prompts/tool schemas. Target parameters such as `target_user`
remain agent-visible.

Three bases, in order of how much they give you:

- `BackendApp` — the plain, domain-neutral base. Backends that do not use the
  timeline/recommendation GM components subclass this directly.
- `SocialBackendApp` — a pure capability interface over `BackendApp` declaring
  the methods above. Its methods raise until you implement them (except
  `recsys_active_types()`, which defaults to an empty set), so your backend owns
  its social behavior outright. The mastodon backend takes this route.
- `PlatformBackedSocialApp` — a `SocialBackendApp` subclass for backends whose
  social state lives in a local SQLite platform engine. Declare the engine class
  as `platform_class` and its database as `db_path`; the base opens the engine
  (`self._platform`) lazily on first use (so `db_path` may be set after
  `super().__init__()`), shuts it down, and checkpoints it (database snapshot plus
  the account mapping; add your own attributes through `_extra_state` /
  `_apply_extra_state`). You also inherit accounts, `get_timeline_mode`,
  `update_recommendations`, and `recsys_active_types`. `twitter_like` and
  `reddit_like` take this route.

Checkpoint and episode contract for every backend: `get_state()`/`set_state()`
cover the backend's OWN state. The game master records what happens: its
`EventRecorder` holds the logs, the episode clock (stamped by the engine) and the
committed events, which it checkpoints itself. A backend reads the episode with
`current_episode()` and reports a commit point outside an `@app_action` call with
`log_event(source_user, label, data)`. A backend no game master owns cannot act.

Custom app config:

```yaml
env:
  gm:
    backend:
      type: custom
      class_path: my_pkg.apps.MyBackendApp
      params:
        initial_cash: 20
```

The backend is a [slot](configuration.md#slots) (selected by `type` rather than
`built_in`).

## 3) Game Master API

Base class: `BaseGameMaster`
Module: `src/silisocs/environments/gm/base_game_master.py`

Direct GM methods live on `ComponentGameMaster`. `MultiFlowGameMaster` keeps
the same public methods and routes component slots by agent flow:

- `acting_agents(...)`: chooses active actors.
- `action_prompt(agent_name)`: emits typed `ActionSpec`. The GM stamps the
  resolve component's `action_format`, and binds a harness Tool Bridge for an
  agent declaring `wants_tool_surface`, onto whatever spec the action-prompt
  component built.
- `make_observation(agent_name)`: computes per-agent observation text.
- `resolve_action(agent_name, action)`: dispatches typed `ActionOutput`. A
  harness turn's `harness_turn` payload is recorded here before any resolve
  component is called.
- `set_component_params(params, *, role=None, backend=None, dry_run=False)`:
  retunes components mid-run through their declared `runtime_tunable` names;
  returns the names applied (the `set_component_params` intervention goes through
  it). Every component checks the values first (`check_params`), so a refused
  value changes nothing; `dry_run` only checks (scheduled retunes, before step 0).
- `rebuild_component(role_key, slot_cfg)`: hot-swaps one stateless component.
- `update(step, agents, context)`: runs pre-turn environment updates.
- `initialize(agents, context)`: initializes backend/app state through the
  Game Master's `components.initialize` slot.

Important integration fields used by engines/components:

- `backend`
- `agent_flow_tags`
- `flow_to_component_map`

GMs should keep state minimal: the backend, typed component slots, routing
metadata, and optional `get_state`/`set_state` hooks. They should not read the
Hydra config directly; construction code passes normalized params into backend
and component constructors.

## 4) GM Component API

Factory module: `src/silisocs/environments/gm/components/factory.py`

Every role is one entry in `ROLE_SPECS` (base class, built-ins, default, runtime
kwargs) and builds through `build_component(role, slot, wiring, config_path=...)` /
`build_role_components(...)` on `runtime.class_loading.build_slot`
(`build_role_components` also builds a multi-instance slot's named instances).
To build one component outside a game master, call
`build_component("observe", slot_cfg, ComponentWiring(context))`; the wiring carries
the GM-level inputs a role may draw on (`action_prompt_template`, `action_mode`,
`sim_roles`, tool-calling mode).

Config schema pattern:

```yaml
<slot_name>:
  built_in: <registered_name>
  class_path: <optional.module.Class>
  params: {}
  instances: {}   # optional, for flow-routed GMs
  flow_map: {}    # optional, maps flow names to instance keys
```

Each role is a [slot](configuration.md#slots). Runtime-injected values such as
`model`, `agent_names`, and app handles are passed only when a constructor
declares them; a `params` key that shadows one, or that the class does not accept,
fails naming the slot path (`env.gm.components.<role>.params`). The
`app_observation` component forwards its `params` to the backend's
`observe(...)` and validates them against that method's declared keyword
parameters at build (the old `observation_params=` bag raises a migration
`TypeError`).

Built-in component names:

- `initialize`: `social_media`, `app_initialize`, `disabled`, `none`
- `action_prompt`: `default`
- `observe`: `app_observation`, `timeline_every_turn`, `episode_only`
- `resolve`: `parsed_action`, `generic_action`, `tool_calling`
- `next_acting`: `all_agents`, `fixed_order` (activity models are sim-level: `sim.engine.participation`)
- `update`: `social_recommendation`, `disabled`, `none`

Generic component bases and defaults live directly under
`silisocs.environments.gm.components`. Social-media-only components live under
`silisocs.environments.gm.components.social_media` but keep the same built-in
YAML names.

Subcomponent interfaces in `components/base.py`:

- `BaseComponent.get_state()` and `BaseComponent.set_state(...)`
- `InitializeComponent.initialize(...)`
- `NextActingComponent.select_acting(candidates, *, step)` (default delegates to
  the legacy `acting_agent_names()`)
- `ActionPromptComponent.action_prompt(agent_name)`
- `ObservationComponent.make_observation(agent_name)` (the native base in
  `components/observe.py` owns the backend, flow tags and the
  `episode_observation_flows` short-circuit; subclasses implement
  `observe_agent(agent_name, flow)`). The game master never calls it for an
  agent whose class declares `wants_episode_observation = True` (FixedAgent):
  that agent gets `EPISODE: <n>` directly.
- `ResolveComponent.resolve_action(agent_name, action)`, plus the shared per-flow
  filter the GM binds from the slot's `flow_action_filters`:
  `set_flow_action_filters(...)`, `action_allowed(agent_name, action_name)`,
  `reject_filtered_action(...)`. A resolver returns a `ResolveReport` with
  `finished=` set so turn policies know the turn ended (`FINISH_TOKENS` in
  `runtime/types.py`).
- `UpdateComponent.update(step, agents, context)`

Default baselines are available for backends that only need `BackendApp`:

- `AppInitializeGameMasterInitializer` (built-in `app_initialize`, in
  `silisocs.environments.gm.components.initialize`) calls a backend's
  `initialize(...)`.
- `AllAgentsNextActing` and `FixedOrderNextActing` select agents without social
  timeline logic; activity models live in
  `silisocs.simulation_engines.policies.participation`.
- `AppObservationComponent` delegates to `BackendApp.observe(...)`.
- `EpisodeObservation` (built-in `episode_only`) returns `EPISODE: <n>` for
  scripted flows: to every agent routed to it, or, with `episode_observation_flows`
  set, only to agents of the listed flows.
- generic action and tool-calling resolvers dispatch backend actions discovered
  through `@app_action`.
- `AppUpdateComponent` delegates to `BackendApp.update(...)`.
- `NoOpUpdateComponent` is the explicit update slot for environments that do
  not need pre-turn state refresh.

Social-media-specific defaults are intentionally isolated under
`components.social_media`: `SocialMediaGameMasterInitializer` (built-in
`social_media`), `TimelineMakeObservation`, the custom-mode
`ParsedActionResolveComponent`, and `SocialRecommendationUpdateComponent`. They
require a `SocialBackendApp`.

Use `BaseComponent.get_state()` / `set_state(...)` only for component-owned
state that must survive checkpoint resume, such as a fixed-order index. Backend
domain state should live in the backend.

Runtime bootstrap extensions live under `silisocs.initialization`:

- `initialization.agents.AgentInitializer`
- `initialization.game_masters.GameMasterInitializerStrategy`
- `environments.gm.components.initialize.GameMasterInitializer` (the GM
  `initialize` slot's base; also re-exported from `initialization.game_masters`)
- `initialization.simulation.SimulationInitializer`

The Engine runs those phases in order: agents, Game Masters, then simulation.
Seed posts are simulation initialization and are posted through
`GameMaster.resolve_action(...)`.

Initializer contracts:

- Agent initializers receive agents plus `AgentInitializationContext`, mutate
  agent memory/observations by calling `agent.initialize(...)`, and return
  `None`.
- Game Master phase strategies receive GMs, agents, and the initialization
  context, then call each GM's `initialize(...)`. The GM delegates backend setup
  to its initialize component.
- Simulation initializers receive agents, GMs, and context after backend setup.
  Seed-post initializers generate or load seed text and post it through normal
  GM resolution, so backend action logs keep the same shape as in-loop actions.

## 5) Engine API

Modules:

- `src/silisocs/simulation_engines/base_engines.py`: concrete `RuntimeEngine`
  plus preset wrappers.
- `src/silisocs/simulation_engines/runtime_base.py`: shared dataclasses and
  protocols, including `AgentStepResult`, `StepBatch`, and `StepResult`.
- `src/silisocs/simulation_engines/policies/loops.py`: loop policies.
- `src/silisocs/simulation_engines/policies/steps.py`: step policies.
- `src/silisocs/simulation_engines/policies/turns.py`: turn policies.

Factory entrypoint: `build_engine(cfg)` in
`src/silisocs/runtime/construction/engines.py`.

`RuntimeEngine` provides startup initialization, per-step GM updates,
per-agent observe/act/resolve, action concurrency, retry telemetry, and probe
phase orchestration. There is a single engine class; the traversal is *chosen* by
its step strategy, which `build_engine` selects from `sim.engine.step.built_in`
(`base`, `sequential`, `flow`, or the `multi_gm*` traversals), and *executed* by
the engine's `SchedulingMixin`
(`src/silisocs/simulation_engines/scheduling.py`), which owns three execution
shapes: `execute_batches`, `execute_chain_groups`, and `execute_staged_groups`.
Every shipped step strategy composes those, so a new traversal usually means a
new step strategy and no engine change. A genuinely novel scheduling shape — a
different barrier or concurrency discipline — means adding a fourth execution
shape to the mixin.

## 6) Engine Policy API

Loop policies own the outer episode lifecycle and implement:

```python
def run(
    *,
    engine: Any,
    game_masters: list[Any],
    agents: list[Any],
    max_steps: int,
    start_step: int,
    verbose: bool,
    checkpoint_callback: Any | None,
) -> None: ...
```

Step policies own one episode step and implement:

```python
def run(
    *,
    engine: Any,
    step_index: int,
    game_masters: list[Any],
    agents: list[Any],
    verbose: bool = False,  # optional: passed only when declared
) -> StepResult: ...
```

Most custom step policies should call `engine.execute_batches(batches=...)` with
a sequence of `StepBatch(flow_name, game_master, turns)`. Each `turns` entry is
`(agent, action_spec)`. That method is one of the three public execution shapes
the engine's `SchedulingMixin` provides — `execute_batches(batches=...)`
(serial), `execute_chain_groups(ordered_batches=..., rest_chains=...)`
(concurrent per-flow pipelines), and
`execute_staged_groups(ordered_batches=..., rest_chains=...)` (column-major with
a per-stage barrier) — and every shipped step strategy composes them. Calling
one keeps standard action logging, retry telemetry, concurrency limits, and
`StepResult` shape. A custom step policy may bypass them, but then it owns those
responsibilities.

The `multi_gm` step policy emits its chain batches for concurrent execution:
flows run as independent pipelines through their GM chains, gated only by
shared-GM overlap (the engine's per-GM lock serializes turns when two flows touch
the same GM at once). Two sibling step policies selected via
`sim.engine.step.built_in` offer the other traversal modes: `multi_gm_serial`
(legacy row-major — each flow runs its full chain to completion before the next)
and `multi_gm_staged` (column-major with a global per-stage barrier — all flows
advance one stage at a time, with `null` chain entries idling a flow at a stage).

Turn policies own one selected agent's action cadence and implement:

```python
def run(
    *,
    engine: Any,
    game_master: Any,
    agent: Any,
    action_spec: Any,
    verbose: bool = False,  # optional: passed only when declared
) -> str: ...
```

Most custom turn policies should call
`engine.run_agent_step(game_master=..., agent=..., action_spec=...)` (`verbose`
is optional there and defaults to `False`; a policy or strategy `run` receives it
only when it declares the parameter).
That helper performs observation, `agent.act(...)`, GM resolution, and result
observation. A custom turn policy may bypass it only when it intentionally owns
the full observe/act/resolve cycle.

Under `sim.engine.executor: asyncio` a policy may additionally implement
`run_async(...)` (awaiting `engine.run_agent_step_async(...)`, the coroutine twin
of `run_agent_step`); the built-in policies do. `run_async` is optional — a
sync-only policy is run whole-turn on a helper thread under the asyncio executor,
so it keeps working unchanged.

Probe-schedule policies live in
`src/silisocs/simulation_engines/policies/probe_schedule.py` and implement:

```python
def should_run_probe_phase(self, *, step: int, orchestrator: Any) -> bool: ...
```

### Branch router policies (dynamic GM selection)

Branch routers decide which GM each of a flow's agents acts on at a
`{branch: {router, choices}}` node in a `flow_to_gms` chain (see
[Multi-GM Architecture](multi_gm_architecture.md#branch-routing)). The built-ins
live in `src/silisocs/simulation_engines/policies/routers.py` and are built by
`build_router` from a [slot](configuration.md#slots). A router is **any
callable** — no base class, no registration; the signature is formalized by the
structural `Router` Protocol in `routers.py` (its parameters are positional-only,
so your function may name them freely):

```python
def route(agents, gms, ctx):
    # agents: the flow's agent objects  -> call agent.act(...) freely
    # gms:    {gm name: game master}     -> one per choice, config order; read gm.backend freely
    # ctx:    RouteInfo(flow, step, seed) -> stable inputs for a replay-friendly decision
    return {agent.name: <chosen gm name> for agent in agents}   # cover every agent
```

The engine runs the router when the flow's chain reaches the branch stage — after
the flow's earlier hops have drained, so the router sees live backend state and
may call the agents — in all three `multi_gm*` traversals. It owns only three
things, all invisible to the author: *when* the router runs, *locking* (the router
call runs unlocked; the follow-up per-chosen-GM turn selection runs under that GM's
lock), and *validation* of the returned assignment (every agent covered, every GM
a real choice). Everything else the router does itself — read `gms[...].backend`,
build an `ActionSpec` and call `agent.act(...)`, decide from `ctx.seed`. There are
no capability flags, no context facade, and no engine-provided ask helper. Two
helpers are re-exported from `routers.py` for routers that ask agents questions:
wrap each `agent.act(...)` in `model_turn_context(agent, phase="routing",
episode_idx=ctx.step)` so the call reaches usage and retry telemetry, and parse a
free-text answer with `match_choice(answer, choices)` (exact, then whole words
longest first; never a substring).

Built-ins:

- Loop policy: `fixed_steps`
- Step policy: `base`, `sequential`, `flow`, `multi_gm` (concurrent chain
  batches), `multi_gm_serial` (legacy row-major chain traversal), `multi_gm_staged`
  (column-major chain traversal behind a global per-stage barrier), `autonomous`
  (agents free-run concurrently until an action budget or deadline; its per-agent
  loop is a turn-policy object, so it composes `execute_chain_groups` unchanged)
- Turn policy: `single_action`, `fixed_count`, `open_ended`
- Branch router: `random` (`RandomChoiceRouter`, weighted pick, deterministic per
  `(seed, flow, step, agent)`), `agent_choice` (`AgentChoiceRouter` — asks each
  agent via a CHOICE probe; `prompt` / `on_invalid` params)
- Probe schedule: `step_schedule`, `fixed_interval`, `disabled`

Turn policy params include `observe_before_act: first | always | never`.
`first` is the default and preserves existing behavior for repeated actions.
Every policy factory reads the standard [slot](configuration.md#slots) shape.

### Slot resolution (`silisocs.runtime.class_loading`)

Every `{built_in | class_path, params}` slot is resolved by one primitive, so a new
seam behaves exactly like the shipped ones:

```python
from silisocs.runtime.class_loading import build_slot, slot_class

strategy = build_slot(
    cfg.sim.my_seam,                       # the slot (mapping / DictConfig / None)
    built_ins={"default": DefaultThing, "none": NoOpThing},
    aliases={"disabled": "none"},          # alternate spellings -> one entry
    default="default",                     # used when built_in is blank
    base=Thing,                            # None for a structural Protocol role
    config_path="sim.my_seam",             # named in every error
    runtime_kwargs={"model": model},       # injected only where the class declares it
)
```

`class_path` wins; an unknown `built_in` raises listing the options; the class
must subclass `base`; `params` are strict and a `params` key colliding with a
runtime kwarg is refused; a class's `retired_params` ClassVar turns a removed
param into its migration hint. `slot_class(...)` performs the same resolution
without constructing (for a seam that inspects the class first, such as the step
strategy).

### Checkpoint restore strategies

A restore strategy subclasses `CheckpointRestoreStrategy` and implements
`restore(self, context: RestoreContext) -> None`; see
[Checkpoint Restore](configuration.md#checkpoint-restore) for the context fields.
New inputs are added to `RestoreContext`, so the signature does not change again.

### Plugin entry points

`silisocs.runtime.plugins.load_entry_points(group, on_load=None)` loads every
installed entry point in `group`, passes each loaded object to `on_load` (for
example a `register_*` function), warns and skips one that fails to import or
register, and returns the names that loaded. The `silisocs.plugins`,
`silisocs.panels`, and `silisocs.scenes` groups all load through it.

## 7) Extension Recipes

Add a custom backend app:

1. Subclass `BackendApp`.
2. Implement `initialize(...)`.
3. Implement `observe(...)` and optionally `update(...)`.
4. Add `@app_action` methods.
5. Configure `env.gm.backend.class_path` and `env.gm.backend.params`.

Add a custom GM component:

1. Implement a native context component or initializer hook.
2. Point `env.gm.components.<slot>.class_path` to the class.
3. Put public constructor settings under `params`.

Add a custom turn policy:

```yaml
sim:
  engine:
    turn_policy:
      class_path: my_pkg.policies.MyTurnPolicy
      params:
        max_actions: 5
```

Add a custom sequential-style step policy:

```python
from silisocs.simulation_engines.runtime_base import StepBatch, StepResult


class MySequentialStepPolicy:
    name = "my_sequential"

    def run(self, *, engine, step_index, game_masters, agents, verbose) -> StepResult:
        del step_index, verbose
        gm = game_masters[0]
        turns = engine.selected_turns(game_master=gm, candidate_agents=agents)
        batches = [
            StepBatch(flow_name=f"agent:{agent.name}", game_master=gm, turns=[turn])
            for turn in turns
            for agent, _spec in [turn]
        ]
        return engine.execute_batches(batches=batches)
```

Add a custom branch router:

1. Write a callable `route(agents, gms, ctx) -> {agent name: gm name}` — a plain
   function or a class whose instances are callable. Read `gms[name].backend` for
   live state, call `agent.act(...)` to involve the agent, and use `ctx.seed` /
   `ctx.flow` / `ctx.step` for a replay-stable decision. Cover every agent and
   return only GM names from `gms`.
2. Reference it from a branch node in a flow chain (`params`, if any, are bound as
   keyword arguments for a function, or constructor args for a class):

```python
# my_pkg/routers.py
def route_by_load(agents, gms, ctx, *, threshold=5):
    busy = gms["twitter_gm"].backend.recent_post_count() > threshold
    target = "reddit_gm" if busy else "twitter_gm"
    return {agent.name: target for agent in agents}
```

```yaml
env:
  gm_orchestration:
    flow_bindings:
      flow_to_gms:
        social_flow:
          - branch:
              router:
                class_path: my_pkg.routers.route_by_load
                params: {threshold: 5}
              choices: [twitter_gm, reddit_gm]
```

Add a custom probe schedule policy by implementing `should_run_probe_phase(...)`
and configuring `eval.probes.schedule.class_path`.

Add a custom probe type:

1. Subclass `ProbeBase`.
2. Implement `form_question_for_agent(agent)` and `parse_answer(raw_response)`.
3. Register the module with `eval.probes.probe_lib_module`.

Probe prompts should ask the measurement question and any answer-format
constraint. Do not inject agent identity text into probes; agents supply their
own identity/persona context when they act.

## 8) Compatibility Checklist

- Keep method signatures aligned with factory call sites.
- Treat `params` as strict public API; add `**kwargs` only when intentionally
  accepting arbitrary config keys.
- Preserve checkpoint state contracts (`get_state`/`set_state`) when stateful.
- Add targeted tests for factory construction and runtime behavior.
- Update this page when adding new built-ins or extension hooks.

## Related Docs

- [Documentation Coverage](documentation_coverage.md): coverage and staleness tracker
- [Framework Roadmap](framework_roadmap.md): near-term framework priorities
- [Environment Layer](environment_layer.md): architecture and design patterns
- [Building Agents](building_agents.md): world and builder workflows
- [Configuration Reference](configuration.md): full config keys
- [Contributing](contributing.md): lint/test workflow and coding standards
