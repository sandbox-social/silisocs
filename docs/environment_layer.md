# Environment Layer: Engine, Game Master, and Backends

For API-level extension contracts (classes, method signatures, and factory hooks), see
[Simulation Extensibility API](simulation_extensibility_api.md).

The environment layer is composed of three parts:

1. **Engine**: step loop, concurrency, probe timing, and action execution
   orchestration. The turn executor is pluggable via `sim.engine.executor`
   (`threads`, the default, or `asyncio`); see `docs/configuration.md`.
2. **Game Master (GM)**: who acts next, what agents observe, and how action text is resolved.
3. **Environment Backend**: domain state and executable actions
   (`@app_action` methods).

This page focuses on end-user and developer configurability for Engine/GM/backends.

## Design Goals

- Strong defaults that run out of the box.
- YAML-first component selection for common customization.
- Class-path extension for advanced custom components.
- Predictable `sim.action_mode` workflows (`custom`, `generic`) with explicit `sim.tool_calling.mode`.

## Current Runtime Model

- Engine remains policy-oriented (loop and scheduling concerns).
- GM follows a native component-routing style with direct typed methods.
- Backend actions are exposed as callable tools through `@app_action` methods.
- Specialized agent classes can define distinct runtime behavior (for example,
  fixed-action agents) while still using the same GM resolve components.

Flow controls use two independent settings:

- `env.gm.class_path: silisocs.environments.gm.game_master.MultiFlowGameMaster`: enables GM-side component routing.
- `sim.engine.step.built_in: flow`: enables engine-side flow scheduling.
- `sim.engine.step.built_in: multi_gm`: enables flow scheduling across multiple
  configured Game Masters.

## Canonical Structure

Canonical modules:

- `src/silisocs/environments/gm/game_master.py`: primary component-GM runtime.
- `src/silisocs/environments/gm/components/`: native slot components.
- `src/silisocs/simulation_engines/base_engines.py`: primary runtime engine.
Import from the `environments/gm/` and `simulation_engines/` packages.

## GM Component Slots (YAML)

Configure GM behavior from `env.gm.components`:

```yaml
env:
  gm:
    components:
      next_acting:
        built_in: all_agents
        class_path: null
        params: {}

      observe:
        built_in: timeline_every_turn
        class_path: null
        params: {}

      resolve:
        built_in: parsed_action
        class_path: null
        params: {}
```

This is the standard [slot](configuration.md#slots) shape. Every role is one
entry of the role table in `gm/components/factory.py` (`ROLE_SPECS`: built-ins,
base class, default, runtime kwargs), built by one function (`build_component`)
for construction, multi-instance slots and hot-swap alike. `app_observation`
forwards its `params` to `BackendApp.observe(...)`, checked at build against the
keyword params the backend's `observe` declares.

### Built-in Next-Acting Components

- `all_agents`: all agents are active each step.
- `fixed_order`: one active agent per step in cyclic order — step `s` belongs to
  `sequence[s % len(sequence)]`, which acts in whichever flow's batch (or chain
  hop) it is a candidate of. Selection is a pure function of the step (announced
  by the engine's per-step `gm.update(step=...)`; selecting before any step
  raises), so it is stateless and replay-stable.

This slot is the home of environment-derived selection. Config-derived activity
models (`activity_probability`, `activity_markov`) are sim-level participation
policies — `sim.engine.participation` — applied to the step roster before every
GM's next_acting runs (effective acting = participation ∩ next_acting). See
`docs/configuration.md` ("Social Setup and Participation").

### Built-in Observe Components

- `app_observation`: call `BackendApp.observe(...)`.
- `timeline_every_turn`: fetch timeline whenever observation is requested.
- `episode_only`: return episode-only observations (for fixed/pre-scripted flows).

`timeline_every_turn` is social-media-specific and lives under
`silisocs.environments.gm.components.social_media`. `app_observation` and
`episode_only` are generic baselines for backends that do not use timeline components.

