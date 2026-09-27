"""A class declaration MERGES with decorator-derived tags on every surface."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from silisocs.environments.backends.base import BackendApp, app_action
from silisocs.environments.backends.event_semantics import resolve_event_semantics
from silisocs.runtime.execution.manifest import _game_master_record
from silisocs.studio.capabilities import backend_semantic_roles


class _LedgerApp(BackendApp):
    """Declares ``trade`` by hand, then decorator-tags a newer ``gift`` action."""

    event_semantics = {  # noqa: RUF012 - the portable declaration shape
        "roles": {"ledger.trade": ["trade"]},
        "labels": {"trade": ["ledger.trade"]},
    }

    def name(self) -> str:
        return "ledger"

    def description(self) -> str:
        return "ledger"

    @app_action(selectable_name="trade", description="Trade.")
    def trade(self, agent_name: str) -> str:
        return agent_name

    @app_action(selectable_name="gift", description="Gift.", tags=("ledger.gift",))
    def gift(self, agent_name: str) -> str:
        return agent_name


class _OtherApp(BackendApp):
    def name(self) -> str:
        return "other"

    def description(self) -> str:
        return "other"

    @app_action(selectable_name="wave", description="Wave.", tags=("other.wave",))
    def wave(self, agent_name: str) -> str:
        return agent_name


def test_manifest_records_declared_and_decorator_derived_roles(tmp_path: Path) -> None:
    gm = SimpleNamespace(name="gm", backend=_LedgerApp(), backend_type="custom")

    roles = _game_master_record(gm, tmp_path)["event_semantics"]["roles"]

    assert roles["ledger.trade"] == ["trade"]
    assert roles["ledger.gift"] == ["gift"]


def test_composer_roles_merge_the_declaration_with_decorator_tags() -> None:
    assert {"ledger.trade", "ledger.gift"} <= backend_semantic_roles("custom", _LedgerApp)


def test_the_class_in_hand_decides_for_a_shared_custom_type() -> None:
    """Two class_path backends share ``custom``; neither reads the other's tags."""
    other = set(resolve_event_semantics("custom", _OtherApp).roles)
    ledger = set(resolve_event_semantics("custom", _LedgerApp).roles)

    assert "other.wave" in other
    assert not other & {"ledger.trade", "ledger.gift"}
    assert {"ledger.trade", "ledger.gift"} <= ledger
    assert "other.wave" not in ledger
