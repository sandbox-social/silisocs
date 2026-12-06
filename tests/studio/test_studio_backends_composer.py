"""The composer writes, and runs, a game master with several backends."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from silisocs.studio.compose import compose_files
from silisocs.studio.form_providers import configured_backends, materialize_form_schema
from silisocs.studio.form_schema import run_choice_provider
from silisocs.studio.preflight import preflight_payload
from silisocs.studio.scenario_repository import ScenarioRepository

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


def _set_part(composed: dict[str, str], role: str, backend: str, **changes: object) -> None:
    env = _env(composed)
    for part in env["gm"]["components"][role]["params"]["parts"]:
        if part["backend"] == backend:
            part.update(changes)
    composed["env.yaml"] = yaml.safe_dump(env, sort_keys=False)


def _parts(composed: dict[str, str], role: str) -> list[dict]:
    return _env(composed)["gm"]["components"][role]["params"]["parts"]


def test_editing_the_list_keeps_what_the_user_set_on_a_part() -> None:
    feed_and_market = {"feed": _TOWN["feed"], "market": _TOWN["market"]}
    composed = compose_files(_files(), {"env.gm.backends": feed_and_market})
    _set_part(composed, "observe", "feed", params={"timeline_posts": 3})
    _set_part(composed, "update", "feed", params={"update_every_n_steps": 5})
    observe = {
        "backend": "feed",
        "built_in": "timeline_every_turn",
        "params": {"timeline_posts": 3},
    }
    update = {
        "backend": "feed",
        "built_in": "social_recommendation",
        "params": {"update_every_n_steps": 5},
    }

    # Adding a backend appends its part; the hand-set parts stay as written.
    added = compose_files(composed, {"env.gm.backends": _TOWN})
    assert _parts(added, "observe") == [observe, {"backend": "market"}, {"backend": "dm"}]
    assert _parts(added, "update") == [update, {"backend": "market"}, {"backend": "dm"}]
    # Removing one drops only its part.
    removed = compose_files(added, {"env.gm.backends": {"feed": _TOWN["feed"], "dm": _TOWN["dm"]}})
    assert _parts(removed, "observe") == [observe, {"backend": "dm"}]
    assert _parts(removed, "update") == [update, {"backend": "dm"}]
    # Clearing the list reclaims only the composer's own slots; a hand-set one is
    # left for the runtime to report (its parts name the old backends).
    cleared = _env(compose_files(removed, {"env.gm.backends": {}}))["gm"]["components"]
    assert set(cleared) == {"observe", "update"}


def test_a_retyped_backend_gets_the_defaults_of_its_new_class() -> None:
    composed = compose_files(_files(), {"env.gm.backends": _TOWN})
    _set_part(composed, "observe", "dm", built_in="none")
    retyped = {**_TOWN, "feed": {"type": "resource_market"}}
    parts = _parts(compose_files(composed, {"env.gm.backends": retyped}), "observe")
    # The feed's social default follows its new class; the hand-set part stays.
    assert parts == [
        {"backend": "feed"},
        {"backend": "market"},
        {"backend": "dm", "built_in": "none"},
    ]
    # With no social member and nothing hand-set, the neutral default fits.
    plain = compose_files(_files(), {"env.gm.backends": _TOWN})
    components = _env(compose_files(plain, {"env.gm.backends": retyped}))["gm"]["components"]
    assert components["observe"] == {
        "built_in": "app_observation",
        "class_path": None,
        "params": None,
    }


def test_a_hand_written_compose_is_left_alone() -> None:
    composed = compose_files(_files(), {"env.gm.backends": _TOWN})
    env = _env(composed)
    # A part naming no backend runs on all of them: not a shape the composer writes.
    env["gm"]["components"]["observe"]["params"]["parts"].append(
        {"built_in": "timeline_every_turn"}
    )
    composed["env.yaml"] = yaml.safe_dump(env, sort_keys=False)
    written = env["gm"]["components"]["observe"]
    edited = compose_files(
        composed, {"env.gm.backends": {"feed": _TOWN["feed"], "dm": _TOWN["dm"]}}
    )
    assert _env(edited)["gm"]["components"]["observe"] == written


def test_an_explicit_action_mode_is_kept() -> None:
    sim = "llm:\n  provider: scripted\naction_mode: custom\n"
    composed = compose_files(_files(sim), {"env.gm.backends": _TOWN})
    # Not rewritten at all, so the author's document is unchanged byte for byte.
    assert composed["sim.yaml"] == sim
    assert compose_files(composed, {"env.gm.backends": {}})["sim.yaml"] == sim
    # A single backend's type edit swaps the social prompt component for the
    # generic one, so the social mode goes with it.
    retyped = compose_files(_files(sim), {"env.gm.backend.type": "resource_market"})
    assert yaml.safe_load(retyped["sim.yaml"])["action_mode"] == "generic"


def test_a_class_path_member_and_unknown_keys_survive_the_round_trip() -> None:
    files = _files("llm:\n  provider: scripted\nmystery: 1\n")
    files["env.yaml"] += "weird_key: {a: 1}\n"
    market = {"class_path": "silisocs.environments.backends.resource_market.ResourceMarketApp"}
    composed = compose_files(files, {"env.gm.backends": {"feed": _TOWN["feed"], "m": market}})
    assert _parts(composed, "observe")[1] == {"backend": "m"}
    _set_part(composed, "observe", "m", note="kept")
    edited = compose_files(composed, {"env.gm.backends": {**_TOWN, "m": market}})
    assert [part["backend"] for part in _parts(edited, "observe")] == ["feed", "m", "market", "dm"]
    assert {"backend": "m", "note": "kept"} in _parts(edited, "observe")
    cleared = compose_files(edited, {"env.gm.backends": {}})
    assert _env(cleared)["weird_key"] == {"a": 1}
    assert yaml.safe_load(cleared["sim.yaml"])["mystery"] == 1


def _errors(env: dict) -> dict[str, str]:
    """Preflight's error findings (path -> message) for a draft with this env.yaml."""
    files = {**_files(), "env.yaml": yaml.safe_dump(env)}
    findings = preflight_payload(files)["findings"]
    return {item["path"]: item["message"] for item in findings if item["severity"] == "error"}


