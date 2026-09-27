"""Project classes are classified against the installed framework class tree."""

from __future__ import annotations

from pathlib import Path

from silisocs.studio.workspace import RepositorySource, discover_project_classes

_MODULE = """\
import silisocs.environments.backends.round_game as round_game
from mylib.agents import FixedAgent
from silisocs.agents.native import NativeAgent
from silisocs.environments.backends.social.app import PlatformBackedSocialApp
from silisocs.environments.gm.components.observe import AppObservationComponent


class ChattyAgent(NativeAgent):
    pass


class ChattierAgent(ChattyAgent):
    pass


class ForumApp(PlatformBackedSocialApp):
    pass


class DilemmaGame(round_game.SimultaneousRoundGame):
    pass


class LoudObservation(AppObservationComponent):
    pass


class LookalikeAgent(FixedAgent):
    pass


class ReservedAgent(NativeAgent):
    unavailable_reason = "its transport is not built yet"
"""


def _source(root: Path) -> RepositorySource:
    package = root / "src" / "project_ext"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "custom.py").write_text(_MODULE, encoding="utf-8")
    return RepositorySource(id="ext", path=root, scenario_root=root, label="ext")


def test_subclasses_of_shipped_intermediate_classes_are_discovered(tmp_path: Path) -> None:
    found, errors = discover_project_classes(_source(tmp_path))

    assert errors == []
    assert found["agent.classes"] == {
        "project_ext.custom.ChattyAgent",
        "project_ext.custom.ChattierAgent",
    }
    assert found["backend.classes"] == {
        "project_ext.custom.ForumApp",
        "project_ext.custom.DilemmaGame",
    }
    assert found["component.observe"] == {"project_ext.custom.LoudObservation"}


def test_a_same_named_class_from_another_package_is_not_a_framework_class(
    tmp_path: Path,
) -> None:
    found, _ = discover_project_classes(_source(tmp_path))

    # ``FixedAgent`` is a shipped agent name, but this one comes from mylib.
    assert "project_ext.custom.LookalikeAgent" not in found["agent.classes"]


def test_a_class_declaring_itself_unavailable_is_not_offered(tmp_path: Path) -> None:
    found, _ = discover_project_classes(_source(tmp_path))

    assert "project_ext.custom.ReservedAgent" not in found["agent.classes"]


def test_openclaw_stays_out_of_the_primary_catalog() -> None:
    from silisocs.agents.harness import openclaw
    from silisocs.studio.workspace import _class_catalogs

    source = Path(openclaw.__file__).read_text(encoding="utf-8")
    listed = set().union(*_class_catalogs(openclaw.__name__, source).values())
    assert f"{openclaw.__name__}.OpenClawAgent" not in listed
