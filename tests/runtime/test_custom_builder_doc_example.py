"""The custom agent builder example in docs/building_agents.md runs verbatim."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from omegaconf import OmegaConf

from silisocs.runtime.construction.assembly import RuntimeObjects, add_agent
from silisocs.runtime.construction.initialization_context import populate_agent_data
from silisocs.runtime.construction.specs import AgentConfig, GameMasterConfig
from silisocs.runtime.language_models import NoLanguageModel

_DOC = Path(__file__).resolve().parents[2] / "docs" / "building_agents.md"


def _example_builder() -> Any:
    block = re.search(
        r"```python\n(# scenarios/my_world/builders\.py\n.*?)```", _DOC.read_text(), re.DOTALL
    )
    assert block, "custom builder example not found in docs/building_agents.md"
    namespace: dict[str, Any] = {}
    exec(block.group(1), namespace)
    return namespace["MyScenarioAgentBuilder"]


def test_documented_custom_builder_builds_a_runtime() -> None:
    specs = _example_builder()(OmegaConf.create({})).build_agent_configs()
    runtime = RuntimeObjects()
    for spec in specs:
        add_agent(
            runtime=runtime,
            spec=spec,
            models={"m": NoLanguageModel()},
            object_to_model={spec.params["name"]: "m"},
        )
    gm = GameMasterConfig(class_path="x.GM", params={"name": "gm"})
    populate_agent_data(OmegaConf.create({}), specs, [gm])
    assert gm.params["sim_roles"] == {f"Participant {i}": "participant" for i in range(3)}


def test_missing_sim_role_is_a_clear_error() -> None:
    spec = AgentConfig(class_path="x.A", params={"name": "A"})
    gm = GameMasterConfig(class_path="x.GM", params={"name": "gm"})
    with pytest.raises(ValueError, match="has no sim_role"):
        populate_agent_data(OmegaConf.create({}), [spec], [gm])
