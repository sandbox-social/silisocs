# Configuration Reference

Complete reference for all YAML configuration options.

For a generated key-by-key table of every packaged default (kept in sync with
the shipped YAML by a drift test in CI), see
[config_reference.md](config_reference.md).

## Config Groups

Configuration is split across named groups, each with a base preset in
`src/silisocs/conf/`:

| Group | Base file | Controls |
|---|---|---|
| *(root)* | `experiment.yaml` | Hydra output paths, experiment label |
| `world` | `world/default.yaml` | Run parameters, setting, event, data |
| `agents` | `agents/default.yaml` | Persona pipeline, shared memories, initial observations |
| `sim` | `sim/base.yaml` | LLM (model, API, temperature), engine, tool-calling, checkpoint |
| `env` | `env/twitter_like.yaml` | Backend construction and GM component wiring |
| `eval` | `eval/base.yaml` | Probes and evaluation timing |

---

## Slots (`built_in` / `class_path` / `params`) {#slots}

Every pluggable piece of the framework — engines, policies, GM components,
backends, checkpoint strategies, memory, routers, intervention handlers — is
configured with the same three-key **slot**:

```yaml
some:
  slot:
    built_in: shipped_name   # pick one of the shipped implementations
    class_path: null         # ...or a fully-qualified path to your own class
    params: {}               # constructor arguments for whichever was chosen
```

The rules below hold for *every* slot in this document, so the per-knob sections
only list that slot's built-ins, its base type, and its params:

- **`class_path` wins** when both keys are set. It is imported at build time and
  must satisfy that slot's contract (usually a subclass of the slot's base
  class, checked before it is constructed; routers are plain callables instead).
  An unknown `built_in` fails listing the available names and the config path; an
  unimportable `class_path` fails naming the config path.
- **`params` are strict constructor arguments.** An unknown key fails before the
  simulation starts rather than silently running with defaults — a typo'd param
  is a config error, not a surprise at step 40. The exception is a target class
  that accepts `**kwargs`. Values the runtime injects itself (`model`,
  `agent_names`, `sim_roles`, app handles) are filtered out when the constructor
  does not accept them, so you never declare them in `params` (setting one there
  is refused rather than silently shadowing the runtime's value).
- **Retired params fail with a hint.** A class may declare
  `retired_params: ClassVar[Mapping[str, str]]` (removed param -> migration
  hint); configuring a retired param fails with that hint.
- **`params: null` clears** a params block a merged config group supplied. Hydra
  merging cannot remove sibling keys, so `params: {}` leaves the group's params
  in place; `params: null` is the way to reset them.
- **A scenario file that picks another class starts from its params.** When a
  scenario's flat `env.yaml` / `sim.yaml` / `agents.yaml` / `eval.yaml` (or a
  world-variant group file) changes a slot's `built_in` or `class_path` (for a
  backend, its `type`), the params the base group gave the old class are dropped, so e.g.
  `initialize: {built_in: compose, params: {parts: [...]}}` over the social env
  does not inherit the social initializer's `graph`. Keeping the same class
  merges as before.
- Slots override from the CLI like any other key:
  `sim.engine.turn_policy.built_in=open_ended sim.engine.turn_policy.params.count=3`.
- A slot is where you extend the framework without editing it. Writing a custom
  implementation and pointing `class_path` at it is the supported path for all of
  them; see [Simulation Extensibility API](simulation_extensibility_api.md).

The slots, and where each is documented:

