"""Shared kernel primitives: slot resolution, atomic writes, entry-point loading."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from silisocs.exceptions import ConfigurationError
from silisocs.runtime import plugins
from silisocs.runtime.class_loading import build_slot, slot_class
from silisocs.runtime.io import open_atomic, write_json_atomic, write_text_atomic


class _Base:
    pass


class _Default(_Base):
    def __init__(self, *, size: int = 1, model: Any = None) -> None:
        self.size = size
        self.model = model


class _NoOp(_Base):
    pass


class _Retiring(_Base):
    retired_params: ClassVar[dict[str, str]] = {"old": "write params.new instead"}

    def __init__(self, *, new: int = 0) -> None:
        self.new = new


class _NotABase:
    pass


_BUILT_INS: dict[str, type[Any]] = {"default": _Default, "none": _NoOp, "retiring": _Retiring}
_HERE = __name__


def _build(slot: Any, **extra: Any) -> Any:
    return build_slot(
        slot,
        built_ins=_BUILT_INS,
        aliases={"disabled": "none"},
        default="default",
        base=_Base,
        config_path="sim.thing",
        **extra,
    )


def test_blank_slot_builds_the_default() -> None:
    assert isinstance(_build(None), _Default)
    assert isinstance(_build({}), _Default)


def test_alias_resolves_to_its_entry() -> None:
    assert isinstance(_build({"built_in": "disabled"}), _NoOp)


def test_class_path_wins_over_built_in() -> None:
    built = _build({"built_in": "none", "class_path": f"{_HERE}._Default", "params": {"size": 3}})
    assert isinstance(built, _Default)
    assert built.size == 3


def test_unknown_built_in_lists_options_and_config_path() -> None:
    with pytest.raises(ConfigurationError, match=r"Unknown sim\.thing\.built_in 'bogus'.*disabled"):
        _build({"built_in": "bogus"})


def test_class_outside_base_is_refused_before_construction() -> None:
    with pytest.raises(TypeError, match=r"sim\.thing\.class_path .* must subclass _Base"):
        _build({"class_path": f"{_HERE}._NotABase"})


def test_unimportable_class_path_names_the_config_path() -> None:
    with pytest.raises(ConfigurationError, match=r"Could not import sim\.thing\.class_path"):
        _build({"class_path": "no_such_pkg.Thing"})


def test_params_are_strict_and_named() -> None:
    with pytest.raises(ConfigurationError, match=r"sim\.thing\.params.*\['sizee'\]"):
        _build({"params": {"sizee": 2}})


def test_runtime_kwargs_reach_only_declaring_classes() -> None:
    assert _build({}, runtime_kwargs={"model": "m"}).model == "m"
    assert isinstance(_build({"built_in": "none"}, runtime_kwargs={"model": "m"}), _NoOp)


def test_params_may_not_shadow_a_runtime_kwarg() -> None:
    with pytest.raises(ConfigurationError, match="supplied by the runtime"):
        _build({"params": {"model": "mine"}}, runtime_kwargs={"model": "m"})


def test_retired_param_fails_with_its_hint() -> None:
    with pytest.raises(ConfigurationError, match=r"sim\.thing\.params\.old was removed: write"):
        _build({"built_in": "retiring", "params": {"old": 1}})


def test_slot_class_resolves_without_constructing() -> None:
    cls = slot_class(
        SimpleNamespace(built_in="none", class_path=None, params=None),
        built_ins=_BUILT_INS,
        base=None,
        config_path="sim.thing",
    )
    assert cls is _NoOp


def test_built_in_may_be_a_lazy_dotted_path() -> None:
    built = build_slot(
        {"built_in": "lazy"},
        built_ins={"lazy": f"{_HERE}._NoOp"},
        base=_Base,
        config_path="sim.thing",
    )
    assert isinstance(built, _NoOp)


def test_write_json_atomic_writes_whole_file_and_leaves_no_temp(tmp_path: Path) -> None:
    target = tmp_path / "out.json"
    write_json_atomic(target, {"a": 1}, indent=2)
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1}
    write_text_atomic(target, "replaced", fsync=True)
    assert target.read_text(encoding="utf-8") == "replaced"
    assert sorted(p.name for p in target.parent.iterdir()) == ["out.json"]


def test_failed_atomic_write_keeps_the_original(tmp_path: Path) -> None:
    target = tmp_path / "out.json"
    target.write_text("original", encoding="utf-8")

    def interrupted_write() -> None:
        with open_atomic(target) as handle:
            handle.write("partial")
            raise RuntimeError("killed mid-write")

    with pytest.raises(RuntimeError):
        interrupted_write()
    assert target.read_text(encoding="utf-8") == "original"
    assert [p.name for p in tmp_path.iterdir()] == ["out.json"]


class _EntryPoint:
    def __init__(self, name: str, value: Any) -> None:
        self.name = name
        self._value = value

    def load(self) -> Any:
        if isinstance(self._value, Exception):
            raise self._value
        return self._value


def test_load_entry_points_registers_and_skips_broken(monkeypatch: pytest.MonkeyPatch) -> None:
    points = [
        _EntryPoint("good", "G"),
        _EntryPoint("broken", ImportError("nope")),
        _EntryPoint("rejected", "R"),
    ]
    monkeypatch.setattr(
        plugins.importlib.metadata, "entry_points", lambda group: points if group == "g" else []
    )
    seen: list[Any] = []

    def register(obj: Any) -> None:
        if obj == "R":
            raise ValueError("invalid")
        seen.append(obj)

    with pytest.warns(RuntimeWarning) as warned:
        loaded = plugins.load_entry_points("g", register)
    assert loaded == ["good"]
    assert seen == ["G"]
    messages = [str(w.message) for w in warned]
    assert any("g entry point 'broken'" in m for m in messages)
    assert any("g entry point 'rejected'" in m for m in messages)
