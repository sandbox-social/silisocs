"""Readers for the persona pipeline, shared by the validation modules."""

from collections.abc import Mapping
from typing import Any

from omegaconf import DictConfig, OmegaConf

from silisocs.runtime.class_loading import load_attr

# The persona pipeline is normally packaged at ``agents`` (``# @package agents`` in
# a scenario's ``agents/default.yaml``); the bare spelling is the legacy/root form
# some programmatic callers still compose. Every reader here must accept BOTH, or
# it silently validates nothing (see ``validate_scenario_structure``).
PERSONA_CLASSES_PATHS: tuple[str, ...] = (
    "agents.persona_pipeline.classes",
    "persona_pipeline.classes",
)
FIXED_ACTION_SETS_PATHS: tuple[str, ...] = ("agents.fixed_action_sets", "fixed_action_sets")

PERSONA_BUILDER_CLASS_PATH = (
    "silisocs.runtime.construction.agent_builders.persona_pipeline.PersonaPipelineAgentBuilder"
)


def uses_persona_builder(cfg: DictConfig) -> bool:
    """Whether agents are built by the default persona-pipeline builder.

    A custom ``agents.builder.class_path`` owns its own class vocabulary and the
    roles its agents carry, so persona-class checks are skipped under one.
    """
    builder = str(OmegaConf.select(cfg, "agents.builder.class_path") or "").strip()
    if not builder or builder == PERSONA_BUILDER_CLASS_PATH:
        return True
    # A subclass of the persona builder keeps its class vocabulary. Loaded by path:
    # construction sits above this validation layer.
    try:
        builder_cls = load_attr(builder)
    except (ImportError, AttributeError, ValueError):
        return False  # the builder slot reports an unloadable class_path itself
    return isinstance(builder_cls, type) and issubclass(
        builder_cls, load_attr(PERSONA_BUILDER_CLASS_PATH)
    )


def select_mapping(cfg: DictConfig, path: str) -> Mapping[str, Any] | None:
    """Select ``path`` and return it only when it is a non-empty mapping.

    ``OmegaConf.select`` returns a ``DictConfig``, which is a ``Mapping`` but NOT a
    ``dict`` — an ``isinstance(..., dict)`` guard here silently disables whatever
    check it protects.
    """
    node = OmegaConf.select(cfg, path)
    if isinstance(node, (Mapping, DictConfig)) and len(node) > 0:
        return node
    return None


def select_persona_classes(cfg: DictConfig) -> tuple[str, Mapping[str, Any]] | None:
    """Return ``(config path, classes mapping)`` for whichever spelling is present."""
    for path in PERSONA_CLASSES_PATHS:
        classes = select_mapping(cfg, path)
        if classes is not None:
            return path, classes
    return None
