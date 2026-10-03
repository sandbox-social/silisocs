"""Studio serves backend platform viewers in-process, same-origin.

A viewer is an ASGI app declared by its backend (``VisualizerSpec.app_factory``)
and mounted inside Studio, so it is ready the moment the page asks for it. The
subprocess launch plan stays for viewers that are not ASGI apps.
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from silisocs.environments.backends.twitter_like.engine import TwitterLikePlatform
from silisocs.environments.backends.twitter_like.visualizer.server import create_viewer_app
from silisocs.environments.backends.viewer import ViewerSource
from silisocs.studio import viewers as viewers_module
from silisocs.studio.app import create_app
from tests.studio._client import studio_client


def _seed_twitter_db(path, usernames):
    """Build a real twitter-like database with one user per name."""
    platform = TwitterLikePlatform(str(path), use_queue=False)
    try:
        for username in usernames:
            platform.create_user(username, bio=f"{username} bio")
    finally:
        platform.shutdown()
    return path


def _source(database):
    return ViewerSource(run_dir=database.parent, backend_type="twitter_like", database=database)


def _make_run(root, name="demo/run-1", usernames=("alice",)):
    run = root / name
    run.mkdir(parents=True)
    _seed_twitter_db(run / "twitter_like.db", usernames)
    (run / "run_manifest.json").write_text(
        json.dumps(
            {
                "status": "success",
                "scenario": name.split("/")[0],
                "game_masters": [
                    {
                        "name": "social",
                        "backend_type": "twitter_like",
                        "database": "twitter_like.db",
                    }
                ],
            }
        )
    )
    return run


def test_viewer_factory_isolates_apps_per_database(tmp_path):
    """Each app reads only the database it was built for."""
    first = create_viewer_app(_source(_seed_twitter_db(tmp_path / "a.db", ["alice", "bob"])))
    second = create_viewer_app(_source(_seed_twitter_db(tmp_path / "b.db", ["carol"])))

    with TestClient(first) as client:
        assert client.get("/api/stats").json()["user_count"] == 2
    with TestClient(second) as client:
        names = [user["username"] for user in client.get("/api/users").json()["users"]]
        assert names == ["carol"]


def test_viewer_factory_lifespan_closes_the_database(tmp_path, monkeypatch):
    db = _seed_twitter_db(tmp_path / "a.db", ["alice"])  # seed before spying
    closed = []
    monkeypatch.setattr(TwitterLikePlatform, "shutdown", lambda self: closed.append(True))

    with TestClient(create_viewer_app(_source(db))) as client:
        client.get("/api/stats")
    # The standalone server relies on lifespan to release the connection.
    assert closed == [True]


def _app(tmp_path):
    return create_app(tmp_path, state_dir=tmp_path / "state", repo_root=tmp_path)


def _mount(client, run_id="demo/run-1", backend="twitter_like"):
    """Start a viewer through the token-gated route, as the Platform tab does."""
    response = client.post(f"/api/viewers/{run_id}/{backend}")
    assert response.status_code == 200, response.text
    return response.json()["url"]


def test_studio_serves_mounted_viewer_pages_and_apis(tmp_path):
    _make_run(tmp_path, usernames=["alice", "bob"])
    with studio_client(_app(tmp_path)) as c:
        base = _mount(c)
        index = c.get(base)
        assert index.status_code == 200
        # Relative asset paths are what let one app serve at / and under a mount.
        assert 'href="assets/design.css"' in index.text

        assert c.get(f"{base}api/stats").json()["user_count"] == 2
        css = c.get(f"{base}assets/design.css")
        assert css.status_code == 200
        assert css.headers["cache-control"] == "public, max-age=86400"
        assert "@font-face" in css.text
        assert "NaNs" not in css.text

        script = c.get(f"{base}assets/viewer.js")
        assert script.status_code == 200
        assert "function viewerIcon" in script.text

        font = c.get(f"{base}assets/manrope.woff2")
        assert font.status_code == 200
        assert font.headers["content-type"].startswith("font/woff2")


def test_a_viewer_capability_is_minted_by_the_token_gated_route(tmp_path):
    """The sandboxed iframe has no Studio cookie: its capability authorizes reads only."""
    _make_run(tmp_path)
    app = _app(tmp_path)
    base = _mount(studio_client(app))
    assert base == _mount(studio_client(app))  # one capability per viewer
    anonymous = TestClient(app, base_url="http://127.0.0.1")

    # The sandboxed page is an opaque origin: its fetches carry `Origin: null`.
    stats = anonymous.get(f"{base}api/stats", headers={"origin": "null"})
    assert stats.status_code == 200
    # The opaque-origin sandbox can only read responses that allow it.
    assert stats.headers["access-control-allow-origin"] == "*"
    assert anonymous.post(f"{base}api/stats").status_code == 401  # only GET/HEAD are exempt
    assert studio_client(app).post(f"{base}api/stats").status_code == 405  # read-only
    assert anonymous.post("/api/viewers/demo/run-1/twitter_like").status_code == 401


def test_an_unknown_capability_does_no_work_at_all(tmp_path, monkeypatch):
    """No filesystem or import happens for a capability Studio never minted."""
    _make_run(tmp_path)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("resolved a viewer for an unminted capability")

    # Build the app first: its routers bind these names at import, and a patch
    # active during that first import would leak into later tests.
    app = _app(tmp_path)
    monkeypatch.setattr(viewers_module, "run_viewers", forbidden)
    monkeypatch.setattr(viewers_module, "load_viewer_factory", forbidden)
    anonymous = TestClient(app, base_url="http://127.0.0.1")

    for path in ("/viewers/deadbeef/demo/run-1/twitter_like/", "/viewers/x/", "/viewers/"):
        assert anonymous.get(path).status_code == 404, path


def test_mounted_viewer_redirects_to_trailing_slash_keeping_query(tmp_path):
    _make_run(tmp_path)
    with studio_client(_app(tmp_path)) as c:
        base = _mount(c)
        response = c.get(f"{base.rstrip('/')}?theme=dark", follow_redirects=False)
        assert response.status_code == 307
        assert response.headers["location"] == f"{base}?theme=dark"


def test_starting_a_viewer_404s_for_unknown_run_or_backend(tmp_path):
    _make_run(tmp_path)
    with studio_client(_app(tmp_path)) as c:
        assert c.post("/api/viewers/demo/run-1/reddit_like").status_code == 404
        assert c.post("/api/viewers/demo/absent/twitter_like").status_code == 404


def test_studio_builds_each_viewer_once_and_closes_it_on_shutdown(tmp_path, monkeypatch):
    _make_run(tmp_path)
    built = []
    resolve_factory = viewers_module.load_viewer_factory  # before patching the name

    def counting_factory(spec):
        factory = resolve_factory(spec)
        assert factory is not None

        def build(source):
            built.append(source)
            return factory(source)

        return build

    monkeypatch.setattr(viewers_module, "load_viewer_factory", counting_factory)
    app = _app(tmp_path)
    closed = []
    with studio_client(app) as c:
        base = _mount(c)
        c.get(f"{base}api/stats")
        c.get(f"{base}api/users")
        assert len(built) == 1  # cached across requests
        for viewer in app.state.studio.viewers._apps.values():
            viewer.state.close_viewer = lambda: closed.append(True)
    assert closed == [True]  # Studio's lifespan releases mounted connections


def test_start_viewer_negotiates_embedded_mode_without_a_job(tmp_path):
    _make_run(tmp_path)
    app = _app(tmp_path)
    with studio_client(app) as c:
        payload = c.post("/api/viewers/demo/run-1/twitter_like").json()
    assert payload["mode"] == "embedded"
    assert payload["url"].startswith("/viewers/") and payload["url"].endswith("/")
    # An in-process viewer needs no process: nothing was queued.
    assert [job for job in app.state.studio.jobs.store.list() if job.kind == "viewer"] == []


def test_start_viewer_falls_back_to_a_subprocess_for_non_asgi_visualizers(tmp_path, monkeypatch):
    """A backend without an app_factory keeps the launch-plan path."""
    (tmp_path / "legacy_world.py").write_text(
        "from silisocs.environments.backends.base import BackendApp, VisualizerSpec\n"
        "class World(BackendApp):\n"
        "    visualizer = VisualizerSpec('LEGACY_WORLD_DB', 'legacy.viewer', 9099)\n"
        "    def name(self): return 'world'\n"
        "    def description(self): return 'world'\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    run = tmp_path / "demo" / "run-2"
    run.mkdir(parents=True)
    (run / "state.sqlite").write_bytes(b"")
    (run / "run_manifest.json").write_text(
        json.dumps(
            {
                "status": "success",
                "scenario": "demo",
                "game_masters": [
                    {
                        "name": "world",
                        "backend_type": "legacy_world",
                        "backend_class_path": "legacy_world.World",
                        "database": "state.sqlite",
                    }
                ],
            }
        )
    )
    app = create_app(tmp_path, state_dir=tmp_path / "state", repo_root=tmp_path)
    with studio_client(app) as c:
        payload = c.post("/api/viewers/demo/run-2/legacy_world").json()
        assert payload["mode"] == "subprocess"
        assert payload["status_url"] == "/api/viewers/demo/run-2/legacy_world/status"
        status = c.get(payload["status_url"]).json()
        # The process cannot serve (the module is fictional); either it has not
        # bound yet or it already died — never "ready".
        assert status["state"] in {"starting", "failed"}


def test_viewer_status_reports_an_exited_process(tmp_path):
    from silisocs.studio.jobs import Job

    _make_run(tmp_path)
    app = create_app(tmp_path, state_dir=tmp_path / "state", repo_root=tmp_path)
    app.state.studio.jobs.store.insert(
        Job(
            id="dead-viewer",
            kind="viewer",
            status="failed",
            pid=None,
            created_at=0.0,
            started_at=0.0,
            ended_at=1.0,
            exit_code=1,
            scenario="demo/run-1:twitter_like",
            config_snapshot_path=None,
            output_dir=str(tmp_path / "demo" / "run-1"),
            log_path=str(tmp_path / "viewer.log"),
            parent_study=None,
            port=59999,
            command_json='["python", "-m", "legacy.viewer"]',
        )
    )
    with studio_client(app) as c:
        status = c.get("/api/viewers/demo/run-1/twitter_like/status").json()
    assert status["state"] == "failed"
    assert "code 1" in status["detail"]


def _two_gm_run(root):
    run = root / "demo" / "run-3"
    for gm, users in (("north", ["ann"]), ("south", ["sam", "sue"])):
        (run / gm).mkdir(parents=True)
        _seed_twitter_db(run / gm / "twitter_like.db", users)
    (run / "run_manifest.json").write_text(
        json.dumps(
            {
                "status": "success",
                "scenario": "demo",
                "game_masters": [
                    {
                        "name": gm,
                        "backend_type": "twitter_like",
                        "database": f"{gm}/twitter_like.db",
                    }
                    for gm in ("north", "south")
                ],
            }
        )
    )
    return run


def test_two_game_masters_of_one_backend_type_are_each_reachable(tmp_path):
    """Viewers are keyed by GM name when a backend type is shared (not the type)."""
    from silisocs.studio.viewers import find_viewer, run_viewers, viewer_keys

    run = _two_gm_run(tmp_path)
    viewers = run_viewers(run)
    assert viewer_keys(viewers) == ["north", "south"]
    assert find_viewer(viewers, "twitter_like") is None  # ambiguous, never a guess
    with studio_client(_app(tmp_path)) as c:
        south = c.get(_mount(c, "demo/run-3", "south") + "api/stats").json()
        north = c.get(_mount(c, "demo/run-3", "north") + "api/stats").json()
        assert c.post("/api/viewers/demo/run-3/twitter_like").status_code == 404
    assert (north["user_count"], south["user_count"]) == (1, 2)


def test_a_declared_viewer_factory_that_cannot_load_is_a_500_not_a_fallback(tmp_path, monkeypatch):
    from silisocs.environments.backends.base import VisualizerSpec
    from silisocs.environments.backends.viewer_source import (
        ViewerFactoryError,
        load_viewer_factory,
    )

    assert load_viewer_factory(VisualizerSpec(module="x")) is None  # none declared: quiet
    for bad in ("no_colon", "silisocs_nope_module:create", "json:nope", "json:__name__"):
        with pytest.raises(ViewerFactoryError, match=bad.split(":")[0]):
            load_viewer_factory(VisualizerSpec(app_factory=bad))

    (tmp_path / "broken_world.py").write_text(
        "from silisocs.environments.backends.base import BackendApp, VisualizerSpec\n"
        "class World(BackendApp):\n"
        "    visualizer = VisualizerSpec(\n"
        "        'BROKEN_DB', 'broken.viewer', 9098, app_factory='broken_viewer_mod:create'\n"
        "    )\n"
        "    def name(self): return 'world'\n"
        "    def description(self): return 'world'\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    run = tmp_path / "demo" / "run-4"
    run.mkdir(parents=True)
    (run / "state.sqlite").write_bytes(b"")
    (run / "run_manifest.json").write_text(
        json.dumps(
            {
                "status": "success",
                "scenario": "demo",
                "game_masters": [
                    {
                        "name": "world",
                        "backend_type": "broken_world",
                        "backend_class_path": "broken_world.World",
                        "database": "state.sqlite",
                    }
                ],
            }
        )
    )
    app = create_app(tmp_path, state_dir=tmp_path / "state", repo_root=tmp_path)
    with studio_client(app) as c:
        response = c.post("/api/viewers/demo/run-4/broken_world")
    assert response.status_code == 500
    assert "broken_viewer_mod:create" in response.text
    assert [job for job in app.state.studio.jobs.store.list() if job.kind == "viewer"] == []