| Slot | Base type | Reference |
|---|---|---|
| `env.gm.backend` (`type` \| `class_path`) | `BackendApp` | [Backends](#backends), [Environment Backends](backends.md) |
| `env.gm.components.{initialize,next_acting,observe,resolve,update,action_prompt}` | `Component` | [GM Components](#gm-components) |
| `env.gm_orchestration.gms[*].components.*` | `Component` | [Multi-GM Orchestration](#advanced-multi-gm-orchestration) |
| `env.gm_orchestration.flow_bindings.flow_to_gms.<flow>[*].branch.router` | callable | [Branch routing](#advanced-multi-gm-orchestration) |
| `env.gm_orchestration.gms[*].restore` | `CheckpointRestoreStrategy` | [Multi-GM layout](#multi-gm-layout) |
| `sim.memory` | `MemoryPolicy` | [Agent Memory](#agent-memory-simmemory) |
| `sim.initialization.{agents,game_masters,simulation}` | initializer | [Memory Initialization](memory_initialization.md), [Seed Posts](#seed-posts) |
| `sim.initialization.simulation.params.provider` (under `built_in: seed_posts`) | `SeedPostProvider` | [Seed Posts](#seed-posts) |
| `sim.engine.loop` | `LoopStrategy` | [Interactive Stepping](#interactive-stepping) |
| `sim.engine.step` | `StepStrategy` | [Engine and Runtime](#engine-and-runtime) |
| `sim.engine.turn_policy` (+ `flow_turn_policies`, `gm_turn_policies`) | `TurnPolicy` | [Engine Turn Policies](#engine-turn-policies) |
| `sim.engine.participation` | `ParticipationPolicy` | [Social Setup and Participation](#social-setup-and-participation) |
| `agents.persona_pipeline.classes.<class>.params.sandbox` (CLI harness agents) | `Sandbox` | [Harness Agents → Sandboxes](harness_agents.md#sandboxes) |
| `sim.engine.control` | controller | [Interactive Stepping](#interactive-stepping) |
| `sim.checkpoint.save` | `CheckpointSaveStrategy` | [Engine and Runtime](#engine-and-runtime) |
| `sim.checkpoint.restore` | `CheckpointRestoreStrategy` | [Checkpoint Restore](#checkpoint-restore) |
| `eval.probes.schedule` | `ProbeSchedulePolicy` | [Probe schedule](#probe-schedule) |
| `interventions[*]` with `kind: custom` | `InterventionHandler` | [Mid-Run Interventions](#mid-run-interventions) |
| `agents.persona_pipeline.classes.<class>` (`class_path` + `params`) | `Agent` | [Persona Pipeline](#persona-pipeline), [Building Agents](building_agents.md) |
| `agents.builder` (custom agent builder) | `AgentBuilder` | [Building Agents](building_agents.md) |

Two near-slots differ in shape: `sim.engine.class_path` / `sim.engine.params`
replaces the whole engine and has no `built_in` (there is one built-in engine),
and `sim.engine.control` carries sibling scalars (`start_paused`,
`control_file`, `poll_interval`) alongside its `built_in` instead of putting them
in `params` — it is otherwise a normal slot: `sim.engine.control.class_path` +
`params` build a custom controller, constructed with the run's `StepGate` plus
strictly-checked `params` (an unknown key fails naming `sim.engine.control.params`).
`env.gm.backend` selects a shipped backend with `type` rather than `built_in`.

---

## Top-Level Config (`experiment.yaml`)

```yaml
defaults:
  - world: default
  - agents: default
  - sim: base
  - env: twitter_like
  - eval: base
  - _self_

hydra:
  job:
    name: ${scenario_name}_${now:%Y-%m-%d_%H-%M-%S}
  run:
    dir: outputs/${scenario_name}/${jobname_format}
  output_subdir: null

experiment_name: independent
```

Override from the CLI:

```sh
uv run silisocs env=reddit_like num_agents=500
```

### Plugins

Every registry in the framework (`register_llm_provider`,
`register_replay_mapper`, `register_event_semantics`,
`register_health_counter`, analysis `register_panel`, ...) needs your module
imported before the run starts. Two mechanisms, no core edits:

```yaml
# Top-level config: load-bearing, fails the run if an import fails.
plugins:
  - mypkg.silisocs_setup
```

Installed packages may instead declare a `silisocs.plugins` entry point in
their own packaging metadata; those modules are imported automatically on
every run (a broken one warns and is skipped, so one bad installed package
cannot take down unrelated runs). The runner also puts the project root on
`sys.path`, so scenario-local modules (`scenarios/<name>/builders.py` →
`scenarios.<name>.builders`) are importable without any of this.

---

## Run Parameters (`world/default.yaml`)

Run parameters live in the `world` config group (placed at config root via
`@package _global_`):

| Parameter | Default | Description |
|-----------|---------|-------------|
| `num_agents` | `10` | Number of agents to create (any value works; personas recycle past the bundled 100, see below) |
| `num_steps` | `5` | Simulation steps to run |
| `run_name` | `run1` | Run identifier (used in output path) |
| `seed` | `1` | Random seed |
| `scenario_name` | `default` | Scenario identifier (used in output path) |
| `jobname_format` | *(template)* | Output directory name template |
| `experiment_name` | `independent` | Experiment label used in `jobname_format` |
| `output_dir` | `""` | Explicit run output directory. Empty (recommended) means "use Hydra's per-run path"; a non-empty value overrides it — see [Output Configuration](#output-configuration) |

Every scenario's `world/default.yaml` must declare all of these, including
`output_dir`: a scenario world group **replaces** the base one rather than
merging with it (Hydra searchpath shadowing), so an omitted key is missing, not
inherited.

---

## Sim Parameters (`sim/base.yaml`)

### LLM

| Parameter | Default | Description |
|-----------|---------|-------------|
| `sim.llm.provider` | `openai` | Model provider: `openai`, `openai_compatible`, `scripted`, `disabled`, a built-in preset (see below), a registered name, or a class path |
| `sim.llm.name` | `gpt-4o-mini` | LLM model name (passed to the model factory) |
| `sim.llm.api_base` | `null` | Required base URL when `provider: openai_compatible`; also overrides the base URL of `provider: openai` (e.g. a proxy) and of a built-in preset |
| `sim.llm.api_key` | `null` | API key (or set via the provider's environment variable). `openai_compatible` and keyless presets (`ollama`) send a placeholder when unset — never `OPENAI_API_KEY`, which would hand your OpenAI key to a third-party endpoint. Masked in every run artifact (`effective_config.yaml`, a multirun's `multirun.yaml`, checkpoints), together with every other credential-named key (`token`, `secret`, `password`, `authorization`, `*_key`, `apiKey`, …), CLI overrides that set one, URL userinfo, and secret-named query parameters |
| `sim.llm.temperature` | `0.5` | Sampling temperature |
| `sim.llm.disabled` | `false` | Use a no-op model (no API calls). **Incompatible with tool-call parsing** — see the note below; for an offline smoke run use `sim.llm.provider=scripted` instead |
| `sim.llm.extra_kwargs` | `{}` | Provider request kwargs such as OpenAI-compatible `extra_body` settings |
| `sim.llm.pricing` | `null` | Optional `{input_per_1m, output_per_1m}` USD rate for cost reporting |

**Retries.** Every provider shares one bounded retry loop: a transient provider error
(connection, timeout, HTTP 408/409/429/5xx) and, for tool-call and structured-output
requests, a reply that could not be used (no tool calls, malformed arguments,
non-object JSON) are retried with capped exponential backoff; a programming or
configuration error (a bad `model_kwargs` key, an unknown model, auth) raises at
once. The loop is tuned per process by environment variables, not config:
`SIM_LLM_MAX_RETRIES` (default 50), `SIM_LLM_BACKOFF_BASE_SECONDS` (5) and
`SIM_LLM_BACKOFF_MAX_SECONDS` (30). Each retry is logged at WARNING by
`silisocs.runtime.language_models.base`.

**The no-op model cannot be combined with tool-call parsing.**
`sim.llm.disabled: true` (equivalently `sim.llm.provider: disabled`) builds a
no-op model whose tool-call sampling returns an **empty** list, which the agent
layer rejects — so every agent turn would fail and the run would commit no
actions. Because the packaged default is `sim.tool_calling.mode: single`,
`sim.llm.disabled=true` **on its own now fails at build**, before any agent is
constructed:

```text
Config error: sim.llm.disabled=true cannot be combined with sim.tool_calling.mode='single'.
```

The error names the two ways out:

- **`sim.llm.provider=scripted`** (and drop `sim.llm.disabled`) — a deterministic
  offline model that *does* answer tool calls. This is the smoke-run option, and
  what every "dry run with no LLM calls" example in this page uses. Its default
  tool answer is a plumbing check (the first offered tool its text completes —
  see [Building Agents](building_agents.md)); set `sim.llm.extra_kwargs.tool_calls`
  per backend when the smoke run should exercise specific actions.
- **`sim.tool_calling.mode=none`** — keep the no-op model; agents then emit plain
  text read by the `parsed_action` / `generic_action` resolve components.

The check reads the **top-level** `sim.tool_calling.mode` only: a per-GM
`env.gm.tool_calling` / `env.gm_orchestration.gms.<name>.tool_calling` override
does not exempt a run from it.

**Token usage & cost.** OpenAI-compatible providers record `response.usage`
per call, split by phase — `probe` (evaluation spend; the loop brackets probe
deployment the same way scheduling brackets action turns), `action` (the
simulation itself), and `other` (initialization and out-of-band calls). Per-model
token totals ride into `sim_metrics.json` under
`episode_metrics[].retry_telemetry` (per-episode cumulative) and a run-level
`meta.llm_usage` summary with `per_model`, `totals`, and a `by_phase` split, so
instrumentation cost is separable from experiment cost. Providers that
omit `usage` are counted under `calls_without_usage` rather than guessed. Setting
`sim.llm.pricing` adds `estimated_cost_usd` per model, per phase, and overall — a
single rate applied to every model, so for a mixed-model run with differing real
prices read the per-model token counts and price them yourself. `pricing` is telemetry-only:
it never affects model construction or the effective-config dedup.

**Built-in provider presets.** Common providers that expose an OpenAI-compatible
API are available as named presets. Set `sim.llm.provider` to the name and supply
the key via the listed environment variable (or `sim.llm.api_key`); `sim.llm.name`
selects the model.

| Preset | Endpoint | API key env var |
|--------|----------|-----------------|
| `anthropic` | `https://api.anthropic.com/v1/` | `ANTHROPIC_API_KEY` |
| `gemini` | `https://generativelanguage.googleapis.com/v1beta/openai/` | `GEMINI_API_KEY` |
| `openrouter` | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` |
| `groq` | `https://api.groq.com/openai/v1` | `GROQ_API_KEY` |
| `together` | `https://api.together.xyz/v1` | `TOGETHER_API_KEY` |
| `deepseek` | `https://api.deepseek.com` | `DEEPSEEK_API_KEY` |
| `mistral` | `https://api.mistral.ai/v1` | `MISTRAL_API_KEY` |
| `fireworks` | `https://api.fireworks.ai/inference/v1` | `FIREWORKS_API_KEY` |
| `xai` | `https://api.x.ai/v1` | `XAI_API_KEY` |
| `ollama` | `http://localhost:11434/v1` | none (local) |

These presets route through the OpenAI-compatible client, so they inherit the same
retry, backoff, and telemetry support. Anthropic and Gemini are reached through
their OpenAI-compatible endpoints. For a provider not listed here, use
`provider: openai_compatible` with an explicit `sim.llm.api_base`, or register a
custom provider (see [Building Agents](building_agents.md)).

**Where model config is strict, and where it is open.** Two different surfaces
live in `sim.llm`, and they have opposite rules:

- **The config surface** — `provider`, `name`, `api_base`, `api_key`,
  `temperature`, `disabled`, `extra_kwargs` (plus telemetry-only `pricing`) — is
  **closed**. An unknown key under `sim.llm` (or under a per-class `model` block)
  fails validation naming the key. Building the model is strict too: if
  `api_base`, `api_key`, or `extra_kwargs` is *set* (their defaults are unset) and
  the selected provider's constructor cannot accept it, the run fails at build
  naming the provider and the offending field(s) rather than silently sending
  requests to the wrong endpoint. Only relevant to custom providers — every
  built-in and preset accepts all of them. `model_name`, `log_file`, `debug`, and
  `temperature` are framework-supplied with defaults, so a fixed-model or custom
  provider may ignore them.
- **`extra_kwargs` contents** are **open** for API-backed providers (`openai`,
  `openai_compatible`, every preset): the mapping is merged into the chat-completion
  request body, so its keys are the provider API's vocabulary, not the framework's.
  A key the API does not know surfaces as that API's error on the first call.
  The exception is `provider: scripted`, which has no request body — there
  `extra_kwargs` are the scripted model's constructor params (`text_response`,
  `tool_calls`, `behavior_class_path`, …) and a typo fails at build.

### Engine and Runtime

| Parameter | Default | Description |
|-----------|---------|-------------|
| `sim.max_concurrent_actions` | `1000` | Max parallel LLM calls per step |
| `sim.engine.loop.built_in` | `fixed_steps` | Episode-loop strategy. `fixed_steps` (the only built-in) runs steps from `start_step` up to `num_steps`, firing probe anchors, interventions, and checkpoints at each boundary; `class_path` swaps in a custom `LoopStrategy` (see [Interactive Stepping](#interactive-stepping)) |
| `sim.action_mode` | `custom` | Prompt style: `custom` (world prompt) or `generic` (backend-generated). An omitted `resolve` slot gets `generic_action`; a social backend's custom verbs resolve with `parsed_action`, set explicitly. A game master acting in text (tool calling `none`) in `custom` mode needs an action prompt (`action_prompt.params.action_prompt`, or agent/flow templates, or a `class_path` prompt component); without one it fails at build, since nothing would show agents which actions exist. The check is per agent, once agents are built, against the action-prompt component that serves the agent's flow (its per-agent and per-flow templates and a flow instance's own `action_prompt` count); an agent that does not read the prompt (`FixedAgent`) needs none |
| `sim.tool_calling.mode` | `single` | Tool dispatch mode: `none`, `single`, or `multi` |
| `sim.preflight.prompt_tokens_per_call` / `completion_tokens_per_call` | `1200` / `180` | Tokens per model call assumed by Studio's pre-launch cost estimate. A run ignores them |
| `sim.prompt_additions.action_count_guidance` | `true` | Add `[ActNum]` marker and action count guidance to prompt (both action modes). A flow instance of the action-prompt slot that sets its own `action_prompt` shows that text, with the same additions (and the primary slot's `output_style` unless it sets its own) |
| `sim.checkpoint.every_n_steps` | `null` | Save checkpoints every N steps when set (a positive integer; any other value fails at startup) |
| `sim.checkpoint.explicit_steps` | `[]` | Additional explicit checkpoint steps (a list of integers) |
| `sim.checkpoint.source_run` | `null` | Previous output directory to restore from (explicit resume) |
| `sim.checkpoint.source_step` | `null` | Exact checkpoint step to restore from inside `source_run` (requires `source_run`); `null` selects the latest checkpoint |
| `sim.checkpoint.auto_resume` | `true` | Resume from this run's own output directory if it already contains checkpoints; ignored when `source_run` is set. Refused when the config changed since those checkpoints (see [Fresh start vs resume](#fresh-start-vs-resume)) |
| `sim.checkpoint.branch.*` | `null` | Launcher-owned lineage metadata (`id`, `group_id`, `parent_run_id`, `checkpoint_step`, `mode`, `continuation_seed`, `override_keys` (default `[]`)). Studio writes it for checkpoint branches; ordinary resumes leave it unset. Any field set requires `id` and `sim.checkpoint.source_run` |
| `sim.checkpoint.save.built_in` | `monolithic_json` | On-disk checkpoint layout: `monolithic_json` (one JSON per step, the long-standing format) or `sharded` (a `step_N_checkpoint.json` manifest + NDJSON object shards + raw SQLite sidecar `.db` files with sha256; `params.objects_per_shard`, default 500). Restore reads both layouts transparently; `class_path` accepts a custom `CheckpointSaveStrategy` |
| `sim.checkpoint.restore.built_in` | `social_action_event_replay` | Checkpoint restore strategy for any resume (`source_run`, or an auto-resume of this run's own checkpoints) |
| `sim.telemetry.record_active_agent_names` | `false` | Retain each episode's active-agent *name list* in `sim_metrics.json` (kept in memory for the whole run — O(active × steps)). Counts (`active_agents`) are always recorded |
| `sim.engine.step.built_in` | `base` | Engine step policy: `base`, `sequential`, `flow`, `multi_gm`, `multi_gm_serial`, `multi_gm_staged`, or `autonomous` (agents free-run concurrently until an action budget or deadline ends the episode; see [Autonomous episodes](#autonomous-episodes)). The three `multi_gm*` strategies select the flow-chain traversal mode: `multi_gm` (concurrent, default — flows advance as independent pipelines, serializing only when two flows touch the same GM), `multi_gm_serial` (legacy row-major — each flow runs its full GM chain to completion before the next), `multi_gm_staged` (column-major with a global per-stage barrier — all flows advance one stage at a time). A `class_path` strategy is built the same way: the engine-level keys (`agent_to_flow`, `gm_turn_policies`, `gm_concurrency_caps`) are consumed by the engine, and `flow_order`, `flow_turn_policies` (as built turn policies), `flow_chains`, and `seed` are passed only when its constructor declares them; every other key is its own strict param |
| `sim.engine.step.params.gm_turn_policies` | `{}` | Per-GM turn policy overrides keyed by GM name, each value a turn-policy [slot](#slots); applies under any step mode and is resolved per batch by GM name |
| `sim.engine.step.params.gm_concurrency_caps` | `{}` | Per-GM concurrency caps (`{gm_name: int}`); caps how many of that GM's agent turns run at once via a per-GM semaphore. Effective per-GM limit = `min(cap, sim.max_concurrent_actions)`; empty map = the global cap governs every GM. Applies under any step mode |
| `sim.engine.turn_policy.built_in` | `single_action` | Global turn policy — how many actions an agent takes per step: `single_action`, `fixed_count`, or `open_ended` |
| `sim.engine.executor` | `threads` | Turn executor: `threads` (one pool worker per in-flight turn) or `asyncio` (turns run as coroutines on one background event loop — thousands of LLM calls in flight on a handful of threads). Agents/models that provide `act_async` / `sample_*_async` (the shipped `NativeAgent`, `FixedAgent`, and OpenAI-compatible providers do) run loop-native; sync-only custom agents, models, and turn policies automatically run on helper threads, and both kinds mix freely in one step. `sim.max_concurrent_actions` keeps its meaning — max in-flight turns — under either executor (the loop's helper-thread pool is sized to it, so a sync-only roster is not capped below it); scheduling semantics (flow chains, barriers, per-GM caps and locks) are identical |
| `sim.engine.participation.built_in` | `all` (base.yaml) | Sim-level roster filter applied before scheduling, every GM `next_acting`, **and per-step GM `update`s** (so per-step backend work like the recsys refresh is O(active), not O(population); update components that need the full population declare `requires_full_roster = True`): `all` (pass-through), `activity_probability`, `activity_markov`, or a `class_path`. Effective acting = participation ∩ `next_acting`. **Default is `all`** (everyone acts every step — deterministic, matches the pre-participation behavior, and keeps bare `env=` preset runs whose roles aren't `user` from silently dropping to random participation). Activity gating is **opt-in**: a social scenario sets `built_in: activity_probability` (plus per-role `activity_transition_rates`) in its own sim config. Both `sim/base.yaml` and the in-code `build_engine` fallback default to `all` |
| `sim.engine.class_path` | `null` | Whole-engine swap seam: a fully-qualified path to a custom `RuntimeEngine` subclass. When set, the engine is that class, built with the standard kwargs (`loop_strategy`, `step_strategy`, `turn_policy`, `gm_turn_policies`, `gm_concurrency_caps`, `participation`, `interventions`, `seed`, `executor`, `recorder`, `worker_cap`) — construction reads the config, the engine does not; unset uses the built-in `RuntimeEngine`. `sim.engine.params` are passed to that class as strict constructor arguments (an unknown key fails at build); the built-in engine takes none, so setting them without `class_path` fails. Prefer the policy seams (loop/step/turn_policy/participation `class_path`) unless you must replace the engine lifecycle itself |
| `sim.engine.control.built_in` | `none` | Interactive run control — pause / step one episode / resume a running simulation. `none` (default) attaches no gate and the loop runs every episode uninterrupted (zero cost). `stdin` reads `n`/next `[k]`, `c`/continue, `p`/pause, `s`/stop from the terminal between episodes. `control_file` obeys a JSON file another process (Studio) writes: `{"target": <int\|null>, "stopped": <bool>}` — `target` is the first episode index to hold before (`null` = run freely). Control acts at episode boundaries; a paused loop still checkpoints per step, so it stays resume-stable if the process exits. See §"Interactive Stepping" below |
| `sim.engine.control.start_paused` | `false` | Hold before episode 0 until the controller advances the run. Studio's interactive launch defaults this to `true` |
| `sim.engine.control.control_file` | `null` | Path the `control_file` controller polls (default `<output>/run.control`). Studio passes an explicit path both it and the runner agree on. The file is a live command channel owned by the running process: any pre-existing file at that path is discarded at launch (a stale `stopped` from a prior run cannot end a fresh one) — pre-seed a held start with `start_paused` instead |
| `sim.engine.control.poll_interval` | `0.3` | `control_file` poll cadence in seconds |
| `sim.roleplaying_instructions` | *(template)* | System prompt injected into every agent. Use `{name}` placeholder. |

> **Migration — `multi_gm` is now concurrent by default.** `sim.engine.step.built_in:
> multi_gm` runs flows as independent pipelines that advance concurrently (serializing
> only on shared-GM overlap). A `main`-era config that expected the old serial
> row-major traversal (each flow runs its full GM chain to completion before the next
> starts) must set `sim.engine.step.built_in: multi_gm_serial`. The removed
> `sim.engine.step.params.chain_execution` knob now raises a `ValueError` with this hint.

### Interactive Stepping

`sim.engine.control` lets you drive a running simulation one episode at a time —
pause it, advance a single episode, resume free-running, or stop it — from the
command line or from Studio. It adds one thread-safe gate the episode loop
consults at each boundary; the default (`none`) attaches no gate, so ordinary
runs are unaffected.

**Command line** (`stdin` controller):

```bash
silisocs scenario=my_world num_steps=50 \
  sim.engine.control.built_in=stdin \
  sim.engine.control.start_paused=true
```

Between episodes, type: `n` / `next [k]` (advance one or `k` episodes), `c` /
`continue` (run freely to `num_steps`), `p` / `pause` (hold at the next
boundary), `s` / `stop` (end the run cleanly). Closing stdin (e.g. piping) runs
freely, so a non-interactive invocation never hangs.

**Studio.** An interactive launch shows Step / Play / Pause / End-run controls on
the live view; they write the run's `control_file` and the runner obeys it at
each boundary. See [studio.md](studio.md).

**Other drivers.** The control file has one writer beside its reader:
`silisocs.simulation_engines.control.write_control_file(path, *, target=None,
stopped=False)` atomically replaces the file with one command (`{"stopped": true}`,
or `{"target": <int|null>}`), so a script drives a run exactly as Studio does.
When the gate holds an episode the loop appends `{"kind": "held", "step": N}` to
`run_events.jsonl`; the next `step_started` for that step marks the release, so an
observer reads "paused" from the event feed instead of inferring it.

Control acts at **episode boundaries** (an in-flight episode always finishes),
and every paused loop still checkpoints per step, so a paused or stopped run is
resume-stable if the process exits — resume it later with the normal checkpoint
flow (`sim.checkpoint.auto_resume`).

**Custom loop strategies.** The episode loop (`FixedStepsLoopStrategy`) is
replaceable via `sim.engine.loop.class_path`, so interactive control is exposed
as a helper rather than welded into the built-in loop — the same arrangement as
probe timing (`loops.run_probe_phase`). A custom `LoopStrategy` inherits
play/pause/step/stop by calling it at its own episode boundary:

```python
from silisocs.simulation_engines.policies.loops import await_step_permission

while step < max_steps:
    if not await_step_permission(engine, step):
        break  # a stop was requested
    ...
```

It returns `True` immediately when no gate is attached, so a strategy that calls
it costs nothing on a non-interactive run, and it emits the `held` run event, so a
custom loop keeps observers working too.

A custom controller (`sim.engine.control.class_path`) receives the gate as its
first positional argument plus its strict `params`; `path` and `poll_interval`
(from the `control_file` / `poll_interval` siblings) are passed to a controller
that declares them, and configuring either under `params` is an error.

### Per-GM action_mode and tool_calling overrides

`sim.action_mode` and `sim.tool_calling.mode` set the global defaults. A single
default GM (`env.gm`) and each orchestrated GM (`env.gm_orchestration.gms[*]`)
may additionally set optional per-GM overrides:

```yaml
env:
  gm_orchestration:
    gms:
      - name: social_gm
        action_mode: generic
        tool_calling: single        # scalar: none | single | multi
        # ... backend + components ...
```

Each unset key falls back to the global `sim.action_mode` / `sim.tool_calling.mode`
(today's behavior). The per-GM override is a **scalar** `tool_calling: <mode>`
(a sibling to the scalar `action_mode`). The retired `tool_calling_mode` key and the
`tool_calling: {mode: ...}` block form each raise a migration error pointing at the
scalar spelling — the block form survives only at the global `sim.tool_calling.mode`.

Resolve compatibility is validated **per GM** against each GM's *effective*
tool-calling mode, by asking the selected resolve class (built-in or `class_path`)
for its declared `consumes_tool_calls` flag: a GM whose effective mode is
`single`/`multi` needs a resolver that consumes tool calls (the built-in
`tool_calling`), and a GM whose effective mode is `none` needs one that does not
(`generic_action`, `parsed_action`). A custom resolve subclasses `ResolveComponent`
and declares `consumes_tool_calls = True` when it reads `OutputType.TOOL_CALLS`
(a `ToolCallingResolveComponent` subclass inherits it). A resolve slot naming
neither `built_in` nor `class_path` is checked as the default the GM would pick
(`generic_action` in generic action mode or on a non-social backend,
`parsed_action` on a social one).

---

## Running and Creating Scenarios

Scenarios live in `scenarios/{name}/conf/` and override package defaults.
The run command:

```bash
uv run silisocs --config-path scenarios/misinformation/conf
```

### Directory Structure

```
scenarios/
└── my_world/
    └── conf/
        ├── world/
        │   └── default.yaml             # Run parameters + setting/event/data
        ├── agents/
        │   ├── default.yaml             # Persona pipeline, shared memories
        │   └── thin.yaml                # Lightweight variant (optional)
        ├── agents.yaml                  # Partial persona-pipeline overrides (optional)
        ├── env.yaml                     # Platform/GM overrides (optional)
        ├── eval.yaml                    # Probe config overrides (optional)
        └── sim.yaml                     # LLM + engine overrides (optional)
```

### How Config Overrides Work

Two mechanisms layer on top of the package defaults:

**Layer 1, Hydra SearchPath Plugin**: a registered `SearchPathPlugin` prepends
the scenario conf dir to Hydra's search path before composition. This gives
`world/default.yaml` and `agents/default.yaml` from the scenario conf dir
higher priority than the package defaults, so they replace the package
`world/default.yaml` and `agents/default.yaml` entirely.

**Layer 2, Manual merge** (runs inside `main()` after Hydra composes,
`runtime/configuration/external.py`): handles partial-override files that don't
replace their group wholesale. Two families, merged in this order:

- **Four flat files**, merged into the group named by the filename, in the fixed
  order `agents.yaml` → `env.yaml` → `eval.yaml` → `sim.yaml`. Each must contain
  a YAML mapping (anything else fails naming the file), and each carries **no**
  `@package` directive — its top-level keys are placed under the group named by
  the file. So `sim.yaml`'s `engine:` key becomes `sim.engine`, and `eval.yaml`'s
  `probes:` key becomes `eval.probes`.
- **World-variant overlay files**, merged only when the run passes a
  `world=<variant>` override: `env/<variant>.yaml`, `sim/<variant>.yaml`, and
  `eval/<variant>.yaml` (in that order) are read from the scenario conf dir and
  merged into the `env` / `sim` / `eval` groups. This lets one scenario directory
  carry several paired worlds under matching filenames — running
  `world=public_goods_game` also pulls in
  `scenarios/public_goods_game/conf/env/public_goods_game.yaml`. Missing variant
  files are simply skipped.

  These are the same files Hydra would treat as **group options**, and the two
  routes differ: `env=<variant>` *replaces* the `env` group, while the
  world-variant overlay only *merges* on top of whatever `env` group is already
  composed (`env/twitter_like.yaml` by default). Merging cannot remove the base
  group's sibling keys, so a variant that swaps to a different backend should also
  be selected as a group — which is why the non-social scenarios document
  `world=X agents=X env=X` together.

**Priority order** (highest → lowest):

1. CLI overrides (`num_steps=1 sim.llm.provider=scripted`)
2. Scenario flat files merged in Layer 2 (`env.yaml`, `sim.yaml`, …)
3. Scenario `world/default.yaml` and `agents/default.yaml` (via plugin searchpath)
4. Package defaults in `src/silisocs/conf/`

CLI overrides are re-applied after the Layer-2 merge, so a key they set wins over
the scenario's flat files.

#### When a CLI override needs `++` {#cli-override-plus-plus}

A CLI override is **struct-validated by Hydra at compose time**, against the
config as it exists at the end of Layer 1 — the packaged defaults plus the
scenario's `world/` and `agents/` *group* files, but **not** its flat `sim.yaml` /
`env.yaml` / `eval.yaml` / `agents.yaml`, which are merged afterwards in Layer 2.
So a plain `key=value` override can only target a key that already exists in the
packaged config (or in a scenario group file). Most slot `params:` blocks in the
packaged config are empty (`params: {}`), which means **every key inside them is
"new"** as far as compose-time validation is concerned — even when the scenario
you are running fills that block in from a flat file.

Concretely, `src/silisocs/conf/sim/base.yaml` ships
`sim.engine.turn_policy.params: {}`, while `scenarios/misinformation/conf/sim.yaml`
sets `max_actions: 5` under it. Overriding it from the CLI fails:

```bash
# ✗ fails at compose time
uv run silisocs --config-path scenarios/misinformation/conf \
    sim.llm.provider=scripted num_steps=0 \
    sim.engine.turn_policy.params.max_actions=3
```

```text
Could not override 'sim.engine.turn_policy.params.max_actions'.
To append to your config use +sim.engine.turn_policy.params.max_actions=3
Key 'max_actions' is not in struct
    full_key: sim.engine.turn_policy.params.max_actions
    object_type=dict
```

Prefix with `++` (force-add-or-override) and it works — the value is re-applied
after Layer 2, so it lands on top of the scenario's `max_actions: 5`:

```bash
# ✓
uv run silisocs --config-path scenarios/misinformation/conf \
    sim.llm.provider=scripted num_steps=0 \
    ++sim.engine.turn_policy.params.max_actions=3
```

The rule is "does the **composed** config already declare this exact key?", not
"does my scenario's flat file set it?". Keys the packaged defaults declare —
`num_steps`, `sim.llm.provider`, `sim.engine.turn_policy.built_in`,
`env.gm.backend.type`, `env.gm.components.observe.params.timeline_posts`
(declared in `env/twitter_like.yaml`), … — take a plain `=`. Keys inside a
`params: {}` block the packaged defaults leave empty need `++`:
`sim.engine.{loop,step,turn_policy,participation}.params.*`,
`sim.memory.params.*`, `sim.checkpoint.{save,restore}.params.*`,
`eval.probes.schedule.params.*`, `env.gm.components.resolve.params.*`, and any
backend/component param a non-default `env=` preset introduces. `++` is
force-add-or-override and is always safe, so when in doubt use it; plain `+` is
add-only and errors when the key already exists after composition.

**A scenario's config-group files REPLACE their group; its flat files are
MERGED.** A scenario `world/default.yaml` shadows the base `world` group entirely
rather than layering onto it, so it must re-declare every universal run param the
base provided — `jobname_format`, `scenario_name`, `run_name`, `output_dir`,
`num_agents`, `num_steps`, `seed` — under a `# @package _global_` directive. The
same whole-group replacement applies to `agents/default.yaml` and to any `env/`,
`sim/`, or `eval/` group file. Flat `agents.yaml`/`env.yaml`/`sim.yaml`/`eval.yaml`
merge into their groups and need no re-declaration.

Only `world` files *need* a `@package` line, because they are the ones that
deviate from the default: `# @package _global_` puts their keys at the config
root instead of under a `world` key. Every other group file lands in the package
Hydra derives from its group directory, so the directive is optional there —
the packaged `agents/default.yaml`, `sim/base.yaml`, and `eval/base.yaml` write
it explicitly for readability, while **none of the packaged `env/*.yaml` files
carry one at all** (nor do the scenario `env/` group files); they rely on the
implicit `env` package, with the same net result.

Missing a param that `hydra.run.dir` interpolates (typically `jobname_format`)
fails before the run starts; the error names the key and this rule.

### Running a Scenario

```bash
# Run with scenario defaults
uv run silisocs --config-path scenarios/election/conf

# Override specific parameters
uv run silisocs --config-path scenarios/election/conf \
    num_agents=500 num_steps=100

# Use alternate agents variant
uv run silisocs --config-path scenarios/ai_conference/conf \
    agents=thin

# Dry-run with no LLM calls (for testing)
uv run silisocs --config-path scenarios/misinformation/conf \
    num_steps=1 sim.llm.provider=scripted

# View merged config before running
uv run silisocs --config-path scenarios/election/conf --cfg job
```

### Creating a New Scenario

**Option 1: Via Studio**

1. Start Studio: `silisocs-studio --output-root outputs --port 8765`, then open
   the tokenized URL it prints ([Access control](studio.md#access-control))
2. Open Scenarios and create or select a scenario
3. Edit the declarative form or its bidirectional YAML mirror
4. Run Preflight, then Save and Launch
5. Studio writes the source files under `scenarios/{name}/conf/`

**Option 2: Manual**

The step-by-step walkthrough — a worked world file, a worked agents file, and
the common patterns (multiple classes, broadcast accounts, scripted agents,
switching backends) — lives in the [Scenario Guide](scenario_guide.md). It is
the canonical version; this page is the key reference behind it.

The minimum is two files:

```bash
mkdir -p scenarios/my_world/conf/world scenarios/my_world/conf/agents
```

```yaml
# scenarios/my_world/conf/world/default.yaml   (run params + narrative)
# @package _global_
scenario_name: my_world
jobname_format: "N${num_agents}_T${num_steps}_${run_name}"
num_agents: 3
num_steps: 20
seed: 42
run_name: my_world
output_dir: ""
setting: { name: My Setting, background: [Background detail 1] }
event: { name: My Event, context: "Event description used in agent memories." }
data: {}
```

```yaml
# scenarios/my_world/conf/agents/default.yaml   (who is in the world)
# @package agents
persona_pipeline:
  classes:
    user:
      count: ${num_agents}
      class_path: silisocs.agents.native.NativeAgent
      sim_role_name: user
      data:
        source: inline
        records:
          - { name: Alex, persona: Alex follows local policy and posts updates. }
          - { name: Blair, persona: Blair follows tech news and debates concisely. }
          - { name: Casey, persona: Casey moderates and keeps threads on topic. }
      field_map: { name: name, context: persona }
```

`sim.yaml`, `env.yaml`, and `eval.yaml` are optional partial overrides merged on
top of the defaults; the sections below document every key they may set.

Every final agent spec must have a unique `name`. For most persona-pipeline
sources, map it with `field_map.name`. A source whose records carry persona text
but no name (such as `nvidia/Nemotron-Personas-USA`) sets
`derive_name_from_context: true` on the class, and custom builders can derive
names as part of their own config-to-spec logic. Runtime construction
still rejects unnamed or duplicate specs before the simulation starts. Agent
names are the runtime identities used by GMs, backends, flows, probes, logs, and
checkpoints.

### Output Structure

With `output_dir: ""` (the recommended value), simulation output goes to
`outputs/{scenario_name}/{jobname_format}/{scenario_name}_{timestamp}/`:

```
outputs/
└── default/
    └── N10_T5_independent_run1/           # hydra.run.dir  ({jobname_format})
        ├── default_2026-05-01_12-30-00/   # hydra.job.name — the run directory
        │   ├── run_manifest.json          # Self-describing run index
        │   ├── effective_config.yaml      # Runtime-resolved config
        │   ├── sim_metrics.json           # Timing and run stats
        │   ├── action_events.jsonl        # Per-step action log
        │   ├── probe_events.jsonl         # Probe outputs
        │   └── checkpoints/               # Step checkpoints (if enabled)
        ├── default_2026-05-01_12-30-00.log
        └── configs/N10_T5_independent_run1/
            └── effective_config.yaml      # Runtime-resolved config (credentials masked)
```

The timestamp is in the leaf, so repeated runs of the same parameters accumulate
side by side instead of overwriting each other. `hydra.output_subdir` is `null`:
Hydra's own snapshot (`config.yaml`, `hydra.yaml`, `overrides.yaml`) would carry
CLI credentials verbatim, so it is not written (and there is no `.hydra/`
directory); the runtime mirrors its redacted effective config into `configs/`.
A multirun's `multirun.yaml` is redacted in place when each job starts.

### Preflight validation

Every run validates the composed config **before** any model is constructed or any
checkpoint is loaded. In addition to the structural and `class_path` checks, two
cross-cutting validators run against `agents.persona_pipeline.classes` as it is
actually composed (i.e. under the `agents` package, the way every scenario writes
it):

- **Cross-references.** `fixed_action.action_set_ref` must name a known set.
  (`fully_connected_targets` is checked by the `social_media` GM initializer at
  startup, against the roles the built agents carry — see the GM initialize slot
  under [Seed Posts](#seed-posts).) Each
  `eval.probes.probes.<id>` must be a mapping declaring a `probe_type` or a `class_path` (see [probes](probes.md)), so a
  mis-shaped probe block cannot silently deploy zero probes — except for an entry
  the probe deployer would skip anyway (`deployment.enabled: false`, globally or
  on the entry), so a disabled stub is not required to carry one.
- **Data files.** A class's `data.path` (for the file sources `local_json`, `csv`,
  `jsonl`), its `shared_memories.path`, and `fixed_action_sets.file` must resolve
  against the scenario directory. A typo fails preflight naming the path.

An unresolved interpolation in the agents config (e.g. `${event.contxt}`) is also
an error rather than a literal `${...}` pasted into every affected persona.

To run these checks **without launching a run**, use the `silisocs-config-dry-run`
CLI; `--config-path <dir>` (accepting either `scenarios/x` or `scenarios/x/conf`)
restricts it to one scenario. See [Usage](usage.md).

---

## World Config (`world/default.yaml`)

Defines run parameters and the narrative context. Uses `@package _global_` so
all keys are placed at the config root. Scenario-specific content lives in
`scenarios/*/conf/world/default.yaml`.

```yaml
# @package _global_
scenario_name: my_world
num_agents: 50
num_steps: 20
seed: 42
run_name: my_world
jobname_format: "N${num_agents}_T${num_steps}_${run_name}"

setting:
  name: My Community
  background:
    - A social media community with distinct user groups.

event:
  name: The Event
  context: |
    Full narrative context injected into agent memories.

data: {}   # Scenario-specific structured data (e.g. news_file)
```

`${event.context}` and `${setting.background}` are available as interpolation
targets in `agents/default.yaml` and other config files. The root `data:` block is
also passed to the agent builder, so a persona class with
`use_news_file_posts: true` reads `data.news_file` from here.

---

## Agents Config (`agents/default.yaml`)

Defines the persona pipeline, shared memories, and initial observations. Uses
`@package agents` so all keys are nested under `agents.*`. Scenario-specific
content lives in `scenarios/*/conf/agents/default.yaml`.

### Persona Pipeline

```yaml
# @package agents
persona_pipeline:

  defaults:                     # Applied to all classes
    params:
      world_context: ${event.context}
      seed_post: ""
      bio: ""
      style: ""
      goal: null
    shared_memories:
      - "A shared memory for all agents."
    field_map:
      name: name
      context: persona

  classes:
    <class_name>:
      count: ${num_agents}              # Number of agents in this class
      class_path: silisocs.agents.native.NativeAgent
      sim_role_name: user               # Role name for activity rates
      flow_tag: default                 # Optional class-level flow tag
      model: null                       # Per-class LLM override: scalar name OR
                                        # a full {name, temperature, provider,
                                        # api_base, api_key, extra_kwargs,
                                        # disabled} block overriding sim.llm
                                        # per-field (unset fields fall back to
                                        # global). Models are deduped by effective
                                        # config, so a no-override run still shares
                                        # one model while classes differing in any
                                        # field get distinct model objects.
      data:
        source: inline                 # inline | config_path | local_json | hf_dataset
        records:
          - name: Alex
            persona: Alex follows local policy and posts practical updates.
      field_map:
        name: name
        context: persona
      params:
        goal: "Have a productive discussion."
      shared_memories:
        - "Class-specific memory."

shared_memories:
  - ${event.context}

initial_observations:
  - "{name} is at home checking their social media feed."
```

**Class keys are a closed set.** Each `persona_pipeline.classes.<class>` mapping
accepts exactly the keys the builder reads:

`class_path`, `compat`, `count`, `data`, `derive_name_from_context`, `field_map`,
`fixed_action`, `flow_tag`, `include_news_images`, `model`,
`name_from_context_words`, `params`, `shared_memories`, `sim_role_name`,
`specific_memories_field`, `use_news_file_posts`.

Anything else fails validation naming the class, the bad key, and the nearest
valid key — so `flow_tags:` no longer silently leaves every agent in the default
flow. Per-agent constructor arguments belong under `params` (which stays open:
it is validated against the agent class's own constructor at build time): keys a
class's own `params`/`field_map` name must be accepted, so a typo fails at build,
while what the builder fills in for every class — `defaults.params`,
`defaults.field_map`, and its own fields (`context`, `sim_role`, `seed_post`,
memories, …) — reaches a class only if its constructor declares it (the spec
records these as `lenient_params`). A class-level `shared_memories` block is shared
within that class only — it is added to the run-wide `shared_memories`, never to
other classes' agents. A bare memory string that looks like a file name
(`memories.txt`) must resolve to a file; it is never taken as literal memory text. A
custom
`agents.builder.class_path` defines its own class vocabulary, so the check is
skipped when one is configured.

### Fixed-action sets

A class with `fixed_action.enabled: true` draws its actions from a named set under
`fixed_action_sets` (`inline:` sets declared in the agents config, and/or a `file:`
loaded at build time). The block may be declared under `agents:` or at the config
root (the `@package _global_` world-file spelling); both are validated and both are
loaded, with the `agents:` spelling winning if a config carries both. Every
rejection here **raises**, naming the class and the
offending entry — a dropped or rescheduled fixed action silently changes what the
scenario does while the run still looks healthy:

- `enabled: true` with no `action_set_ref`, or an `action_set_ref` naming no
  inline set (when no `file:` is configured), fails **preflight** at config
  validation.
- An action entry that declares neither `action` nor `action_type` is an error,
  not a skipped entry.
- `args` must be a mapping, and `actions` must be a list.
- `episode` must be a non-negative integer. A malformed value is an error — it
  used to silently become `0` and fire the action at the very first step.

### Data Sources

| Source | Required Keys | Description |
|--------|--------------|-------------|
| `hf_dataset` | `dataset`, `split` | HuggingFace Datasets (cached after first download) |
| `inline` | `records` | Records defined directly in YAML |
| `config_path` | `path` | Dot-path reference into another config section (e.g. `candidates`) |

### Count vs. available records (persona recycling)

A class's `count` (commonly `${num_agents}`) sets how many agents the class
builds; the data source supplies the persona records. The builder reconciles the
two automatically:

- **`count` ≤ records**: the record list is truncated to `count`.
- **`count` > records**: the records are **recycled** to reach `count`, and each
  extra pass gets a numbered suffix so agent names stay unique
  (`Alex`, `Alex 2`, `Alex 3`, …). A single `WARNING` is logged naming the class
  and the shortfall.
- **`count` > 1 with no `data` block**: raises, naming the class. There is no
  record to recycle, so the class could only ever build one agent; building it
  silently would leave the run short of the agents the scenario asked for.
- **`count` must be a non-negative integer** (`0` disables the class). A negative
  or non-numeric `count` raises, naming the class.

This means any `num_agents` works out-of-the-box. There is no silent cap at the
record count. The bundled default agents config ships **100 distinct starter
personas**, so the default scenario scales to large agent counts before any
recycling happens. For fully distinct personas at larger scale, point the class
at a bigger data source (`csv`, `jsonl`, or `hf_dataset`) instead of relying on
recycling.

### `num_agents` vs. per-class `count`

There are two related knobs, and it is important to understand which one is
authoritative:

| Field | Scope | Role |
|-------|-------|------|
| `num_agents` | run param (config root) | **Declared total.** Convenience value used in the job name and run metadata, and commonly referenced as `count: ${num_agents}`. |
| `count` | per persona-pipeline class | **Authoritative.** How many agents that class builds. |

The **actual** number of agents is the **sum of every class's `count`**: it is
neither capped nor padded to `num_agents`. In the default config one class uses
`count: ${num_agents}` and the others use `count: 0`, so the totals agree. If you
add classes with explicit counts, make sure they **sum to `num_agents`** (set
unused classes to `count: 0`).

If the built total diverges from `num_agents`, a `WARNING` is logged at build
time, since this usually indicates the class counts were not kept in sync with
the declared total. The warning appears when the run starts (including in
Studio's run log) — Studio's pre-launch preflight does not sum class counts, so
it will not flag the mismatch before you launch.

### Alternate Agents Variants

Create additional files alongside `default.yaml` for lightweight or experimental
variants:

```
agents/
├── default.yaml    # Full persona set
└── thin.yaml       # Minimal personas for fast testing
```

Select at runtime using the Hydra config group override syntax:
```bash
uv run silisocs --config-path scenarios/ai_conference/conf \
    agents=thin
```

---

## Env Config (`env/twitter_like.yaml`)

### Backends

Seven backend types are registered by name in
`silisocs.environments.backends.factory`: `twitter_like`, `reddit_like`,
`mastodon`, `messaging`, `public_goods`, `resource_market`, and `virtual_space`.
Six of them ship a packaged `env` preset you can select with `env=<name>`
(`twitter_like`, `reddit_like`, `mastodon`, `messaging`, `resource_market`,
`virtual_space`); `public_goods` has no packaged preset and is configured by the
bundled `scenarios/public_goods_game`. Full descriptions of each backend's
actions and mechanics are in [Environment Backends](backends.md).

**Twitter-like (default)**
```yaml
gm:
  backend:
    type: twitter_like
    class_path: null
    params:
      app_description: |
        Twitter-like social backend. Agents can create posts, reply, like, ...
```

**Reddit-like**
```yaml
gm:
  backend:
    type: reddit_like
    class_path: null
    params: {}
```

**Mastodon (remote)**
```yaml
gm:
  backend:
    type: mastodon
    class_path: null
    params:
      perform_operations: false
      reset_server_on_setup: false
      media_dir: null               # directory agents may attach media from (null = disabled)
```

Dry-run is the packaged default. Live mutation requires `silisocs[mastodon]`,
server URL/API credentials, and an explicit
`env.gm.backend.params.perform_operations=true` override. Server clearing is
separately gated by `env.gm.backend.params.reset_server_on_setup=true` and resets
exactly the run's accounts. Media attachments (`post_toot.media_links`,
`post_status.media_files`) are names of files inside `media_dir`; with the default
`null` they are refused, so an agent can never make the process upload arbitrary
local files. A rate-limited or slow (30 s timeout) server call fails the action
instead of stalling the agent's turn. Saved login credentials go to
`MASTODON_CREDENTIALS_DIR` (default `~/.config/silisocs/mastodon`, mode 0700),
never the working directory. See [Installation](installation.md) for `.env` setup.

**Messaging** (`env=messaging`) — the default agent-to-agent direct-message /
broadcast channel. In-memory, no database; compose it with a game backend through
a multi-GM flow chain ("talk, then move"), or run it standalone.

```yaml
gm:
  backend:
    type: messaging
    class_path: null
    params:
      history_window: 20          # delivered messages an observation shows (most recent kept)
      max_message_length: 2000    # longer submissions are REJECTED, not truncated
      app_description: |
        You are in a group of participants who communicate by direct message.
        You can send a private message to any named participant, or broadcast a
        message that everyone will see.
    enabled_actions: null
    excluded_actions: null
```

Actions are `SEND_MESSAGE` (private, to one named participant) and `BROADCAST`
(everyone sees it). Delivery is observational and happens at round boundaries —
a message sent in round *t* appears in other participants' observations from
round *t+1* (the sender sees it at once), so what anyone sees never depends on
turn timing and stays deterministic under any executor — and privacy is a
rendering rule: everything is stored once and the committed log
records all traffic, but `observe` shows an agent only what they sent, what was
sent to them, and broadcasts. The packaged preset pairs it with `app_initialize` /
`all_agents` / `app_observation` / `tool_calling` / `app_update` components and
names the GM `messaging_gm`.

**Public goods** — the reference game-theoretic backend (a repeated linear
public-goods game). It has no packaged `env` preset; the shipped configuration
lives in `scenarios/public_goods_game/conf/env/public_goods_game.yaml`.

```yaml
gm:
  backend:
    type: public_goods
    class_path: null
    params:
      endowment: 20            # tokens per player per round
      multiplier: 1.6          # pool multiplier (keep 1 < multiplier < N)
      num_rounds: ${num_steps}
      history_window: 0        # resolved rounds shown in the observation (0 = all)
      app_description: |
        You are playing a repeated public-goods game. ...
```

A contribution must be a whole number of tokens between 0 and `endowment`
(`2.5` is rejected rather than rounded), and contributions after round
`num_rounds` are refused.

**Resource market** (`env=resource_market`)
```yaml
gm:
  backend:
    type: resource_market
    class_path: null
    params:
      initial_cash: 20
      initial_inventory:
        food: 1
        wood: 0
        ore: 0
      production_capabilities:      # what each sim role can produce per production action
        farmer: {food: 2}
        woodworker: {wood: 2}
        miner: {ore: 2}
        merchant: {food: 1, wood: 1, ore: 1}
      role_needs:                   # what each role must consume each upkeep interval
        farmer: {wood: 1}
        woodworker: {food: 1}
        miner: {food: 1}
        merchant: {food: 1}
      upkeep_interval: 2            # steps between upkeep rounds (0 disables upkeep)
      initial_satisfaction: 0       # starting satisfaction score per agent
      fulfilled_need_reward: 1      # satisfaction added per need met at upkeep
      shortage_penalty: 1           # satisfaction removed per need unmet at upkeep
      resources: [food, wood, ore]  # the tradable resource vocabulary
      app_description: |
        You are operating in a resource market environment. ...
```

The packaged preset declares **four** roles — `farmer`, `woodworker`, `miner`,
and `merchant` — in both `production_capabilities` and `role_needs`. Both maps are
looked up by agent **name** first, then by sim **role**; `production_capabilities`
also accepts a `default` key as a catch-all, and an agent matching no `role_needs`
entry simply has no upkeep needs. An agent with no matching capability may produce
one unit of any listed `resources` entry per action. Quantities and prices must
be positive whole numbers (`1.5` is rejected, not truncated), and bought or
cancelled listings are dropped from the market state.

**Virtual space** (`env=virtual_space`)
```yaml
gm:
  backend:
    type: virtual_space
    class_path: null
    params:
      rooms: [atrium, garden, workshop]
      starting_room: atrium
      room_descriptions:
        atrium: A bright central hall with paths to every other room.
        garden: A quiet garden for private conversations.
        workshop: A practical room filled with tools and shared projects.
      connections: null          # null = fully connected; or a map of room -> [reachable rooms]
      room_tasks:                # the packaged preset ships all three
        - task_id: welcome_board
          room: atrium
          description: Prepare a shared welcome board for later arrivals.
          required_effort: 2
          completion_message: The welcome board now summarizes the group's first impressions.
        - task_id: garden_map
          room: garden
          description: Sketch a map of quiet places in the garden.
          required_effort: 2
          completion_message: The garden map now helps visitors find calm corners.
        - task_id: repair_bench
          room: workshop
          description: Repair the central workbench for future collaboration.
          required_effort: 3
          completion_message: The repaired workbench is ready for group projects.
      app_description: |
        You are operating in a virtual space. ...
```

Room events are local: an agent's observation shows only what happened in its
current room (moves into or out of it, notes, task work, conversations) plus
space-wide announcements.

`resource_market`, `virtual_space`, `messaging`, and `public_goods` are in-memory
references with **no database** — `db_path` belongs to the SQLite social backends
only.

**`app_description`** is a param every shipped backend accepts (it backs the
backend's `description()`). It is the human-readable blurb the auto-generated
action catalog puts at the top of the prompt under `sim.action_mode: generic`, so
editing it is the no-code way to reframe what the platform *is* for the agents
without touching the per-action descriptions. Under `action_mode: custom` the
world's own `action_prompt` supplies that framing instead, and
`app_description` is only surfaced where a backend chooses to use it.

Custom backend apps can be loaded without editing the factory:

```yaml
gm:
  backend:
    type: custom
    class_path: my_pkg.apps.MyBackendApp
    params:
      custom_setting: value
```

`gm.backend` is a [slot](#slots), except that it selects a shipped backend with
`type` rather than `built_in`.

### Several backends in one game master {#several-backends}

Most game masters have one backend (`gm.backend`). When agents act across several
connected environments at once — a feed, a market and a town square, say — list
them under `gm.backends` instead, each under a name:

```yaml
gm:
  name: town
  backend: null              # set backends instead (the two are exclusive)
  backends:
    feed:
      type: twitter_like     # every gm.backend key: type, class_path, params, enabled_actions, ...
    market:
      type: resource_market
      params: {initial_cash: 20}
  components:
    resolve: {built_in: tool_calling}
```

- **The components see one catalog.** Its actions are each backend's, named
  `<backend>__<action>` (`feed__create_tweet`, `market__BUY_LISTING`); the
  `FINISHED` control action appears once, unprefixed. Tool schemas, the generic
  prompt, per-flow `flow_action_filters` (`enabled_actions: [feed__report_post]`)
  and harness Tool Bridges all use these names, and executing one runs it on that
  backend, which validates and commits it as it would alone. Backend names are
  lowercase words joined by single underscores, and a prefixed name must fit the
  64-character tool-name limit. `resolve` defaults to `generic_action` (set
  `tool_calling` for tool-calling agents; harness agents work with either); the
  social `parsed_action` grammar cannot read prefixed names.
- **Every component gets all the backends.** An empty slot gets its neutral
  default (`app_initialize`, `app_observation`, `app_update`, ...), which runs each
  backend's own hook: the observation shows each backend's under a `[<backend>]`
  heading. A component written for one backend works unchanged: when the backends
  together lack what its code uses but exactly one backend has it all, it gets that
  backend (`timeline_every_turn` reads the feed; its exposure rows name `feed`).
  When two backends would fit, the build fails as ambiguous; the component then
  reaches the one it means as `backend.backends["feed"]`. An `initialize`,
  `observe` or `update` slot must still reach **every** backend — otherwise that
  backend's world would never be set up, shown or advanced — so one that runs on
  some backends only (a single-backend component alone in its slot, or a compose
  leaving a backend out) fails the build, naming the `compose` parts to write.
  Leave a backend out on purpose with a part `{backend: <name>, built_in: none}`. `resolve` and
  `action_prompt` are the exception: the agent's prompt, its Tool Bridge and resolve
  must name actions alike (`<backend>__<action>`), so one of them that fits only one
  backend fails the build (the social `parsed_action` here) — write it for all the
  backends and reach the one it means by name. See
  [Component compatibility](#component-compatibility).
- **`compose`** (initialize, observe, update) runs several components in one slot,
  in order; each part is an ordinary slot of the role, built like any component (an
  observation joins the parts'). A compose is the one place a backend is named: a
  part with `backend: <name>` runs on that backend alone (its observation headed
  `[<name>]`), so each backend gets the component meant for it; a part naming none
  is given all of them, like any component:

  ```yaml
  observe:
    built_in: compose
    params:
      parts:
        - {backend: feed, built_in: timeline_every_turn, params: {timeline_posts: 8}}
        - {backend: market}                             # the market's own observation
  update:
    built_in: compose
    params:
      parts:
        - {backend: feed, built_in: social_recommendation}
        - {built_in: app_update}                        # every backend's own update
        - {class_path: my_project.town.MarketNews}      # all backends, its own rule
  ```

  Parts may themselves be composes (a bundle for one backend). Naming a backend the
  game master does not have, or a part that cannot run on the backend it names,
  fails at build, as does a compose that leaves a backend with no part (write
  `{backend: <name>, built_in: none}` to leave it out on purpose, e.g. a moderators'
  view without the market). Two backends of one type are told apart only by naming them.

  A compose is one component: it may differ by flow (`instances` / `flow_map` on a
  `MultiFlowGameMaster`), `set_component_params` reaches its parts, and its parts'
  state checkpoints inside it (each part's state saved with its class and backend,
  so a checkpoint of a reordered or reshaped compose is refused, not misapplied).
  Each update part gets the roster it declares (`requires_full_roster`); a custom
  compose that overrides `update` runs its parts itself and gets the roster it
  declares. It serves a single-backend game master alike.
- **Cross-backend rules and dynamics are components.** A custom `resolve`
  (subclass `ToolCallingResolveComponent` and check before delegating) enforces a
  rule spanning backends — for every agent kind, since harness tool calls run
  through resolve too. A custom `update` moves one backend from another's activity,
  acting through the catalog (`backend.invoke_action_detailed("feed__create_tweet",
  ...)`). Both reach each backend as `backend.backends["market"]`. A backend never
  holds a handle to another backend, so every effect is a recorded action and
  replays with its backend. There are no transactions across backends.
- **Layout and records.** The game master records everything, as every game master
  does: one `action_events.jsonl` (and exposure and harness logs) in its directory
  (the run directory, or `<output>/<gm_name>/` beside other game masters), each row
  naming its `backend` and `backend_type`. Each backend keeps its database under
  `<gm dir>/<backend>/`. The run manifest records each backend as
  `<gm_name>.<backend>` (`town.feed`), with its database, event semantics and viewer.
- **Interventions** target the game master by its name (`gm: town`): `inject_action`
  with a prefixed `action`; `inject_post` with `backend: feed` (or none, when one
  backend takes posts); `set_component_params` and `set_recsys` reach compose parts
  too, every component declaring the name unless `backend: <name>` limits them to
  the components running on that backend (a compose's parts naming it, or one
  written for it alone) — e.g. `{kind: set_recsys, recsys_type: reddit, backend:
  forum}` switches the forum's recommender and leaves the tweets'. A `backend` the
  game master does not have fails before the first step.
  Seed posts go to the one backend that takes posts, or to the one the seed-posts
  initializer's `backend` param names.
- **Checkpoints.** The game master checkpoints each backend's snapshot by name, and
  its recorder's committed events once, and restores from those snapshots, so every
  backend must provide checkpoint state (all shipped backends except `mastodon` do);
  replay restore does not apply.
- It is one game master to the engine: every step strategy, including `autonomous`
  (one action budget spans all its backends), and every multi-GM chain or branch,
  treats it like any other. For venues agents visit one at a time, or choose
  between, use several game masters instead
  ([Multi-GM](multi_gm_architecture.md)).

### Enabled Actions

By default agents can use all backend actions. Restrict to a subset:

```yaml
env:
  gm:
    backend:
      enabled_actions:
        - create_tweet
        - reply_to_tweet
        - like_tweet
        - FINISHED
      excluded_actions:
        - report_post
```

Action names may be canonical decorated backend function names or selectable
aliases such as `FINISHED`. Unknown names fail during backend construction. If
an action is matched by both `enabled_actions` and `excluded_actions`, the run
fails loudly instead of guessing which list wins.

`enabled_actions` distinguishes "no filter" from "an empty allow-list":

| Value | Meaning |
|---|---|
| `null` (or absent) | no filter — every `@app_action` is exposed |
| `[]` | an allow-list matching nothing — **no** actions are exposed |
| `[a, b]` | only `a` and `b` are exposed |

A filter that leaves no callable action fails during backend construction rather
than at the agent's first turn. `FINISHED` does not count: it only ends a turn,
so a catalog holding only it still leaves agents with nothing to do.

### Action Aliases (agent-facing renaming)

Give backend actions simpler/different agent-facing names without editing backend
code, to simplify the action vocabulary agents see and emit:

```yaml
env:
  gm:
    backend:
      action_aliases:
        create_tweet: post            # rename: agents see + call "post"
        like_tweet: [like, fav]       # "like" is displayed; "fav" also accepted
```

- The key is an existing action (its canonical method name or current selectable
  name); the value is a single new name (rename) or a list (the first is shown to
  agents, all are accepted by the parser).
- The renamed name appears in the auto-generated action catalog/prompt, and the
  canonical name plus every alias all resolve to the same action.
- Works across resolve modes: `generic`/`tool_calling` dispatch aliases directly;
  the custom `parsed_action` parser receives the token normalized to the
  canonical method name.
- Unknown actions, empty names, or a name that collides with another action fail
  loudly at backend construction. Aliases are applied before
  `enabled_actions`/`excluded_actions`, so filters may reference either vocabulary.

#### Per-flow action filters

`env.gm.backend.enabled_actions`/`excluded_actions` apply to every agent on that
backend. To restrict the action surface *per flow* (e.g. a `lurker` flow that
may only `like`/`repost` while a `poster` flow may publish), add a
`flow_action_filters` map on the resolve component. It is enforced at resolve
time (the disallowed action is rejected before the backend runs) and only ever
*further-restricts* the backend-wide filter:

```yaml
env:
  gm:
    components:
      resolve:
        built_in: parsed_action        # parsed_action | generic_action | tool_calling
        params:
          flow_action_filters:
            default:                    # fallback for any unlisted flow
              enabled_actions: null     # null => all backend actions
            lurker:
              enabled_actions: [like, repost]
            poster:
              excluded_actions: [follow_user]
```

Keys are flow tags (from `persona_pipeline.classes.<class>.flow_tag` or
`sim.engine.step.params.agent_to_flow`); values reuse the same
`enabled_actions`/`excluded_actions` vocabulary as the backend filter and match
both canonical and selectable names. This works on the default
`ComponentGameMaster` (no `MultiFlowGameMaster` needed). The terminal `FINISHED`
signal is never blocked, so open-ended flows can always terminate. Omitting the
key preserves current behavior. In `custom` (`parsed_action`) mode, specify
filters using the agent-facing verbs the backend declares in `custom_verbs()`
(`post`, `like`, `reply`, `repost` for twitter_like), which also honour the
backend's `enabled_actions`/`excluded_actions`; in `generic`/`tool_calling` mode, use backend action names. The
strictness follows the RESOLVE COMPONENT (not `sim.action_mode`): under
`resolve.built_in: parsed_action`, names that match no backend action are
matched literally and logged as a warning (world-defined verbs may
legitimately be absent from the catalog); under `generic_action` or
`tool_calling` — the catalog-bound resolvers — such a name can never match a
real action, so it is a build-time `ValueError`. Per-flow filtering enforces; to also *hide* actions from a flow's prompt,
give that flow its own `action_prompt` instance via `MultiFlowGameMaster`.
`flow_action_filters` is owned by the game master, not by a particular resolver:
the GM binds it to whichever resolve component fills the slot, so a custom
`class_path` resolver gets the filter without declaring the param (it calls
`self.action_allowed(agent, action)` before executing and answers a refusal with
`self.reject_filtered_action(agent, action)`). Harness agents get the same filter:
their Tool Bridge hides whatever the resolve component serving their flow forbids,
and each tool call they make mid-turn runs through that resolve component.

| Backend | Common actions |
|---------|----------------|
| `twitter_like` | `create_tweet`, `reply_to_tweet`, `like_tweet`, `unlike_tweet`, `repost_tweet`, `quote_repost_tweet`, `follow_user`, `unfollow_user`, `mute_user`, `unmute_user`, `search_posts`, `get_trending_posts`, `report_post`, `update_profile`, `view_profile`, `do_nothing`, `FINISHED` |
| `reddit_like` | `create_reddit_post`, `create_comment`, `upvote`, `downvote`, `unlike_post`, `dislike_post`, `undo_dislike_post`, `get_home_feed`, `get_post_comments`, `search_subreddits`, `get_trending_posts`, `report_post`, `mute_user`, `unmute_user`, `update_profile`, `view_profile`, `do_nothing`, `FINISHED` |
| `mastodon` | `post_toot`, `reply_to_toot`, `like_toot`, `boost_toot`, `follow_user`, `unfollow_user` |

### Harness agents (no GM config needed)

**Harness agents** (embedded harnesses such as Hermes — see
[Harness Agents](harness_agents.md); OpenClaw is not runnable yet) need no special
game-master components. Point a persona class at a harness agent
(`class_path: silisocs.agents.harness.fake.FakeHarnessAgent` / `hermes.HermesAgent`,
optional `params.probe_mode` = `model` default or `harness`) and run on the **default** GM. The game master
itself binds the per-turn Tool Bridge onto the action spec of every agent that wants one
(whatever `action_prompt` component is configured), runs each tool call the harness
makes mid-turn through the agent's resolve component (under the GM's turn lock, as a
typed tool call — so a custom resolver's rules bind harness agents too), and records
the self-describing harness turn when it ends — so harness and native agents mix
freely in one GM, including one with custom `action_prompt` / `resolve` components.

### Seed Posts

Initialize agent feeds with background posts before the simulation starts. Where the
text comes from is the `provider` slot (`{built_in | class_path, params}`, strict
params); `built_in` defaults to `agent`:

| `provider.built_in` | Description | `params` |
|------|-------------|----------|
| `agent` | Ask agents for starting posts through their normal act path | `prompt` (optional) |
| `csv` | Pre-written posts from a CSV file (`name`/`username` + `seed_post`/`previous_tweets` columns) | `file_path` |
| `json` | Pre-written posts from a JSON file (`{"agent_name": "post_text"}`) | `file_path` |
| `fallback` | File values first, agent-generated posts for missing agents | `file_path`, `file_type`, `prompt` |
| `none` | Disable seed posts (organic growth only) | — |

A `provider.class_path` names your own `SeedPostProvider` subclass
(`silisocs.initialization.simulation.seed_posts`), implementing
`get_seed_posts(*, agents, context) -> {agent name: text}`.

The `agent` path sends a spec tagged `seed_post`: a `FixedAgent` answers with its
configured `seed_post` (none if empty) without consuming a plan item, and a harness
agent answers on its probe path (no harness turn). A `csv`/`json` file that has a seed
post for none of the run's agents fails at startup.

Each seed post is made by the backend of the game master that owns the agent's flow:
the initializer asks it for its post action (`SocialBackendApp.post_action`), so a
custom social backend gets seed posts by declaring its post verb — there is no
per-backend table to extend. `post_args` overrides that action's arguments (for
example `{subreddit: news}` on a `reddit_like` backend; unset, the backend's own
`default_subreddit`). A backend that declares no post action refuses seed posts
loudly; seed a non-social backend with an `inject_action` intervention at step 0
instead. On a game master with several backends, seed posts go to the one that takes
posts, or, when more than one does, to the one `backend` names. With several game masters, an agent whose flow no GM owns is a startup
error (a single-GM run posts everything through its one GM).

```yaml
sim:
  initialization:
    simulation:
      built_in: seed_posts
      class_path: null
      params:
        provider:
          built_in: agent       # agent | csv | json | fallback | none
          params: {}            # e.g. {file_path: seeds.csv} for csv/json/fallback
        post_args: {}           # overrides for the backend's post action
        backend: null           # several backends: the one that takes the posts
```

Agent and Game Master initialization are configured separately:

```yaml
sim:
  initialization:
    agents:
      built_in: raw_memory
      class_path: null
      params: {}
    game_masters:
      built_in: default
      class_path: null
      params: {}
```

Each native Game Master has an initialize component slot:

```yaml
env:
  gm:
    components:
      initialize:
        built_in: social_media   # social_media | app_initialize | none | disabled
        class_path: null
        params: {}
```

(`none` and `disabled` are aliases for the same no-op initializer.) The classes live
beside the other GM components: `GameMasterInitializer` (the base a custom
`class_path` subclasses), `NoOpGameMasterInitializer` and
`AppInitializeGameMasterInitializer` in
`silisocs.environments.gm.components.initialize`, and
`SocialMediaGameMasterInitializer` in
`silisocs.environments.gm.components.social_media.initialize`.

The `social_media` initializer takes one param, `graph` (the follow-graph and
backend setup config: `network_type`, `fully_connected_targets`, subreddits, ...).
At startup it checks every `fully_connected_targets` entry against the sim roles the
run's agents carry plus the roles the persona pipeline declares — a persona class's
`sim_role_name`, defaulting to the class name (an explicit `sim_role_name: null` or
`""` also means the class name) — and raises on a role that is neither (typically
the class name where the two differ), since the graph generator would otherwise
silently make no hubs. A declared role whose class builds no agent (`count: 0`, an
ablation arm) is accepted: it simply has no hubs.

### Agent Memory (`sim.memory`)

`sim.memory` governs how a NativeAgent *records* observations and *renders* the
"Memory" section of its prompt at runtime — distinct from
`sim.initialization.agents`, which only SEEDS memories at step 0. An observation
is recorded to memory when it scrolls out of the agent's "Recent observations"
window (`observation_history`, default 100), so the two sections never show the
same item; `memory_history` caps those older memories plus the seeded ones.

```yaml
sim:
  memory:
    built_in: window            # window | retrieval | summarizing
    class_path: null
    params: {}
```

| Built-in | Behavior | Params |
|----------|----------|--------|
| `window` (default) | Keep the last N memories, render the last `render_count`. Byte-identical to the pre-slot behavior. | `render_count` (10); store cap defaults to the agent's `memory_history` |
| `retrieval` | A recency window PLUS relevance recall: always render the last `window_count` memories verbatim, and prepend the `retrieved_count` OLDER memories most relevant to the current observation by deterministic lexical overlap (recency tiebreak) — replay-stable, no embedding API. `window_count: 0` recovers pure retrieval; `retrieved_count: 0` is a plain window. | `window_count` (40), `retrieved_count` (10) |
| `summarizing` | Three tiers: all rolling summaries, then the `retrieved_count` most relevant OLDER memories, then the recent `render_count` window. When memory exceeds `max_memories`, the oldest `chunk_size` are compressed into one summary via a model call. | `max_memories` (200), `chunk_size` (50), `max_summaries` (20), `render_count` (40), `retrieved_count` (10), `prompt`, `summary_max_tokens` (256) |

`summary_max_tokens` (default `256`) is the `max_tokens` passed to the
summarization call, i.e. the length budget for **one** rolling summary — raise it
when a `chunk_size` of dense observations is being compressed too aggressively,
lower it to cut summarization spend. Only `summarizing` reads it. Summaries are
capped at `max_summaries`, so the summary tier's contribution to every later
prompt is bounded by roughly `max_summaries * summary_max_tokens`. If the
summarization call fails, the policy falls back to truncating the chunk and warns
once, so a run never silently reinterprets itself as a `window` memory.

A custom policy is `class_path` to a `MemoryPolicy` subclass (an ordinary
[slot](#slots); `model` and `memory_history` are runtime kwargs: passed to a
policy that declares them, and refused in `params`).
Determinism:
`window`/`retrieval` are deterministic; `summarizing` is only as reproducible as
the model it calls (summarization runs at record/observe time, so its tokens are
counted under the caller's phase in [token usage](#llm): `action` inside a turn,
`other` for observes outside one — agent initialization,
`broadcast_observation`). Memory rides inside the agent's
checkpoint state, so it resumes without extra plumbing; `summarizing` persists
its summaries so a resumed run never re-summarizes. Applies to NativeAgent —
Concordia-compat agents manage memory through their own components.

### GM Components

```yaml
env:
  gm:
    components:
      next_acting:
        built_in: all_agents            # all_agents | fixed_order (activity models moved to sim.engine.participation)
      observe:
        built_in: timeline_every_turn   # app_observation | timeline_every_turn | episode_only | compose | none
        params:
          episode_observation_flows: [fixed_pre]
      resolve:
        built_in: tool_calling          # parsed_action | generic_action | tool_calling
      update:
        built_in: app_update            # app_update | social_recommendation | disabled | none
```

Each component role is a [slot](#slots): `class_path` swaps in your own
implementation, `params` are strict constructor arguments, and `params: null`
clears an inherited params block. An unknown `built_in` fails at build naming the
slot (`env.gm.components.<role>.built_in`, or `...<role>.instances.<name>` for a
multi-instance slot), and a `params` key that the runtime itself supplies to the
role (`backend`, `context`, `agent_names`, ...) is refused rather than silently
shadowing it. `fixed_order`'s `sequence` is an ordinary param (default: the GM
roster order).

`app_observation` forwards its `params` to the backend's `observe(...)` (e.g.
`limit` on `resource_market` / `virtual_space` / `messaging`) and checks them at
build against the keyword params that method declares, so a typo fails loudly;
a custom backend declares the observe params it reads in its `observe`
signature.

**Episode-only agents and flows.** An agent class that follows a pre-scripted,
episode-keyed plan declares `wants_episode_observation = True` (a class attribute
on `silisocs.agents.base_agent.Agent`, default `False`; `FixedAgent` declares it).
Every game master serves such an agent the bare `EPISODE: <n>` observation,
whatever observe component (built-in or custom) its flow is routed to — no config
needed. In addition, every observe component (built-in or a custom subclass of
`silisocs.environments.gm.components.observe.ObservationComponent`) takes
`episode_observation_flows` — a list of flow tags whose agents (of any class)
receive that observation instead of the component's own. The list is empty by
default: no flow is short-circuited by name. `episode_only` returns only that observation: to every agent routed
to it when the list is unset, or to the listed flows only (others get an empty
observation).

#### Component compatibility {#component-compatibility}

An empty component slot gets a backend-neutral built-in that uses only what every
backend has: `app_initialize`, `all_agents`, `default`, `app_observation`,
`generic_action` and `app_update` (the backend's own `initialize`, `observe` and
`update` hooks; a social backend's are its accounts and follow network and its
chronological timeline). The richer social built-ins — `initialize: social_media`,
`observe: timeline_every_turn`, `resolve: parsed_action`,
`update: social_recommendation` — are chosen explicitly.

The game master checks every component against its backend when it builds it (and
at a `swap_component` hot-swap), by reading the methods the component class runs:
each attribute they use on the game master's backend as the framework hands it over
(`self.backend.x`, `self._backend.x`, the constructor's `backend` / `context.backend`,
`gm_context.backend.x`, and local aliases or helper-method params holding one of
these; not any other object's `.backend`) must exist there, or the build fails with
a `TypeError` naming what is missing. A name a method reads through
`getattr(backend, "x", default)` or `hasattr(backend, "x")` is optional in that
method; a name the backend could create at run time (its class defines
`__getattr__` or assigns `self.x`) counts as present. With
several backends the check also picks the backend a component runs on (see
[Several backends](#several-backends)). A component may still declare the interface
it needs as `required_backend = SocialBackendApp` (any class); the check then also
requires the backend to be an instance of it. What the code does
not show — a name built at run time, a call inside a helper outside the class — is
not checked; with several backends, such a call on the set fails with an error naming
the backends to choose from.

### Social Setup and Participation

Graph fields are owned by the GM initialize component (environment layer).
Activity selection is owned by the sim-level participation policy
(`sim.engine.participation`): it filters which agents are in each step's roster
before any scheduling and before every GM's `next_acting` component runs
(effective acting = participation filter ∩ next_acting output).

```yaml
env:
  gm:
    components:
      initialize:
        params:
          graph:
            network_type: barabasi_albert
            barabasi_albert_m: 10
            base_followership_probability: 0.3
            fully_connected_targets:
              - news_account
sim:
  engine:
    participation:
      built_in: activity_probability  # all | activity_probability | activity_markov
      class_path: null                # or a custom ParticipationPolicy class
      params:
        active_probability: null      # global override; null = per-role rates below
        min_active_agents: 1          # top up a too-small draw (deterministic)
        activity_transition_rates:
          <role_name>:
            inactive_to_active: 0.3
            active_to_inactive: 0.3
```

Participation policies are pure functions of `(agent_names, step_index, seed)` —
stateless, so runs replay and resume identically with nothing to checkpoint.
`activity_markov` re-derives its per-agent activity chain from step 0 on each
call. A custom policy subclasses
`silisocs.simulation_engines.policies.participation.ParticipationPolicy` and is
referenced via `class_path`; declare a `sim_roles` constructor param to receive
the agent→role mapping. Set `built_in: all` (pass-through) for deterministic or
turn-based runs (e.g. `fixed_order` environments), where every agent should stay
in the roster.

The default is `all` (pass-through: every agent stays in the roster every step),
in **both** `sim/base.yaml` and the in-code `build_engine` fallback used when the
`participation` slot is absent entirely (e.g. a programmatic call). This is
deterministic, matches the pre-participation behavior, and keeps a bare `env=`
preset run (e.g. `env=resource_market`, whose roles are `farmer`/`miner`/… rather
than `user`) from being gated by rates that never matched it. Activity gating is
therefore **opt-in**: a scenario that wants probability filtering sets
`built_in: activity_probability` (with per-role `activity_transition_rates`
matching its own roles) in its `sim.yaml`, exactly as the bundled social
scenarios do.

`activity_transition_rates` are keyed by agent name or sim role, and **every agent
must match an entry** that declares `inactive_to_active` or `active_to_inactive`
(the missing one of the pair mirrors the declared one). An agent that matches
neither is a configuration error: the run fails at its first step with a message
naming the unmatched agents and roles, instead of throttling them on an invented
default. The ways out are all explicit — add rates for those agent names or sim
roles, set `active_probability` for one global rate (`activity_probability` only),
or use `built_in: all` so every agent acts every step.

**Each rate is named, never positional.** An entry is always a mapping —
`{inactive_to_active: 0.8, active_to_inactive: 0.1}` — so neither number's meaning
depends on its order; a bare pair (`user: [0.8, 0.1]`) or a scalar is rejected at
config validation, not at the first step. What each rate means depends on the
policy reading it:

| Policy | `inactive_to_active` | `active_to_inactive` |
|--------|----------------------|----------------------|
| `activity_probability` | **the per-step probability that this agent acts at all** (draws are independent per step) | **not read** — it only serves as the mirror value when `inactive_to_active` is omitted |
| `activity_markov` | probability an *inactive* agent switches to active this step | probability an *active* agent switches to inactive this step |

So under `activity_probability`, `{inactive_to_active: 0.8, active_to_inactive: 0.1}`
means "each agent acts with p = 0.8 every step" — the `0.1` is inert. Under
`activity_markov` the same entry means "bursty: quick to wake, slow to go quiet",
with a long-run active share of `0.8 / (0.8 + 0.1) ≈ 0.89`. The preflight estimate
Studio shows (`expected_active_share()`) uses exactly these definitions: the mean
`inactive_to_active` for `activity_probability`, and the mean
`inactive_to_active / (inactive_to_active + active_to_inactive)` for
`activity_markov`.

### Recommendation Updates (`update: social_recommendation`) {#recommendation-updates}

The `social_recommendation` update component recomputes each user's recommended
posts between steps. The packaged `env/twitter_like.yaml` sets it up like this:

```yaml
env:
  gm:
    components:
      update:
        built_in: social_recommendation
        params:
          default_recsys_type: null
          update_every_n_steps: 1
          lazy: true
          max_posts: 10
          user_context_recent_posts: 10
          include_like_trace: true
          like_trace_window: 10
          like_trace_weight: 0.5
          include_like_trace_in_context: false
```

| Param | Default (preset) | Meaning |
|---|---|---|
| `default_recsys_type` | `null` | Which recommender to **compute**. `twitter_like` supports `twitter` (sentence-transformer embeddings), `twitter_tfidf` (TF-IDF, no model download), and `twhin`; `reddit_like` supports `reddit` and `twhin`; an unsupported name fails at init. `null` means *no recommender is configured* — the component skips its update (a debug log line, nothing in `action_events.jsonl`), so feeds fall back to follower-based content. Supported types come from the backend (`supported_recsys_types()`); the like-trace options below are forwarded only when set, and a backend that does not take one (reddit_like, mastodon) fails at init. Swappable mid-run via the `set_recsys` intervention. |
| `update_every_n_steps` | `1` | Steps between recommendation refreshes. |
| `lazy` | `true` | Scope each refresh to agents that have acted since the last one, instead of the whole population. With `update_every_n_steps > 1` the scoped set accumulates across skipped steps, so nobody active is missed. Backends whose `update_recommendations` does not accept `active_agent_names` fall back to a full recompute. |
| `max_posts` | `10` | Maximum recommended posts stored per user per refresh. |
| `user_context_recent_posts` | `10` | How many of a user's own recent authored posts are folded into the textual user profile the recommender embeds (`0` = none). |
| `include_like_trace` | `true` | Use the user's recent **likes** as an additional ranking signal. |
| `like_trace_window` | `10` | How many recent liked posts form that trace. |
| `like_trace_weight` | `0.5` | Blend weight in `[0, 1]` between the like-trace similarity and the profile similarity (clamped). |
| `include_like_trace_in_context` | `false` | Whether the liked posts' text is also appended to the textual user context (as opposed to only being used as a similarity signal). |

The last five are forwarded verbatim to the backend's `init_recsys(...)`, so they
configure the recommender itself; `update_every_n_steps` / `lazy` / `max_posts`
govern the refresh cadence. `recsys_type`, `update_every_n_steps`, `lazy`, and
`max_posts` are `runtime_tunable`, so a `set_component_params` intervention can
retune them mid-run. A refresh that raises is **counted**, not fatal: the run
continues on the previous recommendation rows and the failure surfaces as a
run-health counter.

### Timeline Observation

```yaml
env:
  gm:
    components:
      observe:
        built_in: timeline_every_turn
        params:
          timeline_mode: hybrid_recsys_follower   # packaged twitter_like default
          recsys_type: null
          timeline_posts: 10
          timeline_config:
            recsys_ratio: 0.6
            follower_ratio: 0.4
```

| Mode | Backends | Description |
|----------|-----------|-------------|
| `follower_chronological` | All | Recent posts from followed users, no algorithm |
| `pure_recsys` | Twitter, Reddit | Algorithm-selected posts only |
| `hybrid_recsys_follower` | Twitter, Reddit | Blend of recommendations + followed posts |
| `curated_global` | Twitter only | Trending posts + personalized recommendations |

Valid modes come from the backend (`supported_timeline_modes()`): an unknown
`timeline_mode` fails when the component is built, and a `set_component_params`
retune to one fails before step 0. Mastodon declares none (it always serves the
server's chronological feed), so its mode is not checked.

| Param | Default (preset) | Meaning |
|---|---|---|
| `recsys_type` | `null` | Which recommender's rows an agent **sees**. Distinct from the update component's `default_recsys_type`, which controls what is *computed* — a run that computes several can show one. `null` falls back to the backend's default. The `set_recsys` intervention swaps both. |
| `timeline_posts` | `10` | How many posts one observation shows (the `limit` passed to `get_timeline_mode`). |
| `timeline_config` | `{recsys_ratio: 0.6, follower_ratio: 0.4}` | Free-form mode-specific settings, splatted as keyword arguments into the backend's timeline builder. Under `hybrid_recsys_follower` the two ratios size the two sub-feeds (`limit * ratio`, at least 1 each); recommended posts come first, the follower feed is appended, duplicates are dropped by post id, and the result is truncated to `timeline_posts` — so the ratios are a priority split, not an exact quota. Modes that take no extra settings ignore it. |

#### Exposure logging

The timeline observe component records what each agent SAW — the post ids +
per-post `source` (`follower` / `recsys:<type>`) shown each turn — to
`exposure_events.jsonl` (mirroring `action_events.jsonl`, per-GM directories and
all). Exposure→action is the unit of analysis for recommender/platform studies;
`silisocs.evaluations.exposure.exposure_action_join(run_dir)` computes per-agent
engagement of shown posts (an action counts only at or after the step its post
was first shown to that agent). On by default; disable with:

```yaml
env: {gm: {components: {observe: {params: {log_exposures: false}}}}}
```

It logs ids/source only (not content — recoverable by id), so the payload stays
small, and it no-ops for backends without a SQLite timeline (e.g. Mastodon).

---

## Evals Config (`eval/base.yaml`)

The packaged `src/silisocs/conf/eval/base.yaml` in full:

```yaml
# @package eval

probes:
  schedule:
    built_in: step_schedule
    class_path: null
    params: {}
  # deployment also accepts sampling caps applied AFTER the include/exclude
  # filters (seed-derived per (seed, step, agent), replay/resume stable):
  #   deployment:
  #     sample_k: 50          # probe at most 50 filtered agents per due step
  #     sample_fraction: 0.1  # or a fraction (ceil), in (0, 1]; not both
  # Unset (the default) probes every filtered agent.
```

So out of the box a run declares only the probe **schedule** slot and no probes:
`eval.probes.deployment` and `eval.probes.probes` are supplied by the scenario
(its flat `conf/eval.yaml`) or by CLI overrides. See [Probes](#probes) below.

!!! note "`eval`, `evaluations:`, and `silisocs.evaluations` are three different things"

    | Name | What it is | Where it lives |
    |------|-----------|----------------|
    | the `eval` **config group** (`eval.probes.*`) | *in-run* measurement: probes the engine fires at loop boundaries during a simulation, writing `probe_events.jsonl` | `src/silisocs/conf/eval/base.yaml`, a scenario's `conf/eval.yaml`, or `eval.probes.*` overrides |
    | the `evaluations:` **study key** | *post-run* analysis: evaluator specs a study runs over finished run directories, writing study metrics | `study.yaml` (see [study_schema.md](study_schema.md)) — never a scenario config |
    | the `silisocs.evaluations` **Python package** | the code implementing both of the above, plus the `load_run`/`load_study` artifact loaders | `src/silisocs/evaluations/` |

    A scenario config has no `evaluations:` key, and a study's `evaluations:`
    list is not merged into the `eval` group. If you want a scenario to measure
    something *while it runs*, you want `eval.probes`; if you want to score runs
    *after* they finish, you want a study's `evaluations:`.

### Probes

**Probes live at `eval.probes` — never at the config root.** In a scenario that
means the flat `conf/eval.yaml`, whose top-level keys are merged under `eval`, so
the file's `probes:` key becomes `eval.probes`. Writing a `probes:` block into
`conf/world/default.yaml` does **not** work: that file carries
`# @package _global_`, so the block lands at the config *root*, where nothing
reads it. That used to produce a run that completed normally and emitted zero
probe events; it now **fails at build**:

```text
Config error: a root-level `probes:` block is not read by anything.
Probes are configured at `eval.probes`, never at the config root.
```

The error shows the flat-`conf/eval.yaml` shape to move the block into. The
snippet below is written as that file:

```yaml
# <scenario>/conf/eval.yaml   (no @package directive — merged under `eval`)
probes:
  probe_lib_module: null   # Optional custom probe type module

  deployment:
    enabled: true
    start_step: 1
    every_n_steps: 1
    include_agents: []   # Empty = all agents
    exclude_agents: []
    include_classes: []  # Filter by persona class / sim role
    exclude_classes: []
    include_flows: []    # Filter by flow tag; empty = all flows
    exclude_flows: []
    sample_k: null       # After the filters: probe at most K agents per due step
    sample_fraction: null  # ...or ceil(fraction * filtered), in (0, 1]; not both

  probes:
    favorability:
      probe_name: favorability
      probe_type: NumericRatingProbe
      probe_data:
        name: Favorability
        question: "Return a single rating from {lo} to {hi}."
        lo: 1
        hi: 10
      deployment:          # optional per-probe overrides (see below)
        every_n_steps: 5   # this probe runs every 5th step...
        at: run_end        # ...plus a final measurement after the run
```

The `deployment:` block under `probes.deployment` is the **global** default. Any
probe entry may carry its own `deployment:` block that **overrides the global
per field** (unset fields fall back to the global value — the same overlay as a
per-class model override falling back to `sim.llm`). This lets one study mix, for
example, an expensive belief probe every 5 steps on a 10% sample with a cheap
sentiment probe every step — impossible with a single shared schedule. Every
block (global and per-probe) is validated for unknown keys, `every_n_steps >= 1`,
mutually-exclusive `sample_k`/`sample_fraction`, and a valid `at`; a per-probe
error names the probe. `hold_last_response` is read from the **global** block
only; the rows it carries forward are tagged `probe_mode: carry_forward_imputed`
and counted by the probe evaluators as `responses_imputed`, apart from observed
responses. Probes that share a resolved target set on a given step are still batched
into **one** questionnaire LLM call per agent, so per-probe schedules don't cost
extra calls.

**Loop anchors (`at`).** A deployment block's `at` chooses *when in the loop* its
probes fire: `pre_step` (default — before a step runs, measuring the
pre-intervention world), `post_step` (after a step, measuring what it produced),
or `run_end` (once after the whole run — the terminal measurement of the final
world, which `pre_step` never reaches). `run_end` is one-shot: it ignores
`start_step`/`every_n_steps` **and** the engine-level `probes.schedule` cadence
(`fixed_interval` etc.), which gate only the per-step anchors — so disable a
`run_end` probe via its own `deployment.enabled: false`, not the schedule. Every
probe row in `probe_events.jsonl` records its `anchor`, so `post_step` at step *N*
and `pre_step` at step *N+1* (the same world state) stay distinguishable in
analysis. `run_end` rows are logged with `anchor=run_end` at the last executed step
but are not folded into the per-episode `sim_metrics` probe telemetry (there is no
episode to attach to); it also does not re-fire on a resume of an already-complete
run (the loop body never re-executes).

Deployment filters select which agents receive probes and are applied as a
sequential `AND`: `include_classes` → `exclude_classes` → `include_agents` →
`exclude_agents` → `include_flows` → `exclude_flows`. `include_flows`/
`exclude_flows` target by flow tag: e.g. `include_flows: [treatment]` deploys
probes only to agents whose materialized flow is `treatment`, ideal for measuring
a treatment cohort. Flow tags come from the same source as scheduling
(`persona_pipeline.classes.<class>.flow_tag` + `sim.engine.step.params.agent_to_flow`)
and are resolved from the game master's authoritative `agent_flow_tags`, so they
apply uniformly to native and fixed agents. Empty/omitted flow lists preserve
current behavior (deploy to all selected agents).

`sample_k` / `sample_fraction` cap how many of the *filtered* agents are probed
each due step (mutually exclusive; unset probes them all). Selection is a
deterministic hash ranking per `(seed, step, agent)` — independent of roster
order and stable across replay/resume — so each due step probes a fresh but
reproducible subset. Use this to keep probe cost bounded as populations grow
(e.g. `sample_k: 100` at 10k agents). Two probes that each set their own
`sample_k` draw **independent** subsets (the ranking is additionally keyed by the
probe name); probes sharing the global cap draw the same subset.

#### Probe schedule (`eval.probes.schedule`) {#probe-schedule}

`eval.probes.schedule` is an ordinary [slot](#slots) holding an **engine-level
coarse gate** in front of the deployment rules above. It answers one question per
step — "run the probe phase at all?" — *before* the deployment block's
`enabled` / `start_step` / `every_n_steps` / filters are consulted. It is the only
part of probe configuration that lives in the packaged `eval/base.yaml`.

```yaml
eval:
  probes:
    schedule:
      built_in: step_schedule   # step_schedule | fixed_interval | disabled
      class_path: null
      params: {}
```

| Built-in | Params | Behavior |
|---|---|---|
| `step_schedule` (default) | *(none)* | Always run the probe phase; the deployment rules alone decide cadence. Byte-identical to having no gate. |
| `fixed_interval` | `start_step` (`0`), `every_n_steps` (`1`) | Run the phase only when `step >= start_step` and `(step - start_step) % max(1, every_n_steps) == 0`. An engine-level cadence that applies to *every* probe at once, on top of each probe's own deployment schedule. |
| `disabled` | *(none)* | Never run the per-step probe phase. |

The gate applies to the per-step anchors (`pre_step`, `post_step`) only:
`run_end` is a one-shot terminal measurement with no step cadence and bypasses it
(disable a `run_end` probe with its own `deployment.enabled: false`). Because both
the gate and the deployment block must agree, the effective cadence is their
intersection — a probe with `every_n_steps: 1` under a `fixed_interval` gate of
`every_n_steps: 5` fires every 5 steps.

`class_path` accepts any object implementing
`should_run_probe_phase(*, step, orchestrator) -> bool`
(`silisocs.simulation_engines.runtime_base.ProbeSchedulePolicy`); its `params` are
strict constructor arguments like any other slot. Note that per the rule in
[When a CLI override needs `++`](#cli-override-plus-plus), `params` keys need
the `++` prefix from the CLI (`++eval.probes.schedule.params.every_n_steps=5`).

---

## Action Prompt Configuration

### Prompt Additions

| Flag | Default | Effect |
|------|---------|--------|
| `sim.prompt_additions.action_count_guidance` | `true` | Add `[ActNum]` marker and action count guidance |

### The `action_prompt` component's `output_style`

Every packaged `env/*.yaml` configures its GM's `action_prompt` component with two
params:

```yaml
env:
  gm:
    components:
      action_prompt:
        built_in: default
        params:
          action_prompt: |
            You are operating on a Twitter-like social backend.
            ...
            [OUTPUT STYLE]
          output_style: |
            ## OUTPUT FORMAT
            Answer: {name}
            ...
```

- `action_prompt` is the world-facing instruction text. `{name}` is substituted
  with the acting agent's name.
- `output_style` is the **response-format** half, kept separate so it can be
  dropped whole. The compiler splits `action_prompt` at the literal
  `[OUTPUT STYLE]` marker: everything before it is the prompt head, and anything
  after it is a *fallback* style used only when `output_style` is unset. The
  chosen style is then appended at the end of the compiled prompt, after the
  `[ActNum]` action-count guidance, re-prefixed with the marker.
- Under `sim.tool_calling.mode: single | multi` the output-style section is
  **dropped entirely** — the tool schemas define the response format, and
  free-text formatting instructions would only conflict with them. This is why the
  packaged presets can ship both a rich `output_style` and a `tool_calling`
  resolve component: the style text only appears in the non-tool-calling modes.
- The whole compilation applies to `sim.action_mode: custom`. Under `generic`
  these params are unused: the prompt is generated from the backend's action
  catalog (headed by `app_description`) instead.
- `agent_prompt_templates` and `flow_prompt_templates` optionally replace the
  compiled template for one named agent or flow. Agent entries take precedence
  over flow entries, then the compiled base prompt is the fallback. Values are
  complete templates (including any response-format guidance they require), and
  support the same `{name}` substitution. These maps provide scoped behavior
  without requiring separate action-prompt component classes.

### How Action Prompts Are Constructed

1. **Runner startup**: `runtime.construction.prompts.build_action_prompt()` compiles the base prompt from the world config or backend action catalog (`action_mode: custom` vs `generic`)
2. **GM (`GameMaster.action_prompt`)**: returns a typed `ActionSpec` and includes tool schemas in `extra_args` when `tool_calling.mode != none`
3. **Agent**: calls the LLM in tool-calling or free-text mode from typed `ActionSpec.output_type` and `extra_args`

Tool-calling output style is automatically stripped from the base prompt when
`sim.tool_calling.mode` is not `none`.

---

## Engine Turn Policies

| Policy | Option | Behavior |
|--------|--------|----------|
| Single action | `single_action` | Each agent acts once per episode |
| Fixed count | `fixed_count` | Each agent gets N action turns per episode |
| Open-ended | `open_ended` | Agent acts until outputting a done token |

`open_ended` ends the turn when the resolve component reports the action was the
finish signal (`ResolveReport.finished`; every built-in resolve reports it) or the
agent emitted the policy's own `finished_action_signal`. A custom resolve that
returns a plain string reports nothing, and the policy falls back to scanning the
emitted action and the resolved text for a finish token.

A turn policy that ends a turn on the agent's `FINISHED` control action declares
the class attribute `uses_finish_action = True` (`open_ended` does). Any GM such a
policy can drive — as the global policy, a `gm_turn_policies`/`flow_turn_policies`
entry, or a `set_turn_policy` intervention — keeps `FINISHED` in its catalog: it is
added to an `enabled_actions` allow-list, and naming it in `excluded_actions` is an
error. A custom `class_path` policy without the attribute counts as `False`.

```yaml
sim:
  engine:
    step:
      built_in: base
      params:
        flow_order: [fixed_pre, default]
        agent_to_flow: {}
    turn_policy:
      built_in: fixed_count
      params:
        count: 3
        observe_before_act: first   # first | always | never
        count_committed: false      # true = count only committed actions
        max_attempts: 0             # 0 -> 2*count (only used when count_committed)
```

Loop, step, and turn policies are [slots](#slots). An unknown name fails naming
the slot's config path (e.g. `sim.engine.step.params.flow_turn_policies['x'].built_in`).
Runtime-injected constructor arguments (`sim_roles` for a participation policy)
reach only a class that declares them and cannot be set in `params`.
A custom turn policy's or step strategy's `run(...)` may omit the `verbose`
keyword: the engine passes it only where the method declares it (it is ignored
below the loop, and `engine.run_agent_step(...)` takes it as optional).
`observe_before_act` controls whether repeated-action policies refresh the GM
observation only before the first action, before every action, or never.
Omit it to preserve the default `first` behavior. A harness agent's actions are the
tool calls it makes inside its one turn, so under `always` each tool result it gets
is followed by its current observation (what other agents did meanwhile included).
The `autonomous` step strategy takes the same param (`sim.engine.step.params`), with
each act as a turn.

`fixed_count` counts EMITTED actions by default: every action an agent produces
consumes from `count`, whether or not it committed a backend change. Set
`count_committed: true` to count only actions that COMMITTED (validated and
executed) — a tool call that fails resolve (bad arguments, unknown action,
execution error, or a flow-filtered action) no longer burns the budget, so the
agent still gets `count` real actions. In that mode `max_attempts` bounds the retry
loop (default `2 * count`) so an agent that keeps emitting invalid actions cannot
loop forever. The commit signal comes from the resolve component; a resolver that
cannot report per-call outcomes falls back to emitted counting. Idempotent no-ops
(re-liking, re-voting) count as committed — "committed" means the action was
accepted and executed, distinguishing it from a rejected or failed emission.

Flow scheduling (requires `engine.step.built_in: flow`):

```yaml
sim:
  engine:
    step:
      built_in: flow
      params:
        flow_order: [fixed_pre, default]
        agent_to_flow: {}
        # Optional per-flow turn policy overrides; each value is a turn-policy
        # slot. Flows not listed here use the global sim.engine.turn_policy.
        flow_turn_policies:
          fixed_pre:
            built_in: single_action
          default:
            built_in: open_ended
            params: {max_actions: 3}
    turn_policy:                 # global default; applies to unlisted flows
      built_in: single_action
```

`sim.engine.turn_policy` is the global default applied to every agent. With
`flow` or `multi_gm` scheduling you may additionally override the policy per
flow via `sim.engine.step.params.flow_turn_policies`, keyed by flow tag, each
value a turn-policy [slot](#slots). Flows absent from the map fall
back to the global policy, so omitting the key reproduces current behavior
exactly. Per-flow overrides are ignored under `base`/`sequential` scheduling
(which do not group agents by flow). For a multi-GM flow chain the same per-flow
policy applies at every GM hop. Hop scheduling itself follows the chosen
`multi_gm*` step strategy — under the default `multi_gm` (concurrent), a flow's
next hop starts as soon as its own previous hop resolves, serializing only when
two flows touch the same GM; select `multi_gm_serial` or `multi_gm_staged` via
`sim.engine.step.built_in` for the other traversal modes (see
[Advanced: Multi-GM Orchestration](#advanced-multi-gm-orchestration)).

You may also override the turn policy per GM via
`sim.engine.step.params.gm_turn_policies`, a `{gm_name: turn_policy_slot}` map.
This lets a GM/backend
set its own per-step action cadence — e.g. `single_action` in a "world" GM but
`open_ended` in a social GM, or a different cadence at each hop of a multi-GM
flow chain. The per-GM key disambiguates hops that share one flow, which
`flow_turn_policies` cannot (it is keyed by flow, so the same per-flow policy
applies at every GM hop). The policy for a batch is resolved by most-specific
wins: per-flow (`flow_turn_policies[flow]`) > per-GM
(`gm_turn_policies[gm_name]`) > global (`sim.engine.turn_policy`). Unset (an
empty map) means the global turn policy applies everywhere, unchanged. Unlike
`flow_turn_policies` (which only takes effect under `flow`/`multi_gm`
scheduling, and fails at build under `base`/`sequential`, where it would be
ignored), `gm_turn_policies` applies under any step mode because it is
resolved per batch by GM name.

A sibling key, `sim.engine.step.params.gm_concurrency_caps`
(a `{gm_name: int}` map), caps how many of *that* GM's agent turns run
concurrently via a per-GM semaphore. It is orthogonal to `gm_turn_policies`:
the turn policy controls how *many* actions a single turn takes, while the cap
controls how many turns run *at once*. The global `sim.max_concurrent_actions`
remains the overall ceiling and the default for every GM, so the effective per-GM
limit is `min(cap, sim.max_concurrent_actions)`; an empty map means the global
cap governs everything (unchanged). This lets you throttle a rate-limited backend
(e.g. a live Mastodon server) below the global limit while other GMs keep running
concurrently. Like `gm_turn_policies`, it applies under any step mode.

Keep a cap well below `sim.max_concurrent_actions`: a capped GM's turns block on
its permit *while holding a worker thread*, so a heavily-capped GM with many
queued turns can occupy up to `worker_limit` threads waiting on its own permits
and starve other GMs of throughput (a slowdown, not a deadlock).

Sequential scheduling:

```yaml
sim:
  engine:
    step:
      built_in: sequential
```

`sequential` uses the same GM actor selection as `base`, but executes each
selected agent in its own batch so turns are strictly ordered.

### Autonomous episodes

```yaml
sim:
  engine:
    step:
      built_in: autonomous
      params:
        actions_per_agent: 5         # committed actions per agent per episode (null = unbounded)
        actions_per_episode: null    # a budget the whole world shares (null = none)
        episode_seconds: null        # wall-clock cap on an episode (null = none)
        max_acts_per_agent: null     # act() calls per agent per episode; default 4 x the budget
        flow_actions_per_agent: {}   # per-flow override of actions_per_agent (null = unbounded)
        budget_notice: true          # tell each agent its remaining budget before every act
```

Every other step strategy runs an episode as one scheduled turn per agent, with the
turn policy deciding how many actions a turn takes. `autonomous` drops the lockstep:
every active agent is launched at once and runs its own observe → act → observe loop
at its own pace, with no barrier between agents, until the episode's end condition
stops it. An episode ends when **every** agent has stopped, and the loop then does
what it does at every episode boundary — probes, interventions, the checkpoint, the
interactive gate — on a quiescent world. The knobs set the level of control:

- **Full autonomy.** One big episode: `num_steps: 1` with a large `actions_per_agent`
  or an `episode_seconds` deadline. Agents interact freely, and the run pauses once,
  at the end.
- **Checkpointed autonomy.** Small budgets and many steps: agents free-run between
  pauses, each pause is a checkpoint (and a probe anchor, and an intervention
  boundary), and a resumed or branched run picks up from exactly that pause.
- **Holding agents.** The participation filter still applies per episode, so
  `ban_agents` at one step and `unban_agents` at a later one hold those agents through
  the episodes in between while the rest run on. Likewise `flow_actions_per_agent`
  budgets one role tightly and leaves another unbounded (`null`).

Budget semantics: `actions_per_agent` and `actions_per_episode` count **committed**
actions (reads and the `FINISHED` control action do not count; a world budget is
first come, first served). For harness agents the budget is exact: the engine binds
it onto each turn's Tool Bridge, which reserves one action per committed call and
answers a call past the budget with a message telling the agent to end its turn
(logged in `harness_events.jsonl` as `tool_failed` / `budget-exhausted`, not counted as
a `harness_tool_failures` failure). A native agent is told its remaining budget as an
observation before each action and is stopped between actions; a multi-action
tool-calling turn may overshoot by what it emitted in that one call. An agent that
emits nothing (`SKIP`) or `FINISHED` rests until the next episode (`FINISHED` stays in
the catalog, as under `open_ended`). `max_acts_per_agent` caps the `act()` calls an
agent gets per episode whatever it commits, so an agent that keeps emitting invalid
actions cannot spin; when no action budget is set it defaults to 100. At least one of
the four end conditions must be set. `actions_per_episode` with `episode_seconds` is a
soft deadline: an action in flight completes.

What is **not** consulted: `sim.engine.turn_policy`, `gm_turn_policies`,
`flow_turn_policies` and a `set_turn_policy` intervention — the agent loop is the
turn. `max_concurrent_actions` and `gm_concurrency_caps` still bound how many agents
run at once, and a failing agent is isolated and counted like any failed turn.
`autonomous` runs on one game master; it does not route flow chains.

Tracking: every action lands in `action_events.jsonl` and every harness call in
`harness_events.jsonl`, stamped with the episode. Each episode's `action_phase` in
`sim_metrics.json` carries an `autonomous` block — `acts`, `committed`,
`acts_by_agent`, `ended` (why each agent stopped: `budget`, `deadline`, `rested`,
`act_cap`, `failed`) and `elapsed_s` — and `run_events.jsonl` gets an
`autonomous_episode` row per episode for live observers.

---

<a id="checkpointing"></a>

## Checkpoint Restore

```bash
uv run silisocs \
  --config-path scenarios/my_world/conf \
  num_steps=200 \
  sim.checkpoint.every_n_steps=10 \
  sim.checkpoint.source_run=outputs/my_world/run1 \
  sim.checkpoint.restore.built_in=social_action_event_replay
```

Checkpoints are written to `.../outputs/.../checkpoints/step_<N>_checkpoint.json`.
Restore selects `sim.checkpoint.source_step` when set and otherwise selects the
latest checkpoint in the source run, initializes the runtime
object scaffolding, and then applies checkpointed agent, game-master, component,
and backend state. Built-in local backends restore their world state directly
from the checkpoint. `sim.checkpoint.restore` is still required for source runs
that need a restore strategy, such as older social runs that must rebuild backend
state from `action_events.jsonl`.
Checkpoint runtime metadata records artifact ownership for every Game Master
rather than relying on one representative GM for the whole run. A resumed game
master restored from its own snapshot is not re-initialized (its setup would log
phantom episode-0 rows); game masters rebuilt by a restore strategy are.
Runs write checkpoint schema v8 and restore v7 and v8. A v7 checkpoint stored the
Python RNG state as a pickle, which is never unpickled: its RNG restore is skipped
with a warning, so `random`-module draws after the resume differ from the original
run (seed-derived policies are unaffected). Checkpoints mask credential-named params
(an agent's `model.api_key`, …): an object the checkpoint adds that the current
config does not declare is rebuilt with the *current* run's model assignment, never
from its saved params' credentials.

### Fresh start vs resume

Every run makes one fresh-start-vs-resume decision before it writes anything:

- **Fresh start** (no checkpoint to resume, `auto_resume: false`, or a branch
  child): the output directory must not already hold a run's *data* (checkpoints,
  event logs, `prompts_and_responses.jsonl`, or a backend database). Otherwise the
  run fails with a clear error instead of appending to the old run's event logs and
  database; use a new `output_dir`, or delete the old run. A directory holding only
  an earlier attempt's config/manifest (it failed before writing data) is reused,
  so retrying a failed run in place works.
- **Auto-resume** (the output directory has checkpoints): the config must match the
  one those checkpoints were written under (its `effective_config.yaml`), except for
  `num_steps`, `output_dir`, `sim.checkpoint.*`, and `sim.engine.control.*`, and
  interpolated values (compared through what they reference) — so extending a run or
  continuing a Studio run from the CLI works, but changing, say, the seed fails
  naming the changed keys. Keys the old config lacks (new defaults from an upgrade)
  only warn. Continue deliberately under a new config with `sim.checkpoint.source_run`.
  A resume whose checkpoint already covers `num_steps` fails: there is nothing to run.
  Relaunching a run that already finished (`status: success`) with the same
  `num_steps` also fails: its last checkpoint may predate its last episodes, and
  resuming would re-run that tail and overwrite a finished result. Raise `num_steps`
  to extend it, or use a new `output_dir`.
- **In-place resume from checkpoint N** (auto-resume, or `source_run` pointing at the
  run itself — a deliberate rewind): once the checkpoint is restored, the abandoned
  timeline leaves the working files — checkpoints later than N, and event-log rows
  for episodes `>= N` (`action`/`exposure`/`probe`/`harness` events and
  `prompts_and_responses.jsonl`, plus the old `run_end` probe rows; rows with no
  episode, such as harness-proxy prompt rows, stay); on a rewind (later checkpoints
  exist) also the live interventions applied at steps `>= N`, which therefore do
  not fire again. **Nothing is deleted:** what is removed is moved to
  `<output>/abandoned_timelines/step_<N>_<UTC time>/` at the same run-relative
  paths, one folder per resume that removes something (a `timeline_archived` run
  event names it); a resume that removes nothing writes no folder. The resumed segment continues
  `sim_metrics.json`: health counters accumulate, earlier episodes stay, and earlier
  segments' token usage is kept under `meta.llm_usage_previous_segments`.

### Independent branches

A branch is a new run restored from an explicit parent checkpoint. It writes to
its own output directory, never writes into the parent's run directory, and
records its parent, checkpoint, branch group, mode, continuation seed, and
declared override keys in `run_manifest.json` (`lineage`). `exact` restores the
checkpoint RNG state; `resample` preserves simulation state but reseeds future
Python-random decisions and seed-derived policies (participation draws, routers,
probes). Provider-side LLM sampling seeds are unchanged by `resample`.

Branching is capability-based. A backend must opt in with
`supports_checkpoint_branching = True`, meaning its authoritative checkpoint
state creates an independent world and never reconnects to shared external
state. Custom local backends can opt in without a core registration change. The
capability is checked both when a branch is planned and inside the child run,
and the child additionally requires any backend `db_path` to resolve inside its
own output directory (an absolute `params.db_path` would share one database
between parent and siblings).

Branch overrides are ordinary Hydra configuration changes; the planner does not
maintain a feature-by-feature allowlist. Only launcher-owned fields (`output_dir`,
the trajectory seed, checkpoint ancestry/lineage, Hydra output, and run control)
are reserved, including any ancestor of them (`sim.checkpoint={...}`, `sim=...`).
The child must run at least one step (`num_steps` greater than the checkpoint
step). After composition, the child is checked before any state is restored:

- **Runtime contracts**: agent/GM roster, backend type and implementation class,
  GM routing identity, and stateful component compatibility must still match
  (object `class_path`/`compat` identity is enforced by restore itself).
  Parameters may change on an existing component, including a stateful one,
  because its checkpoint state is restored into the newly configured instance. A
  component class may be added, removed, or replaced only when the affected old
  and new components are stateless.
- **Config drift**: the child's `effective_config.yaml` must equal the parent's
  except for launcher-owned paths (`output_dir`, `sim.checkpoint.*`,
  `sim.engine.control.*`, and `seed` for `resample`) and the keys listed in
  `sim.checkpoint.branch.override_keys` (Studio fills it from the branch's
  overrides). Values that are interpolations are derived and skipped. A scenario
  file edited since the parent ran therefore fails the branch loudly instead of
  silently changing an `exact` continuation.
- **Intervention history**: interventions with `at_step` before the checkpoint
  already fired in the parent, so they must be unchanged; new interventions must
  be scheduled at or after the checkpoint step. Persistent ones are then replayed
  on resume exactly as for an ordinary resume.

Models, prompts, policies, future interventions, evaluation, and custom
configuration need no branching-specific code. Configuration that originally
initialized checkpoint-owned state does not rewrite history: the saved state
remains authoritative. Advanced roster changes, backend type changes, and state
migrations still require explicit future contracts.

A branch restores from `source_run` on every launch, so re-running a failed
child must use a fresh output directory.

### Backend checkpoint capability

A backend supports either (or both) of two restore paths (see
`src/silisocs/environments/backends/base.py`):

- `provides_checkpoint_state` (class flag): the backend round-trips authoritative
  state via `get_state`/`set_state`, so restore is a direct snapshot apply through
  the default checkpoint loader. **True for every shipped backend.** Setting it
  while inheriting either of `BackendApp`'s no-op state methods is rejected when
  the backend is built — the flag would otherwise assert an authority the methods
  do not deliver, and restore would quietly apply nothing.
- Action-event replay — a restore *mechanism* owned by the `sim.checkpoint.restore`
  strategy, **not** a backend method. The built-in `social_action_event_replay`
  strategy asks each backend for its event→action mapper: the class's
  `replay_mapper` ClassVar (inherited by subclasses), or one registered for its
  `backend_type` with `register_replay_mapper` (a registration wins). A backend
  "supports replay" exactly when it has one; any backend routed to replay without
  one fails loudly. `twitter_like` declares `microblog_event_to_replay_action`
  (`environments/backends/twitter_like/replay.py`); `reddit_like` has none (no
  valid microblog mapping) and relies on its snapshot instead.

Every shipped backend self-restores via `set_state`. The SQL backends snapshot
their database; **`mastodon`** can't snapshot its external live server, so its
checkpoint state *is* its action history: `get_state` embeds the logged actions
and `set_state` rebuilds the server by re-running them through a private mapper (as
their original users, in order). It therefore restores through the same default
`set_state` path, no special strategy required:

- **Server reset**: the server must be wiped first (`reset_server_on_setup=true`),
  otherwise replay duplicates the original run's content. Replay logs a warning
  when reset is not configured.
- **Toot-id remapping**: re-creating a post yields a *new* server toot id, so
  `like`/`boost`/`reply` events are remapped from their logged (pre-resume) id to
  the new one; an unmapped reference is skipped.
- **Caveat**: replay re-posts to the live server and reproduces a *similar*, not
  byte-identical, state (timestamps, ordering, federation differ). Set
  `perform_operations=true` for the actions to actually reach the server.

A **custom** non-snapshot backend (`provides_checkpoint_state=False`) can either
do the same (implement `get_state`/`set_state`) or declare a `replay_mapper` (or
call `register_replay_mapper(backend_type, mapper)` before the resume runs) to let
the built-in strategy replay its logged events. A backend that supports neither fails
loudly; supply a custom restore strategy:

```yaml
sim:
  checkpoint:
    restore:
      class_path: my_pkg.MyRestore   # subclass of CheckpointRestoreStrategy
      params: {}
```

This is an ordinary [slot](#slots); the class must subclass
`silisocs.runtime.checkpointing.restore.CheckpointRestoreStrategy` and implement
`restore(self, context: RestoreContext) -> None`. The frozen `RestoreContext`
(`silisocs.runtime.checkpointing.RestoreContext`) carries `game_masters`,
`checkpoint_step`, `authoritative_gm_names` (GMs this call must not rebuild),
`action_events_files`, `flow_chains`, and `run_dir` (the source run);
`context.replay_game_masters()` returns the GMs this call reconstructs. The
older keyword signature (`restore(self, *, game_masters, action_events_files,
checkpoint_step, ...)`) is refused when the class is defined, with a message
naming the replacement.

### Restore robustness

- **Replay sees the history it had**: before the built-in replay strategy
  re-executes a game master's logged actions, that game master's committed events
  are rewound to the rows replay does not rebuild, and `current_episode()` reports
  each replayed action's original episode, so a backend rule that reads its own
  history ("one vote per episode") accepts exactly what it accepted the first
  time. The checkpointed record is put back afterwards. A logged action the
  backend refuses during replay fails the resume (`Replaying '<label>' by
  '<agent>' (episode N) was rejected: ...`) instead of leaving state behind.
- **Identity reconciliation**: restoring a checkpoint object onto a runtime
  object of a different `class_path`/`compat` is rejected, and an object that
  saved non-empty state but only inherits the no-op `set_state()` raises rather
  than silently dropping that state. Objects present in the runtime but absent
  from the checkpoint are left freshly initialized and logged as a warning.
- **Recsys self-heal**: after restore the in-memory recsys engine is rebuilt
  empty; the recommendation-update component reconciles configured types against
  the backend's live `recsys_active_types()` and lazily re-initializes them on
  the first post-resume update, so algorithmic feeds resume automatically.
- **Flow scheduling**: the agent->flow tag assignment is re-materialized from the
  resume-time config (not the checkpoint); a divergence from the checkpointed
  agent->flow fingerprint is logged as a warning, since it can mis-route replay.
  The flow->GM routing topology (flow chains) is engine config, re-materialized
  from config and not part of the GM checkpoint at all.

### Multi-GM layout

When more than one Game Master is configured, each GM's backend database and
`action_events.jsonl` are isolated under a per-GM subdirectory
(`<output>/<gm_name>/...`) so same-type GMs cannot clobber one another on
checkpoint restore. Single-GM runs keep the flat layout. Two GMs that would
resolve to the same backend database path are rejected at build time.

**Per-GM restore**: the authoritative-vs-replay decision is made per game
master, not all-or-nothing: each GM that carries a backend snapshot restores from
it directly, and only the remaining (non-authoritative, e.g. Mastodon) GMs are
handed to the restore strategy. A mixed run (e.g. a `twitter_like` GM and a
`mastodon` GM) restores the snapshot GM from disk while replaying the Mastodon GM.

For multi-GM replay, restore discovers **every** per-GM `action_events.jsonl`
(the same flat-or-per-GM lookup eval uses), so multi-GM resumes locate their
logs. Each event is routed back to the GM that logged it (its `gm_name`) and
mapped to a backend action by that GM's own backend; events owned by an
already-restored (snapshot) GM are skipped.

**Per-GM restore override**: a GM may override the global `sim.checkpoint.restore`
with its own strategy (same schema), for a backend that needs custom loading
logic rather than the default replay/snapshot:

```yaml
env:
  gm_orchestration:
    gms:
      - gm_name: mastodon_gm
        backend: { type: mastodon }      # plus components: { ... }
        restore:
          class_path: my_pkg.MyMastodonRestore   # subclass of CheckpointRestoreStrategy
          params: {}
```

GMs without a `restore` block use the global default. The key is additive: omit
it and multi-GM restore behaves exactly as before. Authoritative (snapshot) GMs
ignore their `restore` override because `set_state` already restored them.

**Evaluation/analysis** read every per-GM `action_events.jsonl` (via
`silisocs.evaluations.action_events.resolve_action_event_files`), so the default
evaluators, activity summary, and Studio cover all game masters, not just a
flat root log.

---

## Mid-Run Interventions

An optional top-level `interventions` schedule fires actions at step boundaries
(after probes measure the pre-intervention world, before the step runs), turning
a "controlled experiment" — swap the recommender at the midpoint, ban an agent,
inject a breaking-news post — into config instead of a manual
checkpoint / edit / resume cycle. Absent = no interventions (default).

```yaml
# top-level (world config root, @package _global_)
interventions:
  - at_step: 5
    actions:
      - kind: set_participation          # persistent
        slot: {built_in: activity_probability, params: {active_probability: 0.1}}
      - kind: ban_agents                 # persistent
        agents: [Alice, Bob]
      - kind: set_recsys                 # persistent (sugar for set_component_params)
        recsys_type: twitter_tfidf
        gm: null                         # null = the single/default GM; a name for multi-GM
      - kind: set_component_params       # persistent (the generic form)
        params: {update_every_n_steps: 3, max_posts: 5}
        gm: null
      - kind: set_turn_policy            # persistent
        slot: {built_in: fixed_count, params: {count: 2}}
        flow: burst_posters              # scope: at most one of flow / gm; neither = global
      - kind: set_router                 # persistent (re-point a flow's branch router)
        flow: choose_platform            # the flow whose branch node to re-point
        slot: {built_in: random, params: {weights: {gm_a: 3, gm_b: 1}}}
      - kind: swap_component             # persistent (stateless components only)
        role: observe                    # observe | next_acting | update
        slot: {built_in: episode_only}
        gm: null
  - at_step: 8
    actions:
      - kind: inject_post                # one-shot (sugar for inject_action)
        author: Daily News               # any account; a non-agent gets its own account
        text: "BREAKING: ..."
        args: {}                         # overrides for the backend's post action
      - kind: inject_action              # one-shot (the generic form)
        agent: Moderator
        action: follow_user              # any backend catalog action name
        args: {target_username: NewsBot}
      - kind: broadcast_observation      # one-shot
        text: "You hear a rumor that ..."
        agents: []                       # empty = every agent
      - kind: unban_agents               # persistent
        agents: [Alice]
```

**Action kinds.** Each is either *persistent* (changes live engine/component
state) or *one-shot* (a single event):

| kind | class | effect |
|------|-------|--------|
| `set_participation` | persistent | rebuild the participation policy from `slot` (keeps any active ban) |
| `ban_agents` / `unban_agents` | persistent | exclude/re-include `agents` from every step's active roster (a *soft* ban — a banned agent still exists in the world, can be mentioned/followed, and still receives `requires_full_roster` updates) |
| `set_component_params` | persistent | retune declared component parameters on a GM (`params` mapping, applied to every component that declares the name; raises if a name lands nowhere, and a value one component refuses changes none); optional `backend` (a GM of [several backends](#several-backends)) limits it to the components running on that backend |
| `set_recsys` | persistent | sugar for `set_component_params` with `params: {recsys_type: ...}` (and the same optional `backend`) — swaps the recommender on a GM's observe + update components (the new type initializes on the next recsys refresh) |
| `set_turn_policy` | persistent | rebuild the turn policy (how many actions a turn takes) from `slot`; scope is `flow` (needs a flow-aware step strategy), `gm`, or neither = the global default. Batch-time precedence is unchanged: per-flow > per-GM > global |
| `set_router` | persistent | re-point the router at `flow`'s branch node with `slot` (a stateless plain callable, rebuilt via `build_router`); needs a `multi_gm*` step strategy whose chain for `flow` contains a branch |
| `swap_component` | persistent | hot-swap a **stateless** GM component — `role` ∈ `observe` / `next_acting` / `update` — with `slot` (rebuilt with the GM's live wiring); refused when the outgoing OR incoming component has non-empty `get_state()` (retune stateful components with `set_component_params` instead) |
| `inject_action` | one-shot | invoke any backend catalog action as `agent` (a typed tool call — `action` name + `args` — resolved through the GM's resolve component, which validates against the catalog and injects the runtime actor) |
| `inject_post` | one-shot | sugar for `inject_action`: post `text` as `author` (any account — a name no agent has posts from a backend-only account created on its first post) via the GM backend's declared post action (`SocialBackendApp.post_action`, the same call seed posts make); `args` overrides that action's arguments (e.g. `{subreddit: news}` on a reddit-like; unset = the backend's default). A backend without a post action refuses it — use `inject_action` there |
| `broadcast_observation` | one-shot | deliver `text` to targeted agents' memory (`agents: []` = all) |
| `custom` | declared by the class | `class_path` to an `InterventionHandler` subclass, built with `params`. The action keys it reads are declared on the class: `allowed_keys` (a frozenset; default empty), `agent_keys` (agent names, roster-checked like the built-ins), and `account_keys` (account names that need not be agents; a non-agent name is warned about) |

**Action keys are strict.** Each action accepts exactly `kind` plus its kind's
keys (the fields shown above; `class_path`/`params` plus the declared keys for
`custom`), and each schedule entry exactly `at_step` and `actions`. Any other key
— a typo such as `recsys:` for `recsys_type:` — fails config validation with the
list of allowed keys, instead of being silently ignored.

**Checked before the first step.** Once the run is built, and before step 0 (on
a resume, before the persistent actions already due are replayed), every action
is checked against the live run: an agent no agent has, a `backend` its game
master lacks, a `set_component_params` / `set_recsys` parameter no component
takes, a value a component refuses (a `recsys_type` or `timeline_mode` its backend does
not implement, an `update_every_n_steps` below 1), or a flow-scoped
`set_turn_policy` / `set_router` the step strategy cannot take fails the run at
startup rather than at the step it fires. A component checks the values it
overrides `check_params` for; a `swap_component` builds its incoming component
without installing it, so one that cannot be built for the game master's
backend(s), or is stateful, also fails at startup. A game
master's actions after a `swap_component` on it are checked when they fire,
since the swap can change which components take them. A custom handler adds its
own check by overriding `check(action, ctx)` (it must change nothing).

**Component tunables.** `set_component_params` is the extension seam for
mid-run retuning, applied through the game master's
`set_component_params(params, *, role=None, backend=None) -> applied names`: a component opts a
parameter in by listing it in its class-level `runtime_tunable` frozenset
(`BaseComponent.set_params` then routes each name through a `set_<name>()` setter
when the component defines one, otherwise assigns the same-named attribute). A
`set_<name>()` method alone does not opt in. A component validates a value by
overriding `check_params(params) -> names` (raise on a value it refuses; return
`super().check_params(params)`): every retune is checked on all components before
any is applied, and a scheduled one before the run's first step
(`set_component_params(..., dry_run=True)`). The shipped social-media
components declare `recsys_type` + `timeline_mode` (observe) and
`recsys_type` / `update_every_n_steps` / `lazy` / `max_posts` (update); a custom component —
recsys or otherwise — declares its own names and is immediately addressable
from config, no new intervention kind required. Only declare parameters that
are safe to reassign at a step boundary.

### Live interventions

A run launched with the `control_file` controller (Studio's interactive launch)
also takes interventions while it runs. Studio (or any writer, through
`silisocs.simulation_engines.control.write_intervention_request(output_dir,
action)`) drops one request per file into `<output>/interventions.inbox/`; each
holds exactly one action, written like a scheduled one but without `at_step`. At
the next episode boundary, after that step's scheduled actions, the run takes
the requests in order, gives each every check a scheduled action gets (strict
keys, agent names, `backend`, the handler's `check`), applies it, and only then
appends it to `<output>/live_interventions.jsonl` (`{id, at_step, action,
applied_at}`, flushed to disk before the step's checkpoint), emitting an
`intervention_applied` row to `run_events.jsonl`. A request that fails a check or
whose handler refuses it changes nothing: it is reported as
`intervention_rejected` (with the reason), counted under the
`live_interventions_rejected` health counter, and the run continues.

The record is part of the run's schedule: a resume (or a CLI resume of a Studio
run) re-applies its persistent entries before the restart step exactly like
configured ones, and a branch from step k inherits the parent's entries before k
(and refuses different ones). Requests written before the run (re)started are
discarded with an `intervention_rejected` row whose `step` is null. What a live
request cannot do: act mid-step (only at episode boundaries — under `autonomous`
that is an episode end), change anything fixed when the run is built (agents,
backends, models, action format, the `resolve` / `action_prompt` / `initialize`
components, `num_steps`), or install a turn policy that ends turns with FINISHED
on a game master whose actions lack it (schedule that policy in `interventions:`
instead). `RunArtifact.live_interventions()` reads the record, and the manifest
indexes it as `live_interventions`.

**Turn policies, routers, and stateless components.** `set_turn_policy` rebuilds
a turn policy from its `slot` and re-points the map the scheduler reads each step
(global, per-`gm`, or per-`flow`); turn policies carry no checkpoint state, so
the swap is replay-safe (per-`flow` scope calls the step strategy's
`set_flow_turn_policy(flow, policy)`, which the flow-aware built-ins —
`flow`/`multi_gm*` — define). `set_router` similarly re-points a flow's branch
`router` — also a stateless plain callable rebuilt from a slot — through the step
strategy's `set_branch_router(flow, router)` (the `multi_gm*` built-ins; the
flow's chain needs a branch node). A custom step strategy opts into either by
defining the method; without it the intervention fails with a clear error. Slot
build errors name the intervention (`interventions[i].actions[j].slot`).
`flow` targets on both are preflight-validated against the flows statically
declared in config (class `flow_tag`s, `flow_order`, `agent_to_flow`,
`flow_to_gms`), so a typo'd flow fails at config validation rather than mid-run;
when no flows are declared (e.g. a custom step strategy) the check defers to
fire time, mirroring the `gm` target rule. Agent names (`agents` on
`ban_agents` / `unban_agents` / `broadcast_observation`, `agent` on
`inject_action`) are checked against the live roster before the first step, so
a misspelled name fails the run instead of silently doing nothing. `author` on
`inject_post` is the exception: it may name any account. An author no agent has
is warned about before the first step (check its spelling) and gets an account
from the GM's backend (`ensure_account`) on its first post — `twitter_like` /
`reddit_like` create one, refusing a name whose platform username already
belongs to someone else (`alice` beside agent `Alice`); Mastodon only posts from
accounts already in its `user_mapping`, and a backend without accounts refuses
the post. An `at_step` at or past `num_steps` is warned about (it never fires in
that run).
`swap_component` replaces a whole GM component (`observe` /
`next_acting` / `update`) from its `slot`, but ONLY when both the outgoing and
the freshly built incoming component are stateless (empty `get_state()`) — a
stateful component (e.g. the recsys updater) is retuned with `set_component_params`, never replaced. The GM's
`rebuild_component` seam reuses the same per-role factory and live wiring as
first construction, and a checkpoint records each stateful component's class so a
resume after a swap skips (rather than blindly applies) state saved for a
different class. `resolve` / `action_prompt` (a pair coupled to the GM's
tool-calling mode) and `initialize` (meaningless mid-run) are out of scope.

**Resume semantics.** Persistent actions with `at_step < start_step` are
*replayed* on resume (their effect isn't in the checkpoint); one-shot events are
never replayed (their effect — a post, an observation — is already in restored
backend/agent state). Fired-ness is a pure function of `(schedule, step)`, so
resuming reproduces the exact intervention state with no checkpoint-schema
change. Interventions are recorded in `sim_metrics.json`
(`meta.interventions` + the `interventions_fired` counter).

**Custom loop strategies.** The schedule is driven by the loop strategy. The
default `fixed_steps` loop does it for you; a custom `sim.engine.loop.class_path`
strategy calls the two helpers in `silisocs.simulation_engines.policies.loops`
(the same place as `await_step_permission` / `run_probe_phase`):
`prepare_interventions(engine, agents=..., game_masters=..., start_step=...,
max_steps=...)` once before its first step (roster checks + resume replay), and
`apply_due_interventions(engine, step=..., agents=..., game_masters=...)` at each
episode boundary, on the loop's own thread, before `engine.run_step`. Both are
no-ops without a schedule. A run whose non-empty schedule was never driven
fails at its end rather than silently skipping every intervention.

**Scope.** Only the whitelisted kinds above are hot-swappable; model/agent
construction, GM topology, backend schema, the executor / step-strategy / loop
policies, and the `resolve`/`action_prompt` pair are not mid-run mutable.
Injections (`inject_action` / `inject_post`) emit typed tool calls, so — like
seed-post initialization, which shares the path — they require the target GM's
resolve component to execute tool calls (effective `tool_calling: single|multi`,
the default); on a `tool_calling: none` GM the text-parsing resolve records a
parse failure instead of executing the injection. Note that
any intervention that changes what agents see also changes downstream LLM output,
so a live-LLM run is only as reproducible as the model it calls (as with the
`agent_choice` router).

---

## Output Configuration

Output paths are controlled by Hydra in `experiment.yaml`:

```yaml
hydra:
  job:
    name: ${scenario_name}_${now:%Y-%m-%d_%H-%M-%S}
  run:
    dir: outputs/${scenario_name}/${jobname_format}
  output_subdir: null
```

The simulation writes artifacts into the directory resolved by `hydra.run.dir` +
`hydra.job.name` — that is,
`outputs/{scenario_name}/{jobname_format}/{scenario_name}_{timestamp}/`. See
[Output Structure](#output-structure) for the tree and
[Usage Overview: Output](usage.md#output) for the complete list of output files.

**`output_dir` takes precedence over all of it.** The runner resolves the run
directory in this order:

1. An explicit `run_simulation(cfg, output_dir=...)` argument (the Python API).
2. A **non-empty** `output_dir` run parameter — used verbatim (relative paths
   are made absolute against the working directory). `jobname_format`,
   `hydra.job.name`, and the timestamp are all bypassed, so two runs pointed at
   the same `output_dir` write into the same directory.
3. Otherwise, Hydra's per-run path above.

This is why every scenario ships `output_dir: ""`: the empty value is what
selects behavior 3. Set a value only when you want to name the directory
yourself — which is exactly what `silisocs-study` does for each run in a grid
(`++output_dir=...`), giving studies their own deterministic, timestamp-free
layout (see [Study Schema](study_schema.md#directory-layout)). The resolved
directory is stamped back onto the config as `output_dir` and printed as
`Output directory: ...` at startup.

---

## Advanced: Multi-GM Orchestration

See [Multi-GM Architecture](multi_gm_architecture.md) for configuring multiple
game masters, flow-based scheduling, and per-flow component routing.

Use `sim.engine.step.built_in: multi_gm` with `env.gm_orchestration.gms` when
one run needs multiple Game Masters or backends. Every orchestrated GM must
declare its own `backend` and `components` blocks; those nested blocks use the
same strict key surface as `env.gm.backend` and `env.gm.components`.

`env.gm_orchestration.flow_bindings.flow_to_gms` maps flow names to GM chains.
Each chain must reference known GMs, contain at least one GM, avoid duplicate GM
names, and follow increasing GM `sequence` values when more than one GM is in
the chain. Flows without an explicit binding fall back to the earliest-sequence
GM. At runtime, every GM updates once at the start of each step before flow
routing and actor selection.

`sim.engine.step.params.agent_to_flow` is validated against final Agent names
and materialized before runtime. The Engine and Game Masters both read the same
final `agent_flow_tags`, so component routing cannot drift from Engine flow
scheduling.

`sim.engine.step.params.flow_order` is the serial prefix these strategies (and
`flow`) run first. It distinguishes ABSENT from EMPTY:

- The packaged `sim/base.yaml` sets `[fixed_pre, default]`; that is config, not
  engine code — no flow name is special to the engine.
- `flow_order: []` (or `null`, or omitted from a config that does not compose the
  packaged default) → **no serial prefix**: every flow runs in the concurrent /
  staged group.
- Anything that is not a list (e.g. `flow_order: default`) fails at engine build.

`sim.engine.step.built_in` selects how flow chains traverse their GMs, via three
`multi_gm*` step strategies:

- `multi_gm` (DEFAULT, concurrent): Flows run as independent pipelines through
  their GM chains. Distinct flows advance concurrently and a flow's next hop
  starts as soon as its own previous hop completes — turns serialize ONLY when
  two flows touch the same GM at the same time (enforced by the engine's existing
  per-GM lock). Flows listed in `flow_order` run first as a strict serial prefix,
  preserving declared precedence such as seed-then-act (`fixed_pre` before
  `default`); every other flow runs as the concurrent group. A single agent's
  own chain hops always stay serial, since each hop observes the prior hop's
  resolution.
- `multi_gm_serial` (legacy row-major): each flow runs its full GM chain to
  completion before the next flow, one batch at a time, in a deterministic
  flow-by-flow order.
- `multi_gm_staged` (column-major with a global per-stage barrier): `flow_order`
  flows run first as a serial prefix (same as `multi_gm`); then every remaining
  flow advances ONE STAGE AT A TIME — all flows' stage-N hops run concurrently,
  and stage N+1 does NOT begin until ALL of stage N's turns finish. A flow's
  chain may contain an empty slot (a `null` entry in `flow_to_gms`) so it idles
  at that stage and resumes at its next non-null hop, letting flows with
  different chain shapes stay stage-aligned (see
  [Advanced: Multi-GM Orchestration](#advanced-multi-gm-orchestration)). The
  barrier can leave the worker pool idle at stage tails (a fast flow waits for
  slow flows); use `multi_gm` when you don't need stage alignment.

`multi_gm` is the default; its behavior is unchanged from prior releases (it was
formerly selected by the now-removed `sim.engine.step.params.chain_execution:
concurrent`, and `multi_gm_serial` was `chain_execution: sequential` — a config
that still sets `chain_execution` now raises a `ValueError` with a migration
hint). Independent of the mode: each GM's `update()` still runs once before any
acting in a step; checkpoint replay is still per-agent-flow-chain; and
`flow_turn_policies` and per-flow component routing still apply at every hop.

#### Branch nodes: routing one flow across alternative GMs

A chain entry may be a **branch node** — `{branch: {router, choices}}` — instead of
a GM name or `null`. At that stage each of the flow's agents is routed by the
configured `router` to exactly one of `choices` (real GM names); agents that pick
the same GM are batched together. The branch is a single chain stage, so the GMs
before and after it still run once on every agent (shared pre/post hops are not
split), and under `multi_gm_staged` the branch occupies one stage column so
alignment is preserved.

```yaml
env:
  gm_orchestration:
    flow_bindings:
      flow_to_gms:
        social_flow:
          - seed_gm
          - branch:
              router: { built_in: random, params: { weights: { twitter_gm: 0.7, reddit_gm: 0.3 } } }
              choices: [twitter_gm, reddit_gm]
          - wrapup_gm        # shared tail — both branches re-converge here
```

The router is a [slot](#slots), like a turn policy. Built-ins:

- `random` (`RandomChoiceRouter`): a weighted random pick, deterministic per
  `(seed, flow, step, agent)` — so a run reproduces and replays identically.
- `agent_choice` (`AgentChoiceRouter`): the **agent itself** picks its GM (see below).

**Custom routers — any callable.** A `class_path` router is the "a custom function
chooses" seam. A router is just a callable
`route(agents, gms, ctx) -> {agent name: chosen gm name}` — no base class, no
registration. It receives the flow's agent objects (call `agent.act(...)` freely),
`gms` (`{gm name: game master}`, one per choice, in config order — read `gm.backend`
freely), and `ctx` (`RouteInfo(flow, step, seed)` for a replay-stable decision), and
returns each agent's chosen GM. A router that asks many agents can pass
`{name: thunk}` to `ctx.run_calls(...)`, which runs them concurrently within the
step's worker limit (the built-in `agent_choice` router does). `class_path` may point at a plain function (config
`params` are bound as keyword arguments, checked against the function's signature
at build — a key it does not declare, or one naming its `route(agents, gms, ctx)`
arguments, fails) or a class (built with `params`, instances callable).

**When it runs.** The engine runs the router when the flow's chain reaches the branch
stage — after the flow's earlier hops have drained, so the router sees live backend
state and may involve the agents. This holds in all three `multi_gm*` traversals
(under `multi_gm_staged`, after the prior stage's barrier). The router call runs
unlocked; only the follow-up per-chosen-GM turn selection is serialized under that
GM's lock; and the engine validates the returned assignment (every agent covered,
every GM one of `choices`). An LLM-driven router is only as reproducible as the model
it calls. Routing calls run serially on the flow's chain driver, outside
`sim.max_concurrent_actions` and `gm_concurrency_caps` — budget one sequential model
call per routed agent per branch stage, and prefer the `random` router for large
flows (see [Multi-GM Architecture](multi_gm_architecture.md) for this and the
concurrent-mode replay caveat).

`agent_choice` params: `prompt` (a template; placeholders `{choices}`, `{flow}`, `{step}`,
`{agent}`) and `on_invalid` (`random` — the default, a replay-stable fallback;
`first`; or `raise`). `on_invalid` covers both an answer naming no choice and a
routing call that raises (provider outage, retry exhaustion), so one agent's
transient model failure aborts the run only under `raise`. Each fallback increments
the `routing_fallbacks` [run-health counter](usage.md#run-health) — the run
continues, but never quietly. It matches the agent's
answer with the shared `match_choice`
helper (exact → case-insensitive → contained-once), which custom routers can import.
Example:

```yaml
        social_flow:
          - branch:
              router:
                built_in: agent_choice
                params:
                  prompt: "You can act on {choices} this round. Reply with exactly one."
                  on_invalid: random
              choices: [twitter_gm, reddit_gm]
```

Constraints (validated at config/engine build): at most one branch per chain; at
least two distinct, known choices; the branch's choice sequences must sit strictly
between its chain neighbours; a branch requires a `multi_gm*` step mode; and a branch
may not sit in a `flow_order` (serial-prefix) flow.

---

## Related

- [Usage Overview](usage.md): End-to-end workflow and output format
- [Building Agents](building_agents.md): Persona pipeline details
- [Environment Backends](backends.md): Generic apps, social platforms, and visualizers
- [Evaluation Probes](probes.md): Probe type reference
- [Multi-GM Architecture](multi_gm_architecture.md): Advanced GM orchestration
