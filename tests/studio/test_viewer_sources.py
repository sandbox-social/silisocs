"""The public viewer helpers: a viewer renders a ViewerSource, database optional."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI

from silisocs.environments.backends import viewer as viewer_module
from silisocs.environments.backends.base import VisualizerSpec
from silisocs.environments.backends.viewer import (
    ViewerSource,
    build_viewer_app,
    run_standalone,
)
from silisocs.studio.app import create_app
from silisocs.studio.viewers import run_viewers
from tests.studio._client import studio_client


def _snapshot_world(tmp_path: Path, monkeypatch) -> None:
    """An in-memory backend whose viewer reads the run directory, not a database."""
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "index.html").write_text("<p>market</p>", encoding="utf-8")
    (tmp_path / "snapshot_world.py").write_text(
        "import json\n"
        "from silisocs.environments.backends.base import BackendApp, VisualizerSpec\n"
        "from silisocs.environments.backends.viewer import build_viewer_app\n"
        f"TEMPLATES = {str(templates)!r}\n"
        "class World(BackendApp):\n"
        "    visualizer = VisualizerSpec(\n"
        "        app_factory='snapshot_world:create', requires_database=False\n"
        "    )\n"
        "    def name(self): return 'world'\n"
        "    def description(self): return 'world'\n"
        "def create(source):\n"
        "    def routes(app):\n"
        "        @app.get('/api/source')\n"
        "        def read():\n"
        "            return {'gm': source.game_master, 'db': source.database,\n"
        "                    'rows': (source.run_dir / 'action_events.jsonl').read_text()}\n"
        "    return build_viewer_app(title='w', template_dir=TEMPLATES, register_routes=routes)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))


def test_a_backend_without_a_database_gets_a_platform_viewer(tmp_path, monkeypatch):
    _snapshot_world(tmp_path, monkeypatch)
    run = tmp_path / "demo" / "run-1"
    run.mkdir(parents=True)
    (run / "action_events.jsonl").write_text('{"label": "buy"}\n', encoding="utf-8")
    (run / "run_manifest.json").write_text(
        json.dumps(
            {
                "status": "success",
                "scenario": "demo",
                "game_masters": [
                    {
                        "name": "market",
                        "backend_type": "snapshot_world",
                        "backend_class_path": "snapshot_world.World",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    [found] = run_viewers(run, installed_classes={"snapshot_world.World"})
    assert found.source == ViewerSource(run.resolve(), "market", "snapshot_world", None)

    app = create_app(tmp_path, state_dir=tmp_path / "state", repo_root=tmp_path)
    monkeypatch.setattr(
        "silisocs.studio.routes.viewers.installed_backend_classes",
        lambda state: {"snapshot_world.World"},
    )
    with studio_client(app) as client:
        started = client.post("/api/viewers/demo/run-1/snapshot_world").json()
        assert started["mode"] == "embedded"
        assert client.get(started["url"]).text == "<p>market</p>"
        payload = client.get(f"{started['url']}api/source").json()
    assert payload == {"gm": "market", "db": None, "rows": '{"label": "buy"}\n'}


def test_a_database_viewer_is_not_offered_without_its_database(tmp_path):
    (tmp_path / "run_manifest.json").write_text(
        json.dumps({"status": "success", "game_masters": [{"backend_type": "twitter_like"}]}),
        encoding="utf-8",
    )
    assert run_viewers(tmp_path) == []
    with pytest.raises(ValueError, match="needs a database"):
        ViewerSource(tmp_path, "gm", "twitter_like").require_database()


def test_build_viewer_app_serves_the_shared_view_stack(tmp_path):
    from fastapi.testclient import TestClient

    (tmp_path / "index.html").write_text("ok", encoding="utf-8")
    closed: list[bool] = []
    app = build_viewer_app(
        title="t",
        template_dir=tmp_path,
        register_routes=lambda app: None,
        on_close=lambda: closed.append(True),
    )
    with TestClient(app) as client:
        script = client.get("/assets/viewer.js").text
    assert all(name in script for name in ("function showView", "function goBack", "setViewHome"))
    assert closed == [True]


def test_run_standalone_reads_the_database_and_port_from_the_spec(tmp_path, monkeypatch):
    served: dict[str, Any] = {}
    fake_uvicorn = types.SimpleNamespace(
        run=lambda app, host, port: served.update(app=app, host=host, port=port)
    )
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    built: list[ViewerSource] = []

    def factory(source: ViewerSource) -> FastAPI:
        built.append(source)
        return FastAPI()

    monkeypatch.setattr(viewer_module, "load_viewer_factory", lambda spec: factory)
    spec = VisualizerSpec(
        env_var="LAB_DB", default_port=9010, port_env="LAB_PORT", app_factory="x:y"
    )
    monkeypatch.setenv("LAB_DB", str(tmp_path / "lab.db"))
    monkeypatch.setenv("LAB_PORT", "9123")

    run_standalone(spec)
    assert served["port"] == 9123 and served["host"] == "127.0.0.1"
    assert built == [ViewerSource(run_dir=tmp_path, database=tmp_path / "lab.db")]

    monkeypatch.delenv("LAB_PORT")
    run_standalone(spec)
    assert served["port"] == 9010
    monkeypatch.delenv("LAB_DB")
    with pytest.raises(SystemExit, match="LAB_DB"):
        run_standalone(spec)


def test_run_standalone_derives_the_game_master_from_the_run_manifest(tmp_path, monkeypatch):
    """Per-GM layout: the run dir is the manifest's folder, the GM its database's record."""
    served: dict[str, Any] = {}
    monkeypatch.setitem(
        sys.modules, "uvicorn", types.SimpleNamespace(run=lambda app, host, port: None)
    )
    monkeypatch.setattr(
        viewer_module, "load_viewer_factory", lambda spec: lambda source: served.update(s=source)
    )
    (tmp_path / "south").mkdir()
    (tmp_path / "south" / "twitter_like.db").write_bytes(b"")
    (tmp_path / "run_manifest.json").write_text(
        json.dumps(
            {
                "game_masters": [
                    {"name": "north", "backend_type": "reddit_like", "database": "n.db"},
                    {
                        "name": "south",
                        "backend_type": "twitter_like",
                        "database": "south/twitter_like.db",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    spec = VisualizerSpec(env_var="LAB_DB", default_port=9010, app_factory="x:y")
    monkeypatch.setenv("LAB_DB", str(tmp_path / "south" / "twitter_like.db"))
    run_standalone(spec)
    root = tmp_path.resolve()
    assert served["s"] == ViewerSource(
        root, "south", "twitter_like", root / "south" / "twitter_like.db"
    )

    # A database-less viewer renders the run directory it is pointed at.
    monkeypatch.delenv("LAB_DB")
    in_memory = VisualizerSpec(default_port=9010, app_factory="x:y", requires_database=False)
    with pytest.raises(SystemExit, match="SILISOCS_VIEWER_RUN_DIR"):
        run_standalone(in_memory)
    monkeypatch.setenv("SILISOCS_VIEWER_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("SILISOCS_VIEWER_GAME_MASTER", "north")
    run_standalone(in_memory)
    assert served["s"] == ViewerSource(root, "north", "reddit_like", root / "n.db")
    monkeypatch.setenv("SILISOCS_VIEWER_GAME_MASTER", "west")
    with pytest.raises(SystemExit, match="west"):
        run_standalone(in_memory)


def test_viewer_source_imports_without_the_studio_extra() -> None:
    """Backends can import ViewerSource on a core install (no fastapi/jinja)."""
    import subprocess

    code = (
        "import sys, builtins\n"
        "real = builtins.__import__\n"
        "def guard(name, *a, **k):\n"
        "    if name.split('.')[0] in {'fastapi', 'jinja2', 'starlette'}:\n"
        "        raise ImportError(name)\n"
        "    return real(name, *a, **k)\n"
        "builtins.__import__ = guard\n"
        "from silisocs.environments.backends.viewer_source import ViewerSource\n"
        "print(ViewerSource.__name__)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert viewer_module.ViewerSource is ViewerSource
