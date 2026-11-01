# Harness Agents

!!! warning "Experimental"
    Harness agents are a new, evolving capability. The deterministic core (Tool Bridge,
    agent/probe/checkpoint contract, Model Proxy, zero-config GM integration) is tested
    with the dependency-free `FakeHarnessAgent`. **Hermes** runs need the external
    `hermes-agent` package and are not exercised by CI; **Claude Code** and **Codex**
    need their CLIs installed and logged in (CI drives them with a stand-in CLI; an opt-in
    live test runs the real ones); **OpenClaw is not runnable yet**
    (its live gateway is unbuilt — see [OpenClaw](#openclaw-not-yet-runnable)). The config
    surface and internals may change.

Harness agents let a **real agent harness** — [Hermes Agent](https://github.com/NousResearch/hermes),
[Claude Code](https://docs.anthropic.com/en/docs/claude-code), [Codex](https://github.com/openai/codex)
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
                                       → GM resolve (under its turn lock) → real result
                                       → model → … → done   (bounded by max_iterations)
                       returns ActionOutput(text=<final message>,
                                            structured={"harness_turn": {...}})
  gm.resolve_action  → records the turn summary; signals completion
```

Consequences:

- The harness's `max_iterations` supersedes our turn policy; for a harness class the
  effective turn policy is `single_action` around one complete harness run.
- The agent observes once, before the turn, by default. Its actions are its tool calls,
  so the turn policy's `observe_before_act: always` (or the `autonomous` step's) makes
  the Tool Bridge follow each executed call's result with the agent's current
  observation from its observe component, so it sees what others did while it acts.
- Every inner tool call passes through the **Tool Bridge** individually, which hands
  it to the game master: the GM resolves it exactly like a native agent's typed tool
  call, through the agent's resolve component under the GM's turn lock. So the
  backend's `enabled_actions`/`excluded_actions` catalog restriction, actor-argument
  injection, `action_events.jsonl` logging, the per-flow `flow_action_filters`, and
  any rule a custom resolve component enforces bind a harness agent exactly as a
  native one. A filtered action is neither offered to the harness nor executable.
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
- An in-process harness's (Hermes's) inner model calls pass through the **Model
  Proxy**, so token usage and prompt logs land in the same `llm_usage` /
  `prompts_and_responses.jsonl` as native agents. A CLI harness calls its provider
  itself and reports its usage, which is booked into the same `llm_usage` (see
  "Telemetry" under the CLI section below).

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
| `silisocs.agents.harness.claude_code.ClaudeCodeAgent` | Claude Code (out-of-process CLI) | Requires a logged-in `claude` CLI. See [Coding-agent CLIs](#coding-agent-clis-claude-code-codex). |
| `silisocs.agents.harness.codex.CodexAgent` | OpenAI Codex (out-of-process CLI) | Requires a logged-in `codex` CLI. See [Coding-agent CLIs](#coding-agent-clis-claude-code-codex). |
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

The Tool Bridge is rebuilt per turn by the acting game master, so a harness agent
hopping through a multi-GM flow chain acts on each backend in its chain automatically —
no extra configuration. In a game master with
[several backends](configuration.md#several-backends) the Bridge offers every backend's actions as `<backend>__<action>`, and an `autonomous`
action budget spans them all.

## Coding-agent CLIs (Claude Code, Codex)

`ClaudeCodeAgent` and `CodexAgent` run the coding-agent CLIs headless: one turn is one
`claude -p` or `codex exec` invocation, inside which the CLI runs its whole agentic loop.
They are configured like any harness class:

```yaml
persona_pipeline:
  classes:
    user:
      count: ${num_agents}
      class_path: silisocs.agents.harness.claude_code.ClaudeCodeAgent  # or codex.CodexAgent
      params:
        claude_model: haiku        # codex: codex_model; empty = the CLI's default
        probe_mode: harness        # answer probes with the CLI itself
        timeout_s: 900             # per invocation; a timed-out turn fails loudly
```

How a CLI agent connects to the run:

- **Tools.** The CLI runs in another process, so it cannot call the runner's in-memory
  backends directly. The runner hosts an **MCP tool server** (MCP over HTTP on
  loopback), and each CLI agent is configured with it as its only MCP server. Each
  agent has its own random bearer token, passed in the `SILISOCS_MCP_TOKEN`
  environment variable, never on the command line. Every tool call goes through that
  agent's Tool Bridge, exactly as for Hermes: catalog, flow filter, actor injection,
  `action_events.jsonl`. Outside a turn the agent is offered no tools.
- **Tools.** By default an agent can do nothing but call silisocs tools. Claude Code
  runs with `--tools ""`, `--strict-mcp-config` and `--permission-mode dontAsk`. Codex
  runs with a `read-only` shell sandbox, `approval_policy = "never"`, and its shell, web
  search, sub-agent, app-connector, plugin and memory tools disabled. Two params open
  this up, per class:
    - `builtin_tools` re-enables the CLI's own tools. Claude Code takes tool names
      (`[Read, Bash]`, each pre-approved) or Claude Code permission rules that narrow a
      tool (`Bash(git *)`, `WebFetch(domain:arxiv.org)`: the tool is enabled, only the
      matching uses are allowed), or `[default]` for all of them, which also needs
      `permission_mode: bypassPermissions`. Codex takes `shell`, `web_search` and
      `multi_agent`, or `[default]` for all three; pair `shell` with
      `shell_sandbox: workspace-write`. Codex's app connectors and plugins stay off, because
      they reach your own accounts. An agent with such tools is told, in its operating
      instructions, that they are for its own work and change nothing in the
      environment: only the silisocs tools act in it.
    - `mcp_servers` adds MCP servers, in the CLI's own config shape (Claude's
      `mcpServers` entries, Codex's `mcp_servers` tables). Claude pre-approves their
      tools.
  Built-in and extra MCP tools act outside the simulated world: they never pass through
  the Tool Bridge, so they are not in `action_events.jsonl`, but the turn transcript
  records them. Give such agents a [sandbox](#sandboxes).
- **Only their own instructions.** Each agent runs in its own directory,
  `<output_dir>/harness_workspaces/<agent>/`, and its composed persona plus operating
  instructions are the only instructions it gets. Without care, both CLIs would also
  load instruction files from every parent directory, so a run inside a repository
  would hand every agent that repository's `CLAUDE.md` or `AGENTS.md`. Claude Code gets
  its persona appended to its system prompt (`persona.md`, via
  `--append-system-prompt-file`), with `CLAUDE.md`/`AGENTS.md` discovery and
  auto-memory switched off, and `--setting-sources project` plus
  `--disable-slash-commands` keep your settings, hooks, plugins and skills out. Codex
  reads the workspace's `AGENTS.md` only (`project_root_markers = []`) and ignores your
  `config.toml`. Codex always reads `$CODEX_HOME/AGENTS.md` and your own skills, so
  a Codex agent refuses to start when its Codex home holds either. Point `codex_home`
  at a clean Codex home, logged in once with `CODEX_HOME=<dir> codex login`. Codex's
  own bundled system skills stay, as part of the CLI as shipped.
- **Memory.** The CLI keeps its own session, and every turn resumes it. Right after a
  checkpoint is taken, or after a restore, the next turn **forks** the session. So a
  checkpointed session is never written to again, and a resumed or branched run
  continues from exactly the checkpointed conversation. Claude Code forks with
  `--fork-session`. Codex forks through one `thread/fork` request to a short-lived
  `codex app-server`. The session transcripts live in the CLI's own store
  (`~/.claude`, `~/.codex`), so restore a checkpoint on the machine that wrote it.
- **Probes.** With `probe_mode: harness` a probe runs on a fork of the session, so it
  never enters the agent's memory, and with no tools bound, so it cannot act.
- **Process lifecycle.** Each invocation runs in its own process group. A turn that
  exceeds `timeout_s` fails loudly *and* kills that whole group (the CLI and anything
  it spawned), so nothing keeps acting under the agent's token in its next turn. (A
  `command_prefix` such as `docker exec` is an exception: killing the client does not
  reach the process inside the container; use the `docker` sandbox built-in, which
  removes the container with the run.) The CLI's environment is the runner's minus
  every secret-looking variable (`*_API_KEY`, `*_TOKEN`, `*_SECRET`, passwords) except
  the CLI's own login variables (`ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` /
  `CLAUDE_CODE_OAUTH_TOKEN`; `OPENAI_API_KEY` / `CODEX_API_KEY`) and the agent's
  `SILISOCS_MCP_TOKEN`, so an agent with a shell cannot read the runner's other
  provider keys. A turn that fails keeps the observations it was handed; the agent
  sees them in its next turn.
- **Telemetry.** The CLI's model calls do not pass through the Model Proxy. Each
  invocation's reported usage is booked into `llm_usage` under `claude:<model>` or
  `codex:<model>`, as one call per invocation (a failed invocation's usage is booked
  too). Each `turn_completed` row in
  `harness_events.jsonl` carries the CLI's per-model usage and a `transcript`: its
  messages, tool uses and tool results, including built-in tools that never reach the
  Tool Bridge.
- **Side actions.** A tool the agent used that is not a backend action (its own
  shell, web search or file edits) is recorded as the agent's own action, apart
  from its backend actions: one `side_tool_used` row (`agent_name`, `tool`, `input`)
  per use in `harness_events.jsonl`. Backend actions are only ever the Tool
  Bridge's, recorded by the game master in `action_events.jsonl`.

| Param | Claude Code | Codex | Meaning |
|---|---|---|---|
| `claude_model` / `codex_model` | ✓ | ✓ | The CLI's model; empty uses its default |
| `builtin_tools` | tool names or permission rules (`Bash(git *)`), or `[default]` | `shell`, `web_search`, `multi_agent`, or `[default]` | The CLI's own tools to keep (default none) |
| `permission_mode` | `dontAsk` | | Claude Code permission mode |
| `mcp_servers` | ✓ | ✓ | Extra MCP servers, in the CLI's config shape |
| `sandbox` | ✓ | ✓ | A process sandbox around every CLI run: `bwrap` / `srt` / `docker` [slot](#sandboxes) |
| `shell_sandbox` | | `read-only` | Codex's own sandbox mode for its shell tool |
| `codex_home` | | ✓ | A clean `CODEX_HOME` for the agents |
| `executable` | ✓ | ✓ | The CLI program (default `claude` / `codex`) |
| `command_prefix` | ✓ | ✓ | A wrapper you manage yourself (outermost when `sandbox` is also set) |
| `extra_args` | ✓ | ✓ | Extra CLI arguments, appended verbatim |
| `timeout_s` | ✓ | ✓ | Per-invocation timeout (default 900) |

A failed invocation raises: a non-zero exit, an error result, the tool server not
connected, or a timeout. The engine isolates and counts that agent turn like any failed
turn.

### Sandboxes

Giving agents real built-in tools means giving them a shell and a file system. The
CLIs' own sandboxes are not enough for that: they confine shell commands, but Claude
Code's file tools and every MCP server run outside them. The `sandbox` param wraps the
whole CLI *process*, per agent, and owns its lifecycle. It is a
[slot](configuration.md#slots) with three built-ins (or a `class_path` to your own
`silisocs.agents.harness.sandbox.Sandbox` subclass):

```yaml
params:
  builtin_tools: [Bash, Read, Write]
  permission_mode: bypassPermissions   # Claude Code: let the tools run; the sandbox is the guard
  sandbox:
    built_in: bwrap                    # bwrap | srt | docker
    params: {}
```

| Built-in | Where | What it isolates | Needs |
|---|---|---|---|
| `bwrap` | Linux, no privileges | The host is read-only, `/tmp` is private, and the user's home is replaced by a per-agent home at `<workspace>/.home` (sessions, config and caches persist across turns, never shared between agents or with you). The CLI's install and its login file are mounted back in read-only. Network: the host's. Params: `ro_binds`, `rw_binds` (extra host paths, same path inside), `private_tmp`, `unshare_pid` | `bubblewrap` |
| `srt` | macOS, Linux, Windows | Anthropic's [sandbox-runtime](https://github.com/anthropic-experimental/sandbox-runtime): Seatbelt / bubblewrap / WFP plus a **network allowlist**. Each agent gets a settings file in its workspace allowing the CLI's model API, the run's MCP tool server and `allowed_domains`; writes are allowed in the workspace, the CLI's state paths and `allow_write`; `deny_read` hides `~/.ssh`, `~/.aws`, `~/.gnupg` by default | `npm i -g @anthropic-ai/sandbox-runtime` (Linux: also `bubblewrap`, `socat`) |
| `docker` | Anywhere Docker runs (the Windows answer) | One container per agent, started at run start and removed at run end; each turn is a `docker exec`. Params: `image` (must have the CLI installed), `network` (`host` default), `home` (the container user's home, where the login file is mounted read-only), `mounts` (`-v` specs), `env` (extra variables to pass), `run_args` (`--memory 2g`), `mcp_host` | Docker |

What a sandbox does **not** replace: the agent's login. Each CLI needs its login file
inside the sandbox, mounted read-only, and an agent with a shell can read it. With
`srt` the allowlist at least keeps it from going anywhere but the CLI's own API. A CLI
that refreshes its login token cannot write the refreshed token back through a
read-only mount; a very long run may need `rw_binds` for that file.

With `docker` off the host network (`network: bridge`, which is what Docker Desktop on
macOS and Windows gives you), the run's MCP tool server listens on every interface
instead of loopback (the per-agent bearer tokens still guard it) and the container is
pointed at `host.docker.internal`. Codex agents under any sandbox skip the host-home
check: the sandbox's home is theirs (under `bwrap`, an empty one with only the login
file mounted in).

`command_prefix` is the manual alternative, for a container or wrapper you manage
yourself. Any wrapper works; `{agent}` and `{workspace}` are filled per agent, and the
prefix is outermost when both are set:

```yaml
params:
  command_prefix: [docker, exec, -i, -e, SILISOCS_MCP_TOKEN, -w, "{workspace}", "silisocs-{agent}"]
```

Such containers are yours to start before the run: each must have the CLI installed
and logged in, mount the run's output directory at the same path, reach the host's
loopback (`--network host`), and stay alive for the run so each agent's files persist
across turns. Pass the environment the CLI needs: `SILISOCS_MCP_TOKEN` always, and for
Claude Code also `CLAUDE_CODE_DISABLE_CLAUDE_MDS` and `CLAUDE_CODE_DISABLE_AUTO_MEMORY`.

### Swarms: many agents, each in its own sandbox

A swarm is a persona class with `count: N`, a sandbox, and the
[`autonomous` step strategy](configuration.md#autonomous-episodes) so the agents run
concurrently at their own pace instead of in lockstep turns:

```yaml
agents:
  persona_pipeline:
    classes:
      coder:
        count: 50
        class_path: silisocs.agents.harness.claude_code.ClaudeCodeAgent
        params:
          builtin_tools: [Bash, Read, Write]
          permission_mode: bypassPermissions
          sandbox: {built_in: bwrap}
sim:
  max_concurrent_actions: 50          # CLI processes in flight at once
  engine:
    step:
      built_in: autonomous
      params:
        actions_per_agent: 10          # an episode ends when every agent has committed 10 actions
        episode_seconds: 1800          # ...or after 30 minutes, whichever comes first
```

Every agent's process runs in its own sandbox with its own home and workspace under
`<output_dir>/harness_workspaces/<agent>/`, acts only through its Tool Bridge, and is
tracked like any agent: `action_events.jsonl`, `harness_events.jsonl` (every tool call
and the turn transcripts), `llm_usage`, checkpoints at every episode boundary. One CLI
process per in-flight agent is the resource to plan for (`max_concurrent_actions`,
your account's rate limits, and a shared machine's process and memory caps).

### A fixed environment plus side tools

The common study shape: the agents' *task* is to act in an environment you designed (a
backend's `@app_action` functions, offered as the silisocs tools), and they also get a
terminal and some web access to work with. Three params draw the line:

```yaml
params:
  builtin_tools:
    - Read
    - Write
    - Bash(python *)                   # a shell, but only python invocations
    - WebFetch(domain:arxiv.org)       # fetch pages from one site
    - WebSearch
  sandbox:
    built_in: srt                      # the process can reach only these hosts
    params: {allowed_domains: [arxiv.org, "*.arxiv.org"]}
```

The environment's actions are the only thing that changes the world and the only thing
in `action_events.jsonl`; what the agent does with its side tools is in the turn
transcript (`harness_events.jsonl`), and its operating instructions say so. Permission
rules limit what the CLI will run; the sandbox limits what the process can reach
regardless. One caveat: Claude Code's `WebSearch` runs on Anthropic's side, so a network
allowlist does not narrow it; leave it out of `builtin_tools` when the web must be
limited to listed sites.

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
the gateway process lifecycle and its WebSocket client — is not implemented. The gateway
would reach the backends through the run's MCP tool server, which the coding-agent CLIs
already use. What exists and is unit-tested is `OpenClawAdapter`'s turn logic against an
injected `agent_call`, and `openclaw.json` / workspace generation.

### Claude Code and Codex

Install the CLI and log in once; the agents use that login. `silisocs doctor` reports
whether each CLI is on the `PATH`.

```bash
npm install -g @anthropic-ai/claude-code && claude      # log in once
npm install -g @openai/codex && codex login
```

!!! note "Test boundary"
    The deterministic core (Tool Bridge, agent/probe/checkpoint contract, Model Proxy,
    GM integration) is unit-tested with the dependency-free `FakeHarnessAgent`; the
    Hermes adapter with a fake `AIAgent`; the Claude Code and Codex adapters and the MCP
    tool server with a stand-in CLI that speaks their headless contracts over real HTTP.
    Nothing runs against a real harness in CI. The opt-in live test runs real CLI agents
    (it spends the CLIs' accounts):
    `SILISOCS_LIVE_HARNESS=claude,codex uv run pytest -m llm_e2e tests/e2e/test_harness_cli_live.py`.

## Writing your own harness adapter

See [Building Agents → Wrapping your own harness](building_agents.md#wrapping-your-own-harness-experimental).
