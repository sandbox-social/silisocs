"""A run's scenario is looked up in every connected repository, not only the primary."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from silisocs.studio.app import create_app
from silisocs.studio.catalog import clear_discovery_cache
from silisocs.studio.routes.lookups import record_or_404, run_view_names, scenario_roots
from silisocs.studio.studies import planned_run_count
from tests.studio._client import studio_client


def _external_scenario(root: Path) -> Path:
    conf = root / "external" / "scenarios" / "far_world" / "conf"
    (conf / "world").mkdir(parents=True)
    (conf / "world" / "default.yaml").write_text(
        "# @package _global_\nscenario_name: far_world\nnum_steps: 7\n", encoding="utf-8"
    )
    (conf / "views").mkdir()
    (conf / "views" / "far_view.yaml").write_text(
        "view:\n  name: far_view\n  title: Far\n  scope: run\n  layout: rows\n"
        "  panels:\n  - built_in: health_summary\n",
        encoding="utf-8",
    )
    return root / "external"


def test_run_of_an_external_scenario_gets_its_views_baseline_and_command(
    tmp_path: Path,
) -> None:
    project = _external_scenario(tmp_path)
    outputs = tmp_path / "outputs"
    run = outputs / "far_world" / "run-1"
    run.mkdir(parents=True)
    (run / "run_manifest.json").write_text(
        json.dumps({"status": "success", "scenario": "far_world", "num_steps": 7}),
        encoding="utf-8",
    )
    clear_discovery_cache()
    app = create_app(
        outputs,
        state_dir=tmp_path / "state",
        repo_root=tmp_path / "main",
        scenario_repositories=(project,),
    )
    state = app.state.studio

    assert scenario_roots(state, "far_world") == [(project / "scenarios").resolve()]
    assert scenario_roots(state, "../far_world") == []
    artifact = record_or_404(state, "far_world/run-1").artifact
    assert "far_view" in run_view_names(state, artifact)

    page = studio_client(app).get("/runs/far_world/run-1?tab=config")
    assert page.status_code == 200
    conf_dir = project.resolve() / "scenarios" / "far_world" / "conf"
    assert f"--config-path {conf_dir}" in page.text
    assert "Changes from scenario baseline" in page.text


def _study(**overrides: object) -> dict:
    study: dict = {"run_defaults": {}}
    study.update(overrides)
    return study


def _condition_study(study: dict, *conditions: dict) -> dict:
    return {
        "study": study,
        "hypotheses": {
            "h1": {"conditions": {f"c{index}": cond for index, cond in enumerate(conditions)}}
        },
    }


def test_planned_run_count_honours_per_condition_scenarios_and_seeds() -> None:
    definition = _condition_study(
        _study(scenarios=["a", "b"], run_defaults={"seed_repeats": 2}),
        {},  # 2 scenarios x 2 repeats
        {"scenarios": ["only"], "seeds": [1, 2, 3]},  # 1 x 3
        {"seed": 9},  # 2 x 1
        {"seed_repeats": 4, "seed_start": 10},  # 2 x 4
        {"execution": {"mode": "reuse_existing"}, "reuse": {"runs": [{}, {}]}},  # 2 reused
    )

    assert planned_run_count(definition) == 4 + 3 + 2 + 8 + 2


def test_planned_run_count_falls_back_to_base_scenarios_then_run_default_scenario() -> None:
    base = _condition_study(_study(base_scenarios=["x", "y", "z"]), {})
    single = _condition_study(_study(run_defaults={"scenario": "solo", "seeds": [1, 2]}), {})
    broken = _condition_study(_study(), {"seeds": "not-a-list"})

    assert planned_run_count(base) == 3
    assert planned_run_count(single) == 2
    assert planned_run_count(broken) == 0
