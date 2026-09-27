"""Regression tests for persona-record loading and per-agent initialization context."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from omegaconf import OmegaConf

from silisocs.runtime.construction.agent_builders.records import (
    RecordLoader,
    scenario_file_candidates,
)
from silisocs.runtime.construction.initialization_context import build_initializer_context
from silisocs.runtime.construction.specs import AgentConfig


def _loader(tmp_path: Path) -> RecordLoader:
    return RecordLoader({}, scenario_name="demo", project_root=tmp_path)


def test_misspelled_memory_file_raises_instead_of_becoming_memory_text(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="memorys.txt"):
        _loader(tmp_path).load_memories("memorys.txt")
    # Ordinary memory text (even text mentioning a file) is still memory text.
    assert _loader(tmp_path).load_memories("I read report.txt today") == ["I read report.txt today"]


@pytest.mark.parametrize("kind", ["csv", "jsonl"])
def test_max_records_zero_loads_nothing_like_hf(tmp_path: Path, kind: str) -> None:
    scenario_dir = tmp_path / "scenarios" / "demo"
    scenario_dir.mkdir(parents=True)
    if kind == "csv":
        (scenario_dir / "p.csv").write_text("name\nA\nB\n", encoding="utf-8")
    else:
        (scenario_dir / "p.jsonl").write_text(
            "\n".join(json.dumps({"name": n}) for n in "AB"), encoding="utf-8"
        )
    loader = _loader(tmp_path)
    load = loader.load_csv if kind == "csv" else loader.load_jsonl
    assert load(f"p.{kind}", max_records=0) == []
    assert len(load(f"p.{kind}", max_records=1)) == 1
    assert len(load(f"p.{kind}")) == 2
    assert RecordLoader.materialize_hf_records([{"a": 1}], max_records=0) == []


def test_loader_uses_the_shared_scenario_search_order(tmp_path: Path) -> None:
    scenario_dir = tmp_path / "scenarios" / "demo"
    expected = scenario_file_candidates(Path("p.csv"), scenario_dir)
    assert _loader(tmp_path).scenario_paths("p.csv") == expected
    assert expected[1:] == [
        scenario_dir / "p.csv",
        scenario_dir / "input" / "p.csv",
        scenario_dir / "input" / "personas" / "p.csv",
        scenario_dir / "input" / "news_data" / "p.csv",
    ]


def test_initializer_context_keeps_class_shared_memories_per_agent() -> None:
    cfg = OmegaConf.create({"agents": {"shared_memories": ["global"]}})
    specs = [
        AgentConfig(
            class_path="x.A",
            params={"name": "A", "sim_role": {"name": "a"}, "shared_memories": ["class A lore"]},
        ),
        AgentConfig(class_path="x.B", params={"name": "B", "sim_role": {"name": "b"}}),
    ]
    ctx = build_initializer_context(cfg, specs)
    assert ctx.shared_memories == ("global",)
    assert ctx.shared_memories_for("A") == ("global", "class A lore")
    assert ctx.shared_memories_for("B") == ("global",)


def test_initializer_context_declares_roles_of_classes_that_build_no_agent() -> None:
    cfg = OmegaConf.create(
        {
            "agents": {
                "persona_pipeline": {
                    "classes": {
                        "voter": {"count": 2},
                        "newsroom": {"count": 0, "sim_role_name": "news_account"},
                    }
                }
            }
        }
    )
    specs = [AgentConfig(class_path="x.A", params={"name": "A", "sim_role": {"name": "voter"}})]
    ctx = build_initializer_context(cfg, specs)
    assert ctx.declared_sim_roles == {"voter", "news_account"}
    assert dict(ctx.sim_roles) == {"A": "voter"}
