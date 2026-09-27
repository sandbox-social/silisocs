"""The social tier lives in ``backends.social.app``; ``backends.base`` stays domain-neutral."""

from __future__ import annotations

import ast
import importlib
import subprocess
import sys
from pathlib import Path

import pytest

from silisocs.environments.backends import base
from silisocs.environments.backends.social import app as social

_MOVED = (
    "CustomVerb",
    "PlatformBackedSocialApp",
    "SocialBackendApp",
    "record_invalid_action_target",
)


def test_base_imports_nothing_social() -> None:
    tree = ast.parse(Path(base.__file__).read_text(encoding="utf-8"))
    imported = [
        node.module or ""
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.col_offset == 0
    ]
    assert not [module for module in imported if ".social" in module]
    for name in _MOVED:
        assert name not in vars(base)


def test_importing_base_does_not_load_the_social_tier() -> None:
    code = (
        "import sys, silisocs.environments.backends.base\n"
        "assert 'silisocs.environments.backends.social.app' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.parametrize("name", _MOVED)
def test_the_old_import_path_still_resolves_the_moved_names(name: str) -> None:
    assert getattr(base, name) is getattr(social, name)
    assert getattr(social, name).__module__ == "silisocs.environments.backends.social.app"


def test_unknown_base_attributes_still_raise() -> None:
    with pytest.raises(AttributeError):
        _ = base.NotAThing  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "module",
    [
        "silisocs.environments.gm",
        "silisocs.initialization.game_masters",
        "silisocs.initialization.game_masters.runtime",
    ],
)
def test_the_removed_gm_initializer_builder_names_its_replacement(module: str) -> None:
    with pytest.raises(AttributeError, match="`initialize` component slot"):
        _ = importlib.import_module(module).build_game_master_initializer
