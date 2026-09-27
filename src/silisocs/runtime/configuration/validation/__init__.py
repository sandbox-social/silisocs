"""Configuration helpers and validators for composed scenario configs.

These checks run after all Hydra config groups have been merged (semantic world
values come from the ``world`` group), and raise :class:`ValueError` or
:class:`FileNotFoundError` when a check fails. One module per concern:

- :mod:`.structure` — required scenario fields
- :mod:`.runtime_structure` — framework-owned sections, slot shapes, engine knobs
- :mod:`.class_paths` — every configured ``class_path`` imports
- :mod:`.cross_references` — values that must name something declared elsewhere
- :mod:`.data_files` — referenced data files exist
- :mod:`.run_dir` — the Hydra callback explaining an unresolvable run directory
"""

from pathlib import Path

from omegaconf import DictConfig

from silisocs.runtime.configuration.projection import RuntimeProjection
from silisocs.runtime.configuration.validation.class_paths import validate_class_paths
from silisocs.runtime.configuration.validation.cross_references import (
    validate_cross_references,
)
from silisocs.runtime.configuration.validation.data_files import validate_data_files
from silisocs.runtime.configuration.validation.run_dir import RunDirInterpolationCheck
from silisocs.runtime.configuration.validation.runtime_structure import (
    BACKEND_ALLOWED_KEYS,
    COMPONENT_SLOT_NAMES,
    ENGINE_STEP_PARAM_KEYS,
    validate_component_slot_shape,
    validate_runtime_structure,
)
from silisocs.runtime.configuration.validation.structure import validate_scenario_structure

__all__ = [
    "BACKEND_ALLOWED_KEYS",
    "COMPONENT_SLOT_NAMES",
    "ENGINE_STEP_PARAM_KEYS",
    "RunDirInterpolationCheck",
    "validate_class_paths",
    "validate_component_slot_shape",
    "validate_cross_references",
    "validate_data_files",
    "validate_runtime_structure",
    "validate_scenario_config",
    "validate_scenario_structure",
]


def validate_scenario_config(cfg: DictConfig, scenario_path: Path | None = None) -> None:
    """
    Run all validation checks on scenario configuration.

    Args:
        cfg: Configuration to validate
        scenario_path: Path to scenario directory (for data file validation)

    Raises
    ------
        Various exceptions if validation fails
    """
    print("\n" + "=" * 60)
    print("VALIDATING SCENARIO CONFIGURATION")
    print("=" * 60)

    # 1. Validate structure
    validate_scenario_structure(cfg)
    validate_runtime_structure(cfg)
    RuntimeProjection.from_cfg(cfg)  # action_mode / tool_calling / resolve alignment
    validate_class_paths(cfg)

    # 2. Validate cross-references
    validate_cross_references(cfg)

    # 3. Validate data files (if path provided)
    if scenario_path:
        validate_data_files(cfg, scenario_path)

    print("=" * 60)
    print("✅ ALL VALIDATION CHECKS PASSED")
    print("=" * 60 + "\n")
