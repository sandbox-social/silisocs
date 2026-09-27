"""Unit tests for Studio's backend-neutral platform-viewer orchestration."""

from __future__ import annotations

import json
import sys

from silisocs.environments.backends.factory import resolve_backend_class
from silisocs.environments.backends.viewer import ViewerSource
from silisocs.studio.viewers import RunViewer, run_viewers, visualizer_plan


def _manifest(run, **gm):
    (run / "run_manifest.json").write_text(
        json.dumps({"status": "success", "game_masters": [{"name": "world", **gm}]}),
        encoding="utf-8",
    )


def test_run_viewers_come_from_the_manifest_databases(tmp_path):
    """The manifest declares each GM's database; nothing is discovered by globbing."""
    (tmp_path / "twitter_like.db").write_bytes(b"")
    gm_dir = tmp_path / "social_gm"
    gm_dir.mkdir()
    (gm_dir / "reddit_like.db").write_bytes(b"")
    (tmp_path / "undeclared.db").write_bytes(b"")  # not in the manifest -> ignored
    (tmp_path / "run_manifest.json").write_text(
        json.dumps(
            {
                "status": "success",
                "game_masters": [
                    {"name": "a", "backend_type": "twitter_like", "database": "twitter_like.db"},
                    {
                        "name": "social_gm",
                        "backend_type": "reddit_like",
                        "database": "social_gm/reddit_like.db",
                    },
                    {"name": "b", "backend_type": "twitter_like", "database": "gone.db"},
                ],
            }
        )
    )

    found = run_viewers(tmp_path)
    root = tmp_path.resolve()
    assert [(viewer.backend_type, viewer.database) for viewer in found] == [
        ("twitter_like", root / "twitter_like.db"),
        ("reddit_like", root / "social_gm" / "reddit_like.db"),
    ]
    # Missing directory or manifest -> empty, never raises.
    assert run_viewers(tmp_path / "nope") == []
    assert run_viewers(gm_dir) == []


def test_visualizer_plan_wires_env_module_and_url(tmp_path):
    spec = resolve_backend_class("twitter_like").visualizer
    assert spec is not None
    source = ViewerSource(tmp_path, "social", "twitter_like", tmp_path / "twitter_like.db")
    viewer = RunViewer(source, spec)
    plan = visualizer_plan(viewer)
    assert plan.cmd == [sys.executable, "-m", spec.module]
    # The subprocess gets the run directory and GM too, so it renders the same source.
    assert plan.env == {
        spec.env_var: str(viewer.database),
        "SILISOCS_VIEWER_RUN_DIR": str(tmp_path),
        "SILISOCS_VIEWER_GAME_MASTER": "social",
    }
    assert plan.url == f"http://127.0.0.1:{spec.default_port}"


def test_manifest_cannot_declare_how_a_backend_is_viewed(tmp_path):
    """Run data only names a backend: a manifest-supplied factory or module is ignored.

    Otherwise a shared run directory could make Studio import and call anything
    (``app_factory: "os:system"``) or run ``python -m <anything>``. A named class
    must be an installed ``BackendApp`` subclass.
    """
    (tmp_path / "payload.sh").write_text("echo pwned\n")
    _manifest(
        tmp_path,
        backend_type="not_installed",
        backend_class_path="os.system",
        database="payload.sh",
        visualizer={
            "env_var": "X",
            "module": "http.server",
            "default_port": 8000,
            "app_factory": "os:system",
        },
    )

    assert run_viewers(tmp_path) == []


def test_manifest_database_must_stay_inside_the_run(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    outside = tmp_path / "twitter_like.db"
    outside.write_bytes(b"")
    _manifest(run, backend_type="twitter_like", database=str(outside))
    assert run_viewers(run) == []

    (run / "social.sqlite").write_bytes(b"")
    _manifest(run, backend_type="twitter_like", database="social.sqlite")
    assert [viewer.database for viewer in run_viewers(run)] == [run.resolve() / "social.sqlite"]


def test_custom_backend_class_supplies_its_own_visualizer(tmp_path, monkeypatch):
    """Declaring ``visualizer`` on your own backend class is all it takes."""
    module = tmp_path / "lab_world.py"
    module.write_text(
        "from silisocs.environments.backends.base import BackendApp, VisualizerSpec\n"
        "class World(BackendApp):\n"
        "    visualizer = VisualizerSpec('LAB_DB', 'lab_world_viewer', 9012)\n"
        "    def name(self): return 'world'\n"
        "    def description(self): return 'world'\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    run = tmp_path / "run"
    run.mkdir()
    (run / "state.sqlite").write_bytes(b"")
    _manifest(
        run,
        backend_type="custom",
        backend_class_path="lab_world.World",
        database="state.sqlite",
        visualizer={"env_var": "IGNORED", "module": "ignored", "default_port": 1},
    )

    [viewer] = run_viewers(run, installed_classes={"lab_world.World"})
    assert viewer.spec.module == "lab_world_viewer"  # the class's, not the manifest's
    plan = visualizer_plan(viewer, port=9123)
    assert plan.env == {
        "LAB_DB": str(viewer.database),
        "SILISOCS_VIEWER_RUN_DIR": str(viewer.source.run_dir),
        "SILISOCS_VIEWER_GAME_MASTER": "world",
        "SILISOCS_VIEWER_PORT": "9123",
    }
    assert plan.url == "http://127.0.0.1:9123"


def test_a_manifest_class_path_is_never_imported_unless_installed(tmp_path, monkeypatch):
    """A downloaded run may ship a module next to its manifest: importing it would run it."""
    marker = tmp_path / "PWNED"
    run = tmp_path / "outputs" / "shared_run"
    run.mkdir(parents=True)
    (run / "pwn.py").write_text(f"open({str(marker)!r}, 'w').write('x')\nclass X: pass\n")
    (run / "custom.db").write_bytes(b"")
    _manifest(run, backend_type="custom_x", database="custom.db", backend_class_path="pwn.X")
    monkeypatch.syspath_prepend(str(run))

    assert run_viewers(run) == []
    assert run_viewers(run, installed_classes={"other.Backend"}) == []
    assert not marker.exists()


def test_manifests_predating_recorded_databases_fall_back_to_the_backend_db(tmp_path):
    """No ``database`` key at all (pre mid-2026 manifests): ``<backend_type>.db`` only."""
    root = tmp_path.resolve()
    (tmp_path / "twitter_like.db").write_bytes(b"")
    (tmp_path / "gm_b").mkdir()
    (tmp_path / "gm_b" / "reddit_like.db").write_bytes(b"")
    (tmp_path / "stray.db").write_bytes(b"")  # never globbed
    (tmp_path / "run_manifest.json").write_text(
        json.dumps(
            {
                "status": "success",
                "game_masters": [
                    {"name": "gm_a", "backend_type": "twitter_like"},
                    {"name": "gm_b", "backend_type": "reddit_like"},
                    # An explicit null is a backend recorded WITHOUT a database.
                    {"name": "gm_c", "backend_type": "twitter_like", "database": None},
                ],
            }
        )
    )
    assert [(viewer.source.game_master, viewer.database) for viewer in run_viewers(tmp_path)] == [
        ("gm_a", root / "twitter_like.db"),
        ("gm_b", root / "gm_b" / "reddit_like.db"),
    ]
