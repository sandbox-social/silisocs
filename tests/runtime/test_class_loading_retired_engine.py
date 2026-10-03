"""A stale ``sim.engine.class_path`` naming a retired engine preset fails validation
with a migration hint; ordinary import failures stay plain.
"""

from __future__ import annotations

import pytest
from omegaconf import OmegaConf

from silisocs.runtime.class_loading import load_attr
from silisocs.runtime.configuration.validation.runtime_structure import (
    _reject_retired_engine_path,
)


@pytest.mark.parametrize(
    "path",
    [
        "silisocs.simulation_engines.base_engines.FlowRuntimeEngine",
        "silisocs.simulation_engines.multi_gm.MultiGMRuntimeEngine",
        "silisocs.simulation_engines.multi_gm",
    ],
)
def test_retired_engine_path_raises_migration_hint(path: str) -> None:
    with pytest.raises(ValueError, match="sim.engine.step.built_in"):
        _reject_retired_engine_path(OmegaConf.create({"p": path}).p)


def test_live_engine_path_passes_and_missing_attr_is_plain() -> None:
    _reject_retired_engine_path("silisocs.simulation_engines.base_engines.RuntimeEngine")
    _reject_retired_engine_path(None)
    with pytest.raises(AttributeError):
        load_attr("silisocs.simulation_engines.base_engines.NoSuchEngine")
