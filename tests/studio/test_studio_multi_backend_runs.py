"""Studio reads a run whose game master has several backends, two of one type.

One scripted run (built once): a town game master over two twitter feeds, ``north``
and ``south``, and a DM channel. Every run page, view, panel and exploration query
serves it, and the two feeds stay apart wherever Studio offers a backend.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from omegaconf import OmegaConf

from tests.studio._client import studio_client

pytest.importorskip("fastapi")

_SCRIPT = [
    {"name": "north__create_tweet", "arguments": {"status": "north news"}},
    {"name": "north__create_tweet", "arguments": {"status": "more north news"}},
    {"name": "south__create_tweet", "arguments": {"status": "south news"}},
    {"name": "dm__SEND_MESSAGE", "arguments": {"recipient": "Alex", "text": "hi"}},
]


def _compose(*parts: dict[str, Any]) -> dict[str, Any]:
    return {"built_in": "compose", "params": {"parts": list(parts)}}


@pytest.fixture(scope="module")
def town_run(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from silisocs import compose_config, run_simulation

    root = tmp_path_factory.mktemp("outputs")
    cfg = compose_config(overrides=["num_agents=2", "num_steps=2", "sim.llm.provider=scripted"])
    OmegaConf.set_struct(cfg, False)
    for persona in cfg.agents.persona_pipeline.classes.values():
        persona.class_path = "silisocs.agents.harness.fake.FakeHarnessAgent"
        persona.params = {**(persona.get("params") or {}), "script": _SCRIPT}
    cfg.env.gm = {
        "name": "town",
        "backend": None,
        "backends": {
            "north": {"type": "twitter_like"},
            "south": {"type": "twitter_like"},
            "dm": {"type": "messaging"},
        },
        "components": {
            "resolve": {"built_in": "tool_calling"},
            "observe": _compose(
                {"backend": "north", "built_in": "timeline_every_turn"},
                {"backend": "south", "built_in": "timeline_every_turn"},
                {"backend": "dm"},
            ),
        },
    }
    cfg.eval.probes.probes = {}
    OmegaConf.set_struct(cfg, True)
    run_simulation(cfg, output_dir=root / "town")
    return root


@pytest.fixture(scope="module")
def client(town_run: Path) -> Any:
    from silisocs.studio.app import create_app

    app = create_app(town_run, state_dir=town_run / "_state", repo_root=town_run)
    return studio_client(app)


def test_every_run_page_view_and_panel_serves_the_run(client: Any) -> None:
    for tab in ("overview", "watch", "platform", "analyze", "config", "logs"):
        assert client.get(f"/runs/town?tab={tab}").status_code == 200, tab
    for view in client.get("/api/views").json()["items"]:
        if view.get("scope", "run") == "run":
            assert client.get(f"/api/runs/town/views/{view['name']}").status_code == 200
    for panel in client.get("/api/panels").json()["items"]:
        if panel["scope"] == "run":
            response = client.get(f"/api/runs/town/panels/{panel['name']}")
            assert response.status_code in (200, 409), (panel["name"], response.text)
    for query in ("events", "entities", "series", "relationships", "evidence", "story"):
        assert client.get(f"/api/explore/runs/town/{query}").status_code == 200, query
    assert client.get("/explore/run/town").status_code == 200
    assert client.get("/api/runs/town/report").status_code == 200


def test_two_feeds_of_one_type_are_offered_by_name(client: Any) -> None:
    capabilities = client.get("/api/explore/runs/town/capabilities").json()
    assert capabilities["backend_types"] == ["twitter_like", "messaging"]
    assert capabilities["environments"] == ["town.north", "town.south", "town.dm"]
    analyze = client.get("/runs/town?tab=analyze&view=content").text
    assert '<option value="town.south"' in analyze
    explore = client.get("/explore/run/town").text
    assert '<option value="town.north"' in explore


def _posts(client: Any, backend: str) -> int:
    figure = client.get(f"/api/runs/town/panels/behavior_breakdown?backend_type={backend}").json()[
        "output"
    ]["figure"]
    return sum(sum(trace["y"]) for trace in figure["data"] if trace["name"] == "Creates Content")


def test_the_environment_filter_tells_the_feeds_apart(client: Any) -> None:
    # Two agents over two steps: two north posts and one south post per turn.
    assert (_posts(client, "town.north"), _posts(client, "town.south")) == (8, 4)
    # A backend type still selects every backend of that type.
    assert _posts(client, "twitter_like") == 12

    events = client.get("/api/explore/runs/town/events?backend_type=town.south&limit=200")
    items = events.json()["items"]
    assert items and {item["environment"] for item in items} == {"town.south"}
    assert {item["label"] for item in items if item["actor"] != "system"} >= {"post"}


def test_each_feed_has_its_own_viewer(client: Any) -> None:
    capabilities = client.get("/api/explore/runs/town/capabilities").json()
    assert capabilities["viewer_backends"] == ["town.north", "town.south"]
    counts = {}
    for key in capabilities["viewer_backends"]:
        started = client.post(f"/api/viewers/town/{key}")
        assert started.status_code == 200, started.text
        stats = client.get(started.json()["url"] + "api/stats")
        counts[key] = json.loads(stats.text)["post_count"]
    assert counts == {"town.north": 8, "town.south": 4}