def _market(**action_config: object) -> dict:
    return {"gm": {"backend": {"type": "resource_market", **action_config}}}


def test_preflight_reports_an_unknown_filter_action() -> None:
    errors = _errors(_market(enabled_actions=["produce_resource", "fly"]))
    assert "fly" in errors["env.gm.backend.enabled_actions"]


@pytest.mark.parametrize(
    ("action_config", "path"),
    [
        ({"enabled_actions": [], "excluded_actions": None}, "env.gm.backend.enabled_actions"),
        (
            {"enabled_actions": ["produce_resource"], "excluded_actions": ["produce_resource"]},
            "env.gm.backend.enabled_actions",
        ),
        ({"action_aliases": {"fly": "soar"}}, "env.gm.backend.action_aliases"),
        ({"action_aliases": 5}, "env.gm.backend.action_aliases"),
    ],
    ids=["empty_allow_list", "enabled_and_excluded", "alias_of_unknown_action", "alias_scalar"],
)
def test_preflight_reports_what_the_runtime_refuses_in_action_config(
    action_config: dict, path: str
) -> None:
    """The runtime's own alias/filter rules run, so preflight cannot drift from them."""
    assert path in _errors(_market(**action_config))


def test_preflight_accepts_a_filter_naming_a_configured_alias() -> None:
    """The runtime applies aliases before filters; a filter may name the alias."""
    errors = _errors(
        _market(action_aliases={"produce_resource": ["make"]}, enabled_actions=["make"])
    )
    assert not errors


def test_preflight_refuses_backends_beside_the_inherited_backend() -> None:
    """The base env group's backend survives the merge unless the draft nulls it."""
    errors = _errors({"gm": {"backends": _TOWN}})
    assert "either backend or backends" in errors["env.gm.backend"]
    assert not _errors({"gm": {"backend": None, "backends": _TOWN}})


def test_preflight_refuses_a_backend_name_the_runtime_refuses() -> None:
    errors = _errors({"gm": {"backend": None, "backends": {"Feed": _TOWN["feed"], **_TOWN}}})
    assert "lowercase" in errors["env.gm.backends"]
