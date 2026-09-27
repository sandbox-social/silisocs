"""Required scenario fields (``scenario_name``, ``setting``, shared memories, ...)."""

from typing import NoReturn

from omegaconf import DictConfig, OmegaConf

# Sections that are optional, but once present must carry these sub-fields.
_NESTED_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "setting": ("name", "background"),
    "event": ("name", "context"),
}


def validate_scenario_structure(cfg: DictConfig) -> None:
    """
    Validate that scenario config has all required fields.

    Args:
        cfg: scenario configuration to validate

    Raises
    ------
        ValueError: If required fields are missing
    """
    if _has_class_pipeline(cfg):
        # Class-pipeline scenarios can define shared memories at the persona
        # defaults level and do not need initial_observations.
        if not _declares_shared_memories(cfg):
            _raise_missing_fields(["shared_memories or persona_pipeline.defaults.shared_memories"])
        required_fields = ["scenario_name", "setting"]
    else:
        required_fields = [
            "scenario_name",
            "setting",
            "roles",
            "shared_memories",
            "initial_observations",
        ]

    missing_fields = [name for name in required_fields if not OmegaConf.select(cfg, name)]
    if missing_fields:
        _raise_missing_fields(missing_fields)

    missing_nested = _missing_nested_fields(cfg)
    if missing_nested:
        raise ValueError(
            f"scenario configuration missing required nested fields: {', '.join(missing_nested)}"
        )

    print("✓ Scenario structure validation passed")


def _has_class_pipeline(cfg: DictConfig) -> bool:
    return bool(
        OmegaConf.select(cfg, "agents.persona_pipeline.classes")
        or OmegaConf.select(cfg, "persona_pipeline.classes")
    )


def _declares_shared_memories(cfg: DictConfig) -> bool:
    """Whether shared memories are declared at the top level or the persona defaults."""
    return any(
        OmegaConf.select(cfg, path) is not None
        for path in (
            "agents.shared_memories",
            "shared_memories",
            "agents.persona_pipeline.defaults.shared_memories",
            "persona_pipeline.defaults.shared_memories",
        )
    )


def _missing_nested_fields(cfg: DictConfig) -> list[str]:
    """Dotted names of the required sub-fields missing from each present section."""
    missing: list[str] = []
    for section, fields in _NESTED_REQUIRED_FIELDS.items():
        if not OmegaConf.select(cfg, section):
            continue
        missing.extend(
            f"{section}.{name}" for name in fields if not OmegaConf.select(cfg, f"{section}.{name}")
        )
    return missing


def _raise_missing_fields(missing_fields: list[str]) -> NoReturn:
    raise ValueError(
        f"scenario configuration missing required fields: {', '.join(missing_fields)}\n"
        "Please ensure your scenario config includes all required fields."
    )
