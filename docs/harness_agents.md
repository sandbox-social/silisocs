# Harness Agents

!!! warning "Experimental"
    Harness agents are a new, evolving capability. The deterministic core (Tool Bridge,
    agent/probe/checkpoint contract, Model Proxy, zero-config GM integration) is tested
    with the dependency-free `FakeHarnessAgent`. **Hermes** runs need the external
    `hermes-agent` package and are not exercised by CI; **OpenClaw is not runnable yet**
    (its live gateway is unbuilt — see [OpenClaw](#openclaw-not-yet-runnable)). The config
    surface and internals may change.

Harness agents let a **real agent harness** — [Hermes Agent](https://github.com/NousResearch/hermes)
or [OpenClaw](https://github.com/) — act as a first-class silisocs agent. Instead of the
native one-model-call-per-turn agent, a harness runs its *own* agentic loop inside one
turn (model → tool → model → … until it finishes), executing tools against **any**
silisocs backend through the Tool Bridge. They are configured through the ordinary
persona pipeline, work with any backend / game master / engine policy, are checkpointed,
probed, and telemetered — exactly like native agents.

!!! note "When to use a harness agent"
    Use a harness agent to study the *actual deployed artifact* (a real Hermes/OpenClaw
    agent, with its own memory and tool loop) inside a controlled environment — e.g. an
    agent-only social network. For scale and determinism, the native `NativeAgent`
    remains the right tool. Both consume the same backends and catalogs, so you can mix
    them in one run.

## How a harness turn works

A harness turn inverts where the loop lives. For a native agent, our turn policy owns the
loop (`open_ended` calls `act()` repeatedly). For a harness agent, the **harness** owns
the loop inside one `act()` call:

```
engine → GM.run_agent_step(agent)
  observe            → agent.observe(timeline text)          [unchanged]
  harness prompt     → ActionSpec(call-to-action) + a per-turn ToolSurface
  agent.act(spec)    → adapter.run_turn(...)
                         harness loop: model → tool → ToolSurface.execute()
                                       → backend.invoke_action_detailed() → real result
                                       → model → … → done   (bounded by max_iterations)
                       returns ActionOutput(text=<final message>,
                                            structured={"harness_turn": {...}})
  gm.resolve_action  → records the turn summary; signals completion
```

Consequences:

- The harness's `max_iterations` supersedes our turn policy; for a harness class the
  effective turn policy is `single_action` around one complete harness run.
- Every inner tool call still passes through the **Tool Bridge** individually, which
  forwards to the backend's own `invoke_action_detailed` — so the backend's
  `enabled_actions`/`excluded_actions` catalog restriction, actor-argument injection,
  and `action_events.jsonl` logging behave exactly as for a native turn. The GM
  resolve component's per-flow `flow_action_filters` apply too (the surface asks the
  resolve component's public `action_allowed`, so a custom resolve filters the same
  way): a filtered action is neither offered to the harness nor executable.
- A tool call is `ok` only when the backend **committed** it; the turn's committed
  count excludes the rest. Calls the Bridge refuses — an action not in the offered
  tools, arguments that do not match its schema, a reserved actor argument, a
  flow-filtered action — also count toward the `harness_tool_failures` run-health
  counter, as do a handler-dispatched call whose arguments are not a JSON object and
  one made with no turn in flight (no bound surface; counted only, since there is no
  turn log to write it to). A well-formed call the backend declines (an idempotent re-like, a missing
  post) is recorded as `not-committed` in `harness_events.jsonl` but is not a failure,
  exactly as for native turns; an unexpected backend exception counts once, as
  `backend_action_errors`.
- Every inner model call passes through the **Model Proxy**, so token usage and prompt
  logs land in the same `llm_usage` / `prompts_and_responses.jsonl` as native agents.

## Configuration

**Zero extra configuration.** Point a persona class at a harness agent class — that's it.
Harness agents work with the **default game master** and any resolve/action-prompt
components; no `harness` built-ins, no special GM config:

```yaml
# agents/default.yaml (@package agents)
persona_pipeline:
  classes:
    user:
      count: ${num_agents}
      class_path: silisocs.agents.harness.fake.FakeHarnessAgent   # or hermes.HermesAgent
      params:
        probe_mode: model          # "model" (default) or "harness"
        observation_history: 100   # observations buffered between turns (oldest dropped)
```

The class's model must be OpenAI-compatible (`provider: openai` / `openai_compatible`),
or `scripted` / `disabled` for dry runs (the proxy then answers deterministically); any
other provider fails at startup rather than silently scripting a real run.

How it works without any GM config:

- The **game master** binds the per-turn Tool Bridge into the action spec — whatever
  action-prompt component (built-in or custom) built it — for any acting agent that
  declares `wants_tool_surface` (harness agents do; native agents don't, so existing
  scenarios are byte-for-byte unchanged), regardless of the GM's tool-calling mode. The
  spec becomes a plain text prompt carrying the surface; tool schemas meant for native
  tool-calling agents are dropped.
- A harness turn's `ActionOutput` is **self-describing** (it carries a `harness_turn`
  payload), so the game master records it before the resolve component is called —
  **any** resolve, built-in or custom, serves harness agents. No harness resolve
  component, no fallback wiring, no validation.

### Available harness agents

| `class_path` | Harness | Notes |
|---|---|---|
| `silisocs.agents.harness.fake.FakeHarnessAgent` | none (deterministic) | Dependency-free reference / dry run. Calls the first read the backend declares (its `reads` role), then the first offered tool its text completes. |
| `silisocs.agents.harness.hermes.HermesAgent` | Hermes Agent (in-process) | Requires the `hermes-agent` install (see below). |
| `silisocs.agents.harness.openclaw.OpenClawAgent` | OpenClaw (out-of-process) | **Not runnable yet** — construction raises (see below). |

The persona-pipeline fields (`context`, `persona_context`, `world_context`, `bio`,
`goal`, `style`, `instructions`, memories) plus an explicit `persona` are folded into one
persona by `HarnessAgent` itself — the same declarative data native agents use. Every
harness class inherits those params (and `probe_mode` / `observation_history`), and they
stay strict: a mistyped key in a harness class's `params` fails at build, exactly as for
a native agent.

### Mixed native + harness populations

One game master hosts both harness and native agents with no special config: the game
master records harness output (self-describing) and passes native output through to the
normal resolve, and gives each agent the right spec (a Tool Bridge for harness agents,
the action-prompt component's standard prompt/tool-schemas for native agents).

### Multi-GM chains

The Tool Bridge is rebuilt per turn from the acting game master's backend, so a harness
agent hopping through a multi-GM flow chain acts on each backend in its chain
automatically — no extra configuration.

## Probes

Harness agents answer evaluation probes two ways, selected by `params.probe_mode`:

- **`model`** (default): the probe is answered through the agent's own `LanguageModel`
  with a summary of the harness's state as context — fully telemetered, deterministic
  with a scripted model.
- **`harness`**: the probe is answered by the harness itself (`run_probe`) — higher
  fidelity for studies that care about the harness's actual disposition, at the cost of
  another harness call. Hermes answers from a copy of its conversation so far; the probe
  exchange is never written into its memory. A free-text answer that does not parse as
  the requested choice / number / JSON object fails that probe (recorded like any probe
  error) instead of defaulting — the same parser (`silisocs.runtime.text.
  typed_output_from_text`) the Concordia adapter uses. `probe_mode: harness` with an
  adapter that has no `run_probe` fails at construction rather than quietly answering
  through the model.

A turn is exactly a spec carrying a Tool Bridge (the game master binds one).
Every other spec — a probe, a seed-post request, an `agent_choice` routing question, or
a custom component's question — is one-shot and takes this path, never a harness turn:
a turn would consume the observations buffered for the agent's next real turn. With
`probe_mode: harness`, its proxied tokens book to the `probe` phase.

## Checkpoints & determinism

Harness agents are **snapshot-restored, never replay-restored** — neither harness ships a
determinism/replay story, so their inner loops are treated as stochastic. This fits the
existing per-object checkpoint contract:

- Hermes: the serialized `conversation_history` round-trips through `get_state`/`set_state`.
- All harness agents: the buffered observations (at most `observation_history`).

Resume restores each harness agent's state directly from its checkpoint block.

## Telemetry — the Model Proxy

Both harnesses speak OpenAI-compatible HTTP to a configurable `base_url`. The runtime
starts a **loopback Model Proxy** (a thread in the runner process, loopback-only) and
points every harness agent at it. The proxy forwards each chat-completions body to the
upstream provider unchanged except for streaming — upstream calls are always
non-streaming so the response carries `usage`, and a client that asked to stream gets
that response replayed as a server-sent-event stream — and observes everything:

- provider `usage` → the same `llm_usage` counters / `by_phase` buckets / pricing as
  native agents (one unified summary); turns book to `action`, harness-answered probes
  to `probe`;
- every call logged to `prompts_and_responses.jsonl` with agent and phase (no episode
  index: the proxy sits outside the engine's per-turn context);
- per-agent random routing tokens as the harness-side "api key", so **real provider keys
  live only in the proxy** — harness configs and workspaces never hold real credentials,
  and another local user cannot guess a token to spend them.

The upstream is resolved from the same per-class model config (`persona_pipeline.classes.<class>.model`)
native agents use, so one model-configuration language covers both. A scripted upstream
gives deterministic, no-key integration tests.

Per-call harness detail (each tool execution or failure, and per-turn summaries) is
written to a new **`harness_events.jsonl`** (per-GM in multi-GM runs), listed in the
run manifest and exposed on `RunArtifact.iter_harness_events()`.

!!! warning "Cost"
    A harness turn is many model calls (its whole tool loop), so harness populations are
    far more expensive than native ones. Bound cost with the harness's `max_iterations`,
    `sim.max_concurrent_actions`, and per-GM `gm_concurrency_caps`. For large harness
    populations prefer `sim.engine.executor: asyncio`.

## Installing the harnesses

### Hermes (in-process)

Hermes is pure Python and installs next to silisocs. It exact-pins `openai==2.24.0`,
which is inside the silisocs `openai` range, so installing it moves your openai to that
version:

```bash
pip install silisocs hermes-agent
```

`silisocs doctor` reports whether `run_agent` (Hermes) is importable. The adapter
targets the hermes-agent 0.19 API; its unit tests drive a fake `AIAgent` that calls the
registered tool exactly as Hermes does. No live Hermes test runs in CI.

### OpenClaw (not yet runnable)

`OpenClawAgent` resolves as a class path but **raises at construction**: the live path —
the gateway process lifecycle, its WebSocket client, and an MCP transport the gateway can
reach — is not implemented. (A gateway-spawned stdio MCP server would be a separate
process that cannot see the runner's in-memory backends, so the transport has to be an
MCP-over-HTTP server hosted inside the runner, authenticated per agent.) What exists and
is unit-tested is the transport-free core: `OpenClawAdapter`'s turn logic against an
injected `agent_call`, the MCP JSON-RPC tool routing, and `openclaw.json` / workspace
generation.

!!! note "Test boundary"
    The deterministic core (Tool Bridge, agent/probe/checkpoint contract, Model Proxy,
    GM integration) is unit-tested with the dependency-free `FakeHarnessAgent`; the
    Hermes adapter with a fake `AIAgent`. Nothing runs against a real harness in CI.

## Writing your own harness adapter

See [Building Agents → Wrapping your own harness](building_agents.md#wrapping-your-own-harness-experimental).
