"""The programmatic run API: compose_config + run_simulation, no Hydra CLI.

The notebook/orchestrator contract: compose a config in-process, run it to a
caller-chosen output directory, and load the artifacts back — no subprocess,
no ``@hydra.main`` context, no ``sys.argv`` preprocessing.
"""

from __future__ import annotations

from silisocs import compose_config, load_run, run_simulation


def test_run_simulation_runs_in_process_and_returns_the_run_dir(tmp_path):
    cfg = compose_config(
        overrides=[
            "num_agents=2",
            "num_steps=1",
            "sim.llm.provider=scripted",
            "sim.max_concurrent_actions=2",
        ]
    )

    run_dir = run_simulation(cfg, output_dir=tmp_path / "nb_run")

    assert run_dir == (tmp_path / "nb_run").resolve()
    artifact = load_run(run_dir)
    assert artifact.status == "success"
    assert artifact.num_agents == 2
    assert (run_dir / "run_events.jsonl").is_file()


def test_run_simulation_without_output_dir_outside_hydra_is_a_clear_error(tmp_path):
    import pytest

    cfg = compose_config(overrides=["num_agents=2", "num_steps=1", "sim.llm.provider=scripted"])

    with pytest.raises(ValueError, match="output_dir"):
        run_simulation(cfg)


def test_compose_config_overrides_beat_scenario_flat_files():
    """A caller's override must survive the scenario's flat sim.yaml merge —
    and the scenario selection must not leak into later composes/runs.
    """
    import os

    from silisocs.runtime.configuration.external import merge_external_group_overrides

    cfg = compose_config(
        scenario="misinformation", overrides=["sim.tool_calling.mode=none", "num_steps=1"]
    )
    assert cfg.sim.tool_calling.mode == "none"
    assert cfg.scenario_name == "misinformation"

    # The run-time merge is a no-op now (selection cleared after compose), so
    # run_simulation cannot revert the override...
    assert merge_external_group_overrides(cfg).sim.tool_calling.mode == "none"
    assert os.environ.get("SILISOCS_EXTERNAL_CONFIG_DIRS", "") == ""
    # ...and a later compose without a scenario is untouched by the earlier one.
    assert compose_config(overrides=["num_steps=1"]).scenario_name == "default"


def test_a_scenario_slot_naming_another_class_drops_the_inherited_params(tmp_path, monkeypatch):
    """The base env's social initializer has ``graph`` params; a compose takes ``parts``."""
    from omegaconf import OmegaConf

    from silisocs.runtime.configuration.external import merge_external_group_overrides

    (tmp_path / "env.yaml").write_text(
        "gm:\n"
        "  components:\n"
        "    initialize: {built_in: compose, params: {parts: [{built_in: social_media}]}}\n"
        "    observe: {built_in: timeline_every_turn, params: {timeline_posts: 3}}\n",
        encoding="utf-8",
    )
    base = compose_config(overrides=["num_steps=1"])
    monkeypatch.setenv("SILISOCS_EXTERNAL_CONFIG_DIRS", str(tmp_path))
    assert "graph" in base.env.gm.components.initialize.params
    inherited_observe = OmegaConf.to_container(base.env.gm.components.observe.params)

    merged = merge_external_group_overrides(base, value_overrides=[])
    components = merged.env.gm.components
    assert OmegaConf.to_container(components.initialize.params) == {
        "parts": [{"built_in": "social_media"}]
    }
    # The same class keeps merging over the inherited params.
    assert components.observe.params.timeline_posts == 3
    assert isinstance(inherited_observe, dict)
    assert set(inherited_observe) <= set(components.observe.params)


def test_a_scenario_naming_another_backend_type_drops_the_inherited_params(tmp_path, monkeypatch):
    """The base env describes its Twitter-like backend; a market must not inherit that."""
    from silisocs.runtime.configuration.external import merge_external_group_overrides

    (tmp_path / "env.yaml").write_text("gm: {backend: {type: resource_market}}\n", "utf-8")
    base = compose_config(overrides=["num_steps=1"])
    monkeypatch.setenv("SILISOCS_EXTERNAL_CONFIG_DIRS", str(tmp_path))
    assert "Twitter" in base.env.gm.backend.params.app_description

    merged = merge_external_group_overrides(base, value_overrides=[])
    assert merged.env.gm.backend.params is None

    # Naming the same type again keeps merging over the inherited params.
    (tmp_path / "env.yaml").write_text("gm: {backend: {type: twitter_like}}\n", "utf-8")
    monkeypatch.delenv("SILISOCS_EXTERNAL_CONFIG_DIRS")
    fresh = compose_config(overrides=["num_steps=1"])
    monkeypatch.setenv("SILISOCS_EXTERNAL_CONFIG_DIRS", str(tmp_path))
    kept = merge_external_group_overrides(fresh, value_overrides=[])
    assert "Twitter" in kept.env.gm.backend.params.app_description


def test_a_dropped_params_block_is_never_resolved(tmp_path, monkeypatch):
    from omegaconf import OmegaConf

    from silisocs.runtime.configuration.external import merge_external_group_overrides

    (tmp_path / "env.yaml").write_text(
        "gm: {components: {observe: {built_in: app_observation}}}\n", encoding="utf-8"
    )
    base = OmegaConf.create(
        {
            "env": {
                "gm": {
                    "components": {
                        "observe": {
                            "built_in": "timeline_every_turn",
                            "params": {"token": "${oc.env:SILISOCS_NOPE}"},
                        }
                    }
                }
            }
        }
    )
    monkeypatch.setenv("SILISOCS_EXTERNAL_CONFIG_DIRS", str(tmp_path))
    merged = merge_external_group_overrides(base, value_overrides=[])
    assert merged.env.gm.components.observe.params is None


def test_a_compose_initialize_slot_builds_on_one_backend(tmp_path):
    """``compose`` is a built-in of every lifecycle role, with one backend or several."""
    cfg = compose_config(overrides=["num_agents=2", "num_steps=1", "sim.llm.provider=scripted"])
    graph = cfg.env.gm.components.initialize.params
    cfg.env.gm.components.initialize = {
        "built_in": "compose",
        "params": {"parts": [{"built_in": "social_media", "params": graph}]},
    }
    out = run_simulation(cfg, output_dir=tmp_path / "run")
    assert (out / "run_manifest.json").is_file()
