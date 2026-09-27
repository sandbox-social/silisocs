# End-to-End Product Demos

Four focused tours cover the main Silisocs workflow: run a simulation, use the
Studio workspace, author a scenario, and turn a question into a measured study.
Everything shown is driven by the scripts and source examples in the repository.

## CLI quickstart

<video controls preload="metadata" style="max-width: 100%;"
       src="../../assets/videos/silisocs-cli-quickstart.mp4"></video>

*CLI quickstart (69s): doctor → tutorial → a real run → the artifacts → a study plan.*

## Studio tour

<video controls preload="metadata" style="max-width: 100%;"
       src="../../assets/videos/silisocs-studio-tour.mp4"></video>

*Studio tour: scenario editor → preflight → interactive launch → platform
viewer → analysis → study comparison.*

## Create a scenario

<video controls preload="metadata" style="max-width: 100%;"
       src="../../assets/videos/silisocs-create-scenario.mp4"></video>

*Scenario authoring: blank workspace → scaffold → world, agents, simulation,
and probes → preflight → live run → results.*

## Design a study

<video controls preload="metadata" style="max-width: 100%;"
       src="../../assets/videos/silisocs-design-study.mp4"></video>

*Study design: hypothesis and conditions → validated plan → four replicates →
custom evaluation → cross-condition statistics.*

All four videos are produced by the scripted pipeline in the repository's
`demo/` directory, so they can be regenerated whenever the product changes.

## Part 1 — the command line

Check the environment, then watch a deterministic scripted demo (no API key
needed):

```sh
uv run silisocs doctor
uv run silisocs tutorial
```

Run the real thing — six gpt-4o-mini agents for ten steps (an `OPENAI_API_KEY`
in `.env` is picked up automatically; the run costs cents):

```sh
uv run silisocs --config-path scenarios/misinformation/conf
```

Every run is self-describing. The manifest carries status plus the
[run-health counters](../usage.md#run-health), and `action_events.jsonl`
records every committed backend action:

```sh
jq '{status, health}' outputs/<run-dir>/run_manifest.json
head outputs/<run-dir>/action_events.jsonl
```

The scenario ships with a small study — two call-to-action framings × two
seeds (see [Study Schema](../study_schema.md) for the YAML, and the
[Study Runner Reference](../experiments.md) for the commands):

```sh
uv run silisocs-study --study experiments/studies/misinformation_cta_demo plan
uv run silisocs-study --study experiments/studies/misinformation_cta_demo run --yes
```

`run` fans out the four runs, executes the study's evaluators
(`experiments/studies/misinformation_cta_demo/eval.py` computes spread and
belief metrics into `aggregated`), and aggregates replicates with
mean/stdev/CI95 into `generated/organized/summary.json`.

## Part 2 — Studio

```sh
uv sync --extra studio
uv run silisocs-studio --output-root outputs
```

Open the tokenized URL it prints (`http://127.0.0.1:8765/?token=…`; see
[Access control](../studio.md#access-control)) and follow the tour:

1. **Scenarios → misinformation.** The form and the YAML mirror edit the same
   files under `scenarios/misinformation/conf/` — Studio never invents a
   second format.
2. **Preflight.** Validates the composed config and estimates agent-steps,
   LLM calls, and tokens before anything runs. (The estimate accounts for the
   scenario's activity gating — agents here are active ~80% of steps.)
3. **Launch → Interactive.** The run starts paused before episode 0 with
   Step / Play / Pause / End-run controls at episode boundaries. Step twice,
   watching the live log and artifact counters; then Play and let it finish.
4. **Runs → Platform.** Opens the run's Twitter-like feed read-only — the
   world exactly as the agents saw it.
5. **Runs → Analyze → Spread.** The scenario bundles an analysis view
   (`scenarios/misinformation/conf/views/spread.yaml`): run health, the
   interaction network, the content feed, probe trends and distributions,
   behavior breakdown, and exposure funnels. Views are plain YAML lists of
   panels — see [Analysis Panels](../analysis_panels.md).
6. **Explore.** The same run, cross-filtered by time, actor, label, and event.
7. **Studies → misinformation_cta_demo.** The board tracks all four
   replicates; Compare charts every `aggregated` metric per condition with
   95% confidence intervals across seeds.

## Part 3 — author a scenario

The authoring video starts from an empty disposable workspace and builds the
committed
[`campus_rumor`](https://github.com/sandbox-social/silisocs/tree/main/scenarios/campus_rumor)
example through Studio. It edits the same five YAML surfaces used by the CLI:
world, agents, simulation, environment, and evaluation. Preflight composes the
result before a real four-agent run, and the declared probes appear in the
finished run without any scenario-specific Studio code.

Run the resulting example directly:

```sh
uv run silisocs --config-path scenarios/campus_rumor/conf
```

## Part 4 — design a study

The study video uses
[`rumor_pressure_demo`](https://github.com/sandbox-social/silisocs/tree/main/experiments/studies/rumor_pressure_demo),
a two-condition by two-seed pilot over the bundled `misinformation` scenario.
Its ordinary study YAML defines the hypothesis and action-budget conditions;
its local `eval.py` follows the public evaluator contract and returns flat
metrics under `aggregated`.

```sh
uv run silisocs-study --study experiments/studies/rumor_pressure_demo plan
uv run silisocs-study --study experiments/studies/rumor_pressure_demo run --yes
```

## What this demo exercises

| Surface | Where |
|---|---|
| Scenario config + variants | `scenarios/misinformation/conf/` (`env/cta_*.yaml`) |
| Bundled analysis view | `conf/views/spread.yaml` |
| Probes (binary / rating / free-text) | `conf/eval.yaml` |
| Study fan-out + custom evaluator | `experiments/studies/misinformation_cta_demo/` |
| Scenario creation + declared probes | `scenarios/campus_rumor/conf/` |
| Study authoring + custom evaluation | `experiments/studies/rumor_pressure_demo/` |
| Interactive run control | `sim.engine.control` (injected by Studio) |
| HTTP control plane | `tests/e2e/test_studio_e2e_demo.py` drives the same flow headlessly |

The e2e test is the executable form of this page: it launches the scenario
through `POST /api/launch` with the offline `scripted` model provider, follows
the SSE job stream, and asserts the bundled view renders every panel. If this
tutorial drifts from reality, that test fails.

## Reproducing the videos

See `demo/README.md`. The pipeline is fully scripted (pty capture + a styled
terminal player + Playwright driving live Studio servers + ffmpeg assembly),
so all four videos can be reproduced after UI changes.