**An omitted slot gets the backend-neutral default.** `observe` gets
`app_observation`, which renders the backend's own `observe()` (a social backend's
chronological timeline); pick `timeline_every_turn` for timeline modes,
recommenders and exposure logging. Naming a social-only component on a non-social
backend is rejected at build time (see the compatibility check below).

### Built-in Resolve Components

- `parsed_action`: parse `ACTION TYPE / TARGET ID / CONTENT / REASONING` output.
- `generic_action`: parse `ACTION: <name>` and `param: value` lines.
- `tool_calling`: use model tool-calling directly over backend action schemas.

Fixed-action directive handling:

- Fixed-action agents should emit standard action text directly (for example,
  the existing `ACTION TYPE / TARGET ID / CONTENT / REASONING` format), so
  no resolve-component modification is required.
- An agent class declaring `wants_episode_observation = True` (`FixedAgent`
  does) receives the bare `EPISODE: <n>` observation from the game master
  whatever observe component serves it; every observe component also returns it
  to agents of the flows listed in its `episode_observation_flows` param (empty
  by default).

Every built-in resolver returns a `ResolveReport` (a `str`) whose `finished` flag
is the turn-ending signal a multi-action turn policy reads: True when the
resolved action was the finish signal (`runtime.types.FINISH_TOKENS`, the
backend's `FINISHED` control action) or a completed harness turn, False for any
other action, `None` when a resolver cannot tell (policies then fall back to
scanning the text).

### Initialization Components

Engine startup runs agent initialization, Game Master initialization, then
simulation initialization. Backend setup is owned by each Game Master through
its `components.initialize` slot. Seed content is simulation initialization and
is posted later through normal `resolve_action(...)` calls.

Built-in Game Master initialize components:

- `social_media`: create users, wire follow/subreddit graphs, and bind social
  action metadata.
- `app_initialize`: call `BackendApp.initialize(...)`.
- `none`: skip backend setup.

### Built-in Recommendation Components

- `app_update`: call `BackendApp.update(...)` for backend-owned world ticks.
- `social_recommendation`: update recommendation state through the backend
  capability methods.
- `disabled` / `none`: explicit no-op update component.

Use `app_update` when world state should advance before actor selection.
Use `disabled`/`none` when no per-step update is needed. Components such as
`social_recommendation` may call backend-specific capability methods instead of
the generic update hook.

## Tool-Calling Resolve Mode

`tool_calling` is a full resolve pathway, not a parser branch.

It uses backend tools generated from `@app_action` and can include both:

- YAML action guidance (`env.gm.components.action_prompt.params.action_prompt`)
- auto-generated backend action catalog

This supports both styles:

- custom YAML guidance and action constraints
- automatic action API discovery from backend code

## Quick Customization Recipes

### 1. Switch to tool-calling without Python changes

```sh
uv run silisocs \
  env.gm.components.resolve.built_in=tool_calling \
  sim.tool_calling.mode=single
```

### 2. Keep defaults but override only Game Master initialization

```yaml
env:
  gm:
    components:
      initialize:
        class_path: my_world.gm.CustomInitializer
        params:
          graph_strategy: role_weighted
```

### 3. Force all agents active each step

```sh
uv run silisocs env.gm.components.next_acting.built_in=all_agents
```

## Writing Custom GM Components

Each component can be swapped via `class_path`. Component constructors should
use explicit keyword parameters. The factory injects common runtime values
such as `backend`, `model`, `agent_names`, `sim_roles`, and `agent_flow_tags`
when the constructor accepts them; a `params` key naming one of them is refused.

The game master owns what every component shares, so a custom component
subclassing only the public ABC gets it for free:

- **Harness agents.** For an acting agent that declares `wants_tool_surface`,
  the GM binds the per-turn Tool Bridge onto whatever spec the `action_prompt`
  component returns, runs each tool call the harness makes mid-turn through the
  `resolve` component as a typed tool call under its turn lock
  (`ComponentGameMaster.execute_tool_call`), and records the agent's
  self-describing harness turn when it ends.
- **Recording.** The GM owns the record of what happens, an `EventRecorder`
  (`environments/backends/event_log.py`, `gm.recorder`): the action, exposure and
  harness logs, the episode clock and the committed events. Every backend it owns
  reports into it; a backend no game master owns cannot act. Components reach it as
  `context.recorder` (the timeline observe component writes exposures there).
- **Several backends.** A game master with several backends (`backends:`) gives
  every component them all, as a `BackendSet` (`environments/gm/backend_set.py`):
  one catalog of `<backend>__<action>` names, executed on that backend, whose
  `initialize` / `observe` / `update` hooks run each backend's own. A component
  reaches each backend as `backend.backends[name]`; one written for a single backend
  gets the backend that has what its code uses (see below). See
  [Several backends](configuration.md#several-backends).
- **`compose`** (`components/compose.py`, for initialize / observe / update) runs
  several components in one slot, in order: each `parts` entry is an ordinary slot
  of the role, built like any component, and may name the one backend it runs on
  (`backend: feed`) — the only place a component is tied to a backend. It is one
  component to the GM (flow routing, retuning, checkpoint, hot-swap); a custom one
  subclasses `ComposedObservation` (or the initialize / update twin) and reads
  `self.parts` / `self.part_backends`.
- **Per-flow action filters.** The resolve slot's `flow_action_filters` param is
  consumed by the GM and bound to the component (`ResolveComponent.
  set_flow_action_filters`); a custom resolver checks
  `self.action_allowed(agent, action)` and answers a refusal with
  `self.reject_filtered_action(agent, action)`. Harness Tool Bridges apply the
  same check.
- **Episode-only flows.** Subclass
  `silisocs.environments.gm.components.base.ObservationComponent` (also importable
  from `components.observe`) and
  implement `observe_agent(agent_name, flow)`; the base stores the backend and
  flow tags and applies the `episode_observation_flows` short-circuit.
- **Retuning.** `ComponentGameMaster.set_component_params(params, *, role=None,
  backend=None, dry_run=False)` applies each name to the components declaring it
  in `runtime_tunable`, after every one has checked the values
  (`BaseComponent.check_params`, which a component overrides to refuse a value);
  `dry_run` only checks.

- Initialize component: subclass `InitializeComponent` and implement
  `initialize(*, agents, gm_context, context) -> None`.
- Next-acting component: subclass `NextActingComponent` and implement
  `acting_agent_names() -> list[str]`. To select per batch or per step instead,
  override `select_acting(candidates, *, step)` (the GM calls it once per
  scheduled batch; its default delegates to `acting_agent_names()`).
- Action-prompt component: subclass `ActionPromptComponent` and implement
  `action_prompt(agent_name) -> ActionSpec`.
- Observe component: subclass `ObservationComponent` and implement
  `make_observation(agent_name) -> str` (or the native observe base's
  `observe_agent(agent_name, flow)`, see above).
- Resolve component: subclass `ResolveComponent` and implement
  `resolve_action(agent_name, action) -> str` (return a `ResolveReport` with
  `finished=` to signal the end of a multi-action turn).
- Update component: subclass `UpdateComponent` and implement
  `update(*, step, agents, context=None) -> None`.

Stateful components may override `get_state()` and `set_state(state)` for
checkpoint resume — override both: restoring non-empty saved state onto a
component that only inherits the no-op `set_state()` fails loudly rather than
dropping it. Keep backend domain state in the backend; component state is
for component-local cursors, caches, or policy state.

**The game master checks a component against its backend by reading its code.**
At build time (and on a `swap_component` hot-swap) `components/backend_use.py`
parses the methods the component class runs (each from the class that defines it,
once per class) and collects every attribute they use on the game master's backend
as the framework hands it over: `self.backend.x` / `self._backend.x`, the
constructor's `backend` param and `context.backend`, `gm_context.backend` (also
`backend_for_context(gm_context)`), a param of the class's own method it passes the
backend to (`self._helper(self.backend)`), and a local alias (`b = self.backend`).
Anything else named `backend` (`agent.memory.backend`) is not the game master's.
A member reached as `backend.backends["feed"]` (directly or through a local) is
checked on that backend; one picked at run time (`.backends[name]`, `.get(...)`,
`.items()`, `.values()`) is not checked, and reaching `.backends` is no requirement
itself. Each used name must exist on the backend, or the build fails with a
`TypeError` naming what is missing — instead of an `AttributeError` mid-run. A name
a method reads through `getattr(backend, "x", default)` or `hasattr(backend, "x")`
is optional in that method only, so guard an optional capability that way where
you use it. A name the backend could still have at run time (its class defines
`__getattr__`, or assigns `self.x` somewhere) counts as present. With several
backends the same reading picks the backend a component runs on. Nothing to declare; a component may still name the
interface it needs (`required_backend = SocialBackendApp`, or any class), which the
check also enforces (a subclass of a social component opts out with
`required_backend = None`). What the code does
not show (a name built at run time, a call inside a helper outside the class) is
not checked.

Use built-ins under `src/silisocs/environments/gm/components/` as templates.

### Hot-swapping a component mid-run

`ComponentGameMaster.rebuild_component(role_key, slot_cfg)` is the seam for
replacing a whole component while a run is live (used by the `swap_component`
intervention). It rebuilds the component from its slot config with the GM's live
wiring, then re-points both the typed slot attribute and the component registry.
Only STATELESS components (empty `get_state()`) are swappable — a component that
carries state (e.g. the recsys updater) is refused, and should
be retuned via `gm.set_component_params(...)` / the `set_component_params`
intervention instead. Step strategies expose the matching seams for the
`set_turn_policy` (flow scope) and `set_router` interventions:
`set_flow_turn_policy(flow, policy)` on the flow-aware built-ins and
`set_branch_router(flow, router)` on the `multi_gm*` built-ins; a custom step
strategy opts in by defining them.
The v1 whitelist is `observe` / `next_acting` / `update`; `resolve` and
`action_prompt` are excluded because they are validated as a pair against the
GM's tool-calling mode.

### Why native component inheritance?

Pros:

- Components fit directly into native GM routing through explicit slot methods.
- You get consistent checkpoint state behavior (`get_state`, `set_state`).
- Easier interoperability with other SiliSocS components.

Tradeoffs:

- Slightly more boilerplate than plain strategy objects.
- You need to follow the component contracts carefully.

This is not a meaningful runtime-overhead concern; the main tradeoff is API discipline and code structure.

## Building a Full Custom GM

YAML slot switching is ideal for most use cases, but you can still replace the entire GM runtime.

1. Implement a native GM class exposing `initialize`, `update`, `acting_agents`,
   `action_prompt`, `make_observation`, and `resolve_action`.
2. Point config to the GM `class_path` and constructor `params`.

Typical configuration path:

- `env.gm.class_path`

This allows full control over custom inputs/outputs, component graph wiring, and orchestration logic beyond slot-level swaps.

## Pre-Built GM Defaults

The baseline game master is pre-wired with default components. Users do not need
slot-level selection for normal runs.

For incremental customization, override only one component slot in YAML and keep
other slots at baseline defaults.

## Engine Extensibility Layout

Engine extensibility lives under:

- `src/silisocs/simulation_engines/base_engines.py`
- `src/silisocs/simulation_engines/runtime_base.py`
- `src/silisocs/simulation_engines/policies/loops.py`
- `src/silisocs/simulation_engines/policies/steps.py`
- `src/silisocs/simulation_engines/policies/turns.py`
- `src/silisocs/simulation_engines/policies/probe_schedule.py`
- `src/silisocs/simulation_engines/policies/factory.py`

Configure engine turn policy from `sim.engine` and probe timing from `eval`:

```yaml
sim:
  engine:
    step:
      built_in: flow
      params:
        flow_order: [fixed_pre, default]
        agent_to_flow: {}

    turn_policy:
      built_in: single_action   # single_action | fixed_count | open_ended
      class_path: null
      params:
        observe_before_act: first  # first | always | never

eval:
  probes:
    schedule:
      built_in: step_schedule   # step_schedule | fixed_interval | disabled
      class_path: null
      params: {}
```

Built-in turn policies:

- `single_action`: one observe/act/resolve cycle per active agent.
- `fixed_count`: exactly `count` cycles per active agent.
- `open_ended`: keep acting until `finished_action_signal` or `max_actions` is reached.

Built-in probe schedule policies:

- `step_schedule`: defer to probe orchestrator schedule.
- `fixed_interval`: trigger on `start_step` + every `every_n_steps`.
- `disabled`: never run probe phase.

Probes are decoupled from step/turn policies: a `LoopStrategy` is the sole owner
of probe *timing*. The default `FixedStepsLoopStrategy` calls the module helper
`loops.run_probe_phase(engine, step=..., anchor=..., anchor_aware=...)` at three
anchors — `pre_step`, `post_step`, and once `run_end` after the loop — deploying
only the probes configured for each (via the runner's `anchors_in_use()`, which a
custom runner must provide, with `deploy(..., anchor=...)`). A
**custom loop strategy owns calling that helper**: reuse `run_probe_phase` (it
brackets the probe retry-telemetry bucket for you) at whatever boundaries you want
probes to fire, or a loop that never calls it simply runs without probes. Deciding
*which steps* run a probe phase is the separate `ProbeSchedulePolicy` seam above.

Policies use the same [slot](configuration.md#slots) shape as GM components.

Engine remains separate from GM component routing by design.

Flow routing notes:

- `flow_order` defines execution buckets per episode.
- Agents in each flow bucket still execute in parallel.
- Flow buckets execute sequentially, enabling deterministic pre/post phases
  for specialized agent classes without sacrificing per-bucket parallelism.
- Assign classes to buckets using `persona_pipeline.classes.<name>.flow_tag`.
- Add one-off overrides with `sim.engine.step.params.agent_to_flow` when a
  specific agent should move to a different phase. Override keys must match
  final Agent names.
- Agents declaring `wants_episode_observation` (FixedAgent) receive
  episode-index observations automatically; use
  `env.gm.components.observe.params.episode_observation_flows` for other flows
  that should receive them instead of timeline content.
- In `multi_gm` mode, every configured GM runs `update(...)` once at the start
  of the episode step, before flow routing and actor selection. Flow chains only
  route selected agent turns through GMs.
- Flow chain traversal mode is selected by `sim.engine.step.built_in` via three
  multi-GM step strategies (the former `sim.engine.step.params.chain_execution`
  knob has been removed; a config that still sets it raises a `ValueError` with a
  migration hint):
  - `multi_gm` (DEFAULT, concurrent): flows run as independent pipelines through
    their GM chains. Distinct flows advance concurrently, and a flow's next chain
    hop starts as soon as its own previous hop completes; turns serialize only
    when two flows touch the same GM at the same time (enforced by the engine's
    existing per-GM lock). Flows listed in `flow_order` run first as a strict
    serial prefix, preserving declared precedence such as seed-then-act
    (`fixed_pre` before `default`); every other flow runs as the concurrent
    group. A single agent's own chain hops always stay serial, since each hop
    observes the prior hop's resolution. This is the unchanged default behavior.
  - `multi_gm_serial`: legacy row-major — each flow runs its full GM chain to
    completion before the next flow, one batch at a time, in deterministic
    flow-by-flow order.
  - `multi_gm_staged`: column-major with a global per-stage barrier — `flow_order`
    flows run first as a serial prefix, then every remaining flow advances one
    stage at a time, with all flows' stage-N hops running concurrently and stage
    N+1 blocked until all of stage N finishes. A `null` entry in a flow's
    `flow_to_gms` chain (an empty slot) idles that flow at the stage so
    differently-shaped chains stay stage-aligned.
  - `autonomous`: no lockstep — every agent free-runs its own observe/act loop
    concurrently until an action budget or deadline ends the episode (see
    [configuration.md → Autonomous episodes](configuration.md#autonomous-episodes)).

Multi-GM orchestration is configured under `env.gm_orchestration`. Each
orchestrated GM must declare its own strict `backend` and `components` blocks;
missing nested keys are not filled from the default `env.gm`. Flow chains must
reference known GM names, must contain at least one real (non-null) GM, cannot
repeat a GM, and must move through strictly increasing GM `sequence` values
across their real GMs, which fixes each chain's stage ordering regardless of the
traversal mode.

A chain entry may also be a **branch node** — `{branch: {router, choices}}` — that
routes each of the flow's agents to one of `choices` (alternative GMs) at that
stage. The router is a [slot](configuration.md#slots) built by the engine
(`build_router`) into a **plain callable**
`route(agents, gms, ctx) -> {agent name: gm name}` — no base class. Built-ins are
`random` (weighted, deterministic per `(seed, flow, step, agent)`) and `agent_choice`
(asks each agent via a CHOICE probe); a `class_path` (a function or a callable class)
is the "custom function chooses" seam. The branch is a single chain stage; the engine
runs the router when the flow's chain reaches it — after the flow's earlier hops
drain, so the router sees live backend state and may call the agents — in all three
`multi_gm*` traversals, and fans the flow's agents across its choices while the shared
pre/post hops still run once on every agent. A branch requires a `multi_gm*` mode, may
not sit in a `flow_order` flow, and its choices' sequences must lie strictly between
the branch's chain neighbours. Restore and per-GM owned-flow derivation treat a branch
as "any of its choices" (`collapse_flow_chains` / `flow_chain_gm_names`).

Final Agent flow tags are materialized during construction and passed to every
Game Master. The Engine does not re-apply `agent_to_flow` at turn time.

## Shared-Flow GM Contract

`MultiFlowGameMaster` is an advanced GM class for routing multiple
component instances by flow. It uses the same runtime contracts as the baseline
GM:

- Backend apps are created through the backend factory with the configured
  `env.gm.backend.class_path` and `env.gm.backend.params`.
- Action events are written through the standard action event logger.
- Game Master initialization receives agent names, simulation roles, and
  component-owned initializer params through the configured initializer component.
- Open-ended turn policies expose `FINISHED` as an enabled backend action.

This keeps simple and shared-flow runs interchangeable from the backend and
artifact perspective. Custom shared-flow components should specialize routing,
not bypass backend initialization or logging.

## Recommended Boundary

- Put **loop, step, and turn scheduling** in Engine policies.
- Put **next actor, observe, resolve, update, and initializer behavior** in GM components.
- Put **backend action semantics** in backend `@app_action` methods.

For new environment domains, subclass `BackendApp`, expose actions with
`@app_action`, provide `observe(...)`, and use `app_observation`. Add
`update(...)` plus `app_update` when the world needs a per-step tick. Use
`SocialBackendApp` only when the backend needs the timeline, feed, parsed
social action, or recommendation capability surface.

## Action Prompt Pipeline Implementation

For detailed configuration and behavior of action prompts, see `docs/configuration.md` under **Action Prompt Additions Configuration** and **How Action Prompts Are Constructed**.

### Implementation Modules

The action prompt pipeline is implemented across three layers:

1. **Runner-time compilation** (`src/silisocs/runtime/prompts/action_prompts.py`):
   - `compile_action_prompt()` applies prompt additions such as action-count guidance
     and output-style handling.
   - Generic prompts are compiled during GM construction from the backend action catalog.

2. **Game master prompt assembly** (`src/silisocs/environments/gm/game_master.py`):
   - `ComponentGameMaster.action_prompt()` returns typed `ActionSpec`
   - If `enable_tool_calling=True`: returns `OutputType.TOOL_CALLS` with schemas in `extra_args["tools"]`
   - Keeps base prompt text unchanged

3. **Agent act layer** (`src/silisocs/agents/base_agent.py` and `src/silisocs/agents/native.py`):
    - Native agents build context in `act(...)`
    - `Agent._call_model(context, action_spec)` routes typed `ActionSpec.output_type` and `extra_args` to the language model

### Key Architectural Property

**Output format stripping:** When `tool_calling.mode != none`, the `[OUTPUT STYLE]` section is automatically stripped from the final prompt. Tool-calling uses JSON format (determined by LLM, not by text instruction). This is enforced in `compile_action_prompt()` at runner time, not downstream.

### Testing

Integration tests validate the complete prompt pipeline in `tests/environments/test_prompt_pipeline_integration.py`.
