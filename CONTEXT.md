# Silisocs Domain Language

Terms are defined once in [docs/glossary.md](docs/glossary.md); architecture
contracts live in [AGENTS.md](AGENTS.md). This file only records the words
contributors should avoid, so code, docs, and reviews use one vocabulary.

| Say | Avoid |
|---|---|
| Agent | entity, player, "Concordia agent" |
| Agent Builder (returns specs, not live agents) | agent factory, prefab |
| Game Master (one backend, typed component slots) | GM-as-agent, simulator object |
| Game Master component | Concordia lifecycle component, `pre_act` / `post_act` |
| Backend (`BackendApp`; `SocialBackendApp` for timeline/recsys) | "app" for the whole environment |
| Engine (owns the loop and the three startup phases) | simulation object, runner |
| Turn policy | action chunk |
| Probe (one in-run measurement) | "probe" for every evaluation form |
| Checkpoint source run | passing individual checkpoint files as resume inputs |
| Compatibility adapter (`compat: concordia`, opt-in) | fallback, normal runtime path |
