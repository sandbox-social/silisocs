"""The composer writes, and runs, a game master with several backends."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from silisocs.studio.form_providers import configured_backends
from silisocs.studio.forms import (
    ScenarioRepository,
    compose_files,
    materialize_form_schema,
    preflight_payload,
    run_choice_provider,
)

_TOWN = {
    "feed": {"type": "twitter_like"},
    "market": {"type": "resource_market"},
    "dm": {"type": "messaging"},
}


def _files(sim: str = "llm:\n  provider: scripted\n") -> dict[str, str]:
    return {
        "world/default.yaml": yaml.safe_dump(
            {
                "scenario_name": "town",
                "num_agents": 2,
                "num_steps": 2,
                "seed": 1,
                "output_dir": "",
                "setting": {"name": "Town", "background": ["A small town."]},
                "event": {"name": "Market day", "context": "The market opens."},
            }
        ),
        "sim.yaml": sim,
        "env.yaml": "gm:\n  backend:\n    type: twitter_like\n",
    }


def _env(composed: dict[str, str]) -> dict:
    return yaml.safe_load(composed["env.yaml"])


def test_the_form_offers_every_backend_and_run_setting() -> None:
    keys = {field["key"] for field in materialize_form_schema(_files())["fields"]}
    assert {
        "env.gm.backends",
        "sim.action_mode",
        "sim.tool_calling.mode",
        "env.gm.components.action_prompt.params.action_prompt",
        "env.gm.components.observe.params",
        "sim.initialization.simulation",
        "world.interventions",
    } <= keys


def test_listing_backends_composes_each_backends_own_components() -> None:
    composed = compose_files(_files(), {"env.gm.backends": _TOWN})

    gm = _env(composed)["gm"]
    assert gm["backend"] is None

    def parts(role: str) -> list[dict]:
        slot = gm["components"][role]
        assert (slot["built_in"], slot["class_path"]) == ("compose", None)
        return slot["params"]["parts"]

    # The social feed gets its social built-in (with the base env's graph); the
    # others their own hooks.
    initialize = parts("initialize")
    assert initialize[0]["backend"] == "feed"
    assert initialize[0]["built_in"] == "social_media"
    assert initialize[0]["params"]["graph"]["network_type"] == "barabasi_albert"
    assert initialize[1:] == [{"backend": "market"}, {"backend": "dm"}]
    assert parts("observe")[0] == {"backend": "feed", "built_in": "timeline_every_turn"}
    # The base env computes no recommender (default_recsys_type: null).
    assert parts("update") == [
        {"backend": "feed", "built_in": "social_recommendation"},
        {"backend": "market"},
        {"backend": "dm"},
    ]
    # The packaged tool calling needs its resolve; the social prompt is cleared.
    assert gm["components"]["resolve"]["built_in"] == "tool_calling"
    assert gm["components"]["action_prompt"]["params"] is None
    assert yaml.safe_load(composed["sim.yaml"])["action_mode"] == "generic"


def test_a_draft_without_social_backends_gets_the_neutral_defaults() -> None:
    composed = compose_files(
        _files(), {"env.gm.backends": {"a": {"type": "resource_market"}, "b": _TOWN["dm"]}}
    )
    neutral = {"class_path": None, "params": None}
    components = _env(composed)["gm"]["components"]
    for role, built_in in {
        "initialize": "app_initialize",
        "observe": "app_observation",
        "update": "app_update",
    }.items():
        assert components[role] == {"built_in": built_in, **neutral}


def test_preflight_wants_two_backends_or_backend() -> None:
    result = preflight_payload(
        compose_files(_files(), {"env.gm.backends": {"m": {"type": "resource_market"}}})
    )
    assert {"env.gm.backends"} == {
        item["path"] for item in result["findings"] if item["severity"] == "error"
    }
    assert preflight_payload(compose_files(_files(), {"env.gm.backends": _TOWN}))["ok"]


def test_editing_backends_keeps_an_authored_slot_and_clearing_restores_one() -> None:
    files = _files()
    files["env.yaml"] = yaml.safe_dump(
        {"gm": {"components": {"observe": {"built_in": "compose", "params": {"parts": []}}}}}
    )
    composed = compose_files(files, {"env.gm.backends": _TOWN})
    assert _env(composed)["gm"]["components"]["observe"] == {
        "built_in": "compose",
        "params": {"parts": []},
    }
    # Back to one backend: the composer's own slots and the null backend go.
    cleared = _env(compose_files(composed, {"env.gm.backends": {}}))["gm"]
    assert "backends" not in cleared
    assert "backend" not in cleared
    assert set(cleared["components"]) == {"observe"}


def test_choices_follow_the_listed_backends() -> None:
    composed = compose_files(_files(), {"env.gm.backends": _TOWN})
    assert [(name, kind) for name, kind, _ in configured_backends(composed)] == [
        ("feed", "twitter_like"),
        ("market", "resource_market"),
        ("dm", "messaging"),
    ]
    market_only = compose_files(
        _files(), {"env.gm.backends": {"m": {"type": "resource_market"}, "d": _TOWN["dm"]}}
    )
    # The union: the feed brings panels the market alone cannot feed.
    assert set(run_choice_provider("panel.catalog", market_only)) < set(
        run_choice_provider("panel.catalog", composed)
    )


def test_a_select_left_on_default_inherits_the_key() -> None:
    files = _files(sim="tool_calling:\n  mode: none\n")
    composed = compose_files(files, {"sim.tool_calling.mode": ""})
    assert "mode" not in (yaml.safe_load(composed["sim.yaml"])["tool_calling"] or {})


@pytest.mark.parametrize(
    ("backends", "tool_calling"),
    [
        (_TOWN, "single"),
        (_TOWN, "none"),
        ({"a": {"type": "resource_market"}, "b": {"type": "messaging"}}, "none"),
    ],
)
def test_a_composed_multi_backend_scenario_runs(
    tmp_path: Path, backends: dict, tool_calling: str
) -> None:
    from silisocs.runtime.execution.session import compose_config, run_simulation

    sim = f"llm:\n  provider: scripted\ntool_calling:\n  mode: {tool_calling}\n"
    composed = compose_files(
        _files(sim),
        {
            "env.gm.backends": backends,
            "world.interventions": [
                {
                    "at_step": 1,
                    "actions": [
                        {"kind": "inject_post", "author": "Mayor", "text": "Hi", "backend": "feed"}
                    ],
                }
            ]
            if "feed" in backends
            else None,
        },
    )
    ScenarioRepository(tmp_path).save("town", composed)
    cfg = compose_config(
        scenario=tmp_path / "town" / "conf",
        overrides=["sim.llm.provider=scripted", "sim.max_concurrent_actions=2"],
    )
    out = run_simulation(cfg, output_dir=tmp_path / "run")
    manifest = json.loads((Path(out) / "run_manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "success"
    assert {gm["name"] for gm in manifest["game_masters"]} >= {
        f"{cfg.env.gm.name}.{name}" for name in backends
    }
    if "feed" in backends:
        run = Path(out)
        rows = [
            json.loads(line)
            for line in (run / "action_events.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        # The feed was set up socially (its follow graph), and the injected post
        # landed on it at its step.
        assert any(row["label"] == "init_follow" for row in rows)
        assert any(row["source_user"] == "Mayor" and row["episode"] == 1 for row in rows)
        # The feed's timeline observe ran: each agent saw it every step.
        seen = [
            json.loads(line)
            for line in (run / "exposure_events.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert {row["episode"] for row in seen} == {0, 1}
