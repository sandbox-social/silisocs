"""Scene registry and the built-in scenes."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any

from silisocs.analysis.exploration.state import ScopeKind
from silisocs.runtime.plugins import load_entry_points


@dataclass(frozen=True)
class SceneSpec:
    """A registered exploration scene selected only through capabilities."""

    id: str
    title: str
    scope: ScopeKind
    lens: str
    renderer: str
    requires_any: frozenset[str] = frozenset()
    requires_all: frozenset[str] = frozenset()
    selection_kinds: tuple[str, ...] = ()
    order: int = 100


class ExplorationScene:
    """Class-path extension contract for project-defined exploration scenes."""

    id = ""
    title = ""
    scope: ScopeKind = "run"
    lens = ""
    renderer = ""
    requires_any: frozenset[str] = frozenset()
    requires_all: frozenset[str] = frozenset()
    selection_kinds: tuple[str, ...] = ()
    order = 100

    @classmethod
    def spec(cls) -> SceneSpec:
        """Project the class declaration as an immutable runtime descriptor."""
        return SceneSpec(
            id=str(cls.id),
            title=str(cls.title or cls.id),
            scope=cls.scope,
            lens=str(cls.lens or cls.id),
            renderer=str(cls.renderer),
            requires_any=frozenset(cls.requires_any),
            requires_all=frozenset(cls.requires_all),
            selection_kinds=tuple(cls.selection_kinds),
            order=int(cls.order),
        )


Scene = SceneSpec

_SCENES: dict[str, SceneSpec] = {}
_SCENE_ENTRY_POINTS_LOADED: list[bool] = []


def register_scene(scene: SceneSpec | type[ExplorationScene]) -> SceneSpec:
    """Register a scene; projects can call this or publish a ``silisocs.scenes`` entry point."""
    if isinstance(scene, type) and issubclass(scene, ExplorationScene):
        scene = scene.spec()
    if not isinstance(scene, SceneSpec):
        raise TypeError("register_scene expects a SceneSpec or ExplorationScene subclass")
    if not scene.id.strip() or not scene.renderer.strip():
        raise ValueError("Scene id and renderer must be non-empty")
    _SCENES[scene.id] = scene
    return scene


def _load_scene_entry_points() -> None:
    if _SCENE_ENTRY_POINTS_LOADED:
        return
    _SCENE_ENTRY_POINTS_LOADED.append(True)
    load_entry_points("silisocs.scenes", register_scene)


def list_scenes(scope: ScopeKind, features: Iterable[str]) -> list[SceneSpec]:
    """Return registered scenes supported by the artifact feature set."""
    _load_scene_entry_points()
    available = frozenset(features)
    return sorted(
        (
            scene
            for scene in _SCENES.values()
            if scene.scope == scope
            and scene.requires_all <= available
            and (not scene.requires_any or bool(scene.requires_any & available))
        ),
        key=lambda scene: (scene.order, scene.title, scene.id),
    )


for _scene in (
    Scene(
        "pulse",
        "Pulse",
        "run",
        "pulse",
        "series",
        frozenset({"metrics", "event_stream.action", "event_stream.probe"}),
        selection_kinds=("interval",),
        order=10,
    ),
    Scene(
        "entities",
        "Entities",
        "run",
        "entities",
        "entities",
        frozenset({"entities"}),
        selection_kinds=("entity",),
        order=20,
    ),
    Scene(
        "events",
        "Events",
        "run",
        "events",
        "events",
        frozenset({"events"}),
        selection_kinds=("event", "entity", "interval"),
        order=30,
    ),
    Scene(
        "space",
        "Space",
        "run",
        "space",
        "viewer",
        frozenset({"viewer"}),
        selection_kinds=("entity",),
        order=40,
    ),
    Scene(
        "compare",
        "Compare",
        "study",
        "compare",
        "comparison",
        frozenset({"study.comparison"}),
        selection_kinds=("cohort", "interval"),
        order=10,
    ),
):
    register_scene(_scene)


def _scene_json(scene: SceneSpec) -> dict[str, Any]:
    return {
        **asdict(scene),
        "requires_any": sorted(scene.requires_any),
        "requires_all": sorted(scene.requires_all),
    }


def _panel_json(panel: Any, *, reason: str = "") -> dict[str, Any]:
    """A panel's capability row; ``reason`` says why it is unavailable ("" = available)."""
    return {
        "id": panel.name,
        "title": panel.title,
        "available": not reason,
        "reason": reason,
        "requires": sorted(panel.requires),
        "semantics": sorted(panel.semantics),
    }
