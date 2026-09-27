"""The restore guard covers resolve components too (no no-op set_state in the base)."""

from __future__ import annotations

from typing import Any

import pytest

from silisocs.environments.gm.components.base import BaseComponent
from silisocs.environments.gm.components.resolve import (
    GenericActionResolveComponent,
    ToolCallingResolveComponent,
)
from silisocs.environments.gm.components.social_media.resolve import ParsedActionResolveComponent
from silisocs.environments.gm.game_master import ComponentGameMaster

_COMPONENTS = {
    "initialize": {"built_in": "none"},
    "next_acting": {"built_in": "fixed_order"},
    "action_prompt": {"built_in": "default"},
    "observe": {"built_in": "app_observation"},
    "resolve": {"class_path": f"{__name__}._ResolveStateWithoutRestore"},
    "update": {"built_in": "none"},
}


class _ResolveStateWithoutRestore(GenericActionResolveComponent):
    def get_state(self) -> dict[str, Any]:
        return {"seen": 1}


@pytest.mark.parametrize(
    "cls",
    [GenericActionResolveComponent, ParsedActionResolveComponent, ToolCallingResolveComponent],
)
def test_shipped_resolve_components_inherit_the_base_state_methods(
    cls: type[BaseComponent],
) -> None:
    assert cls.set_state is BaseComponent.set_state
    assert cls.get_state is BaseComponent.get_state


def test_resolve_state_without_set_state_fails_restore(tmp_path: Any) -> None:
    gm = ComponentGameMaster(
        name="g",
        backend_config={"backend_type": "messaging", "output_dir": str(tmp_path)},
        components=dict(_COMPONENTS),
        action_mode="generic",
    )
    with pytest.raises(ValueError, match="only inherits the no-op set_state"):
        gm.set_state(gm.get_state())
