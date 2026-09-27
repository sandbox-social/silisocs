"""Re-export of the Concordia agent prefab under its original class path.

The prefab is Concordia compatibility code and lives in
:mod:`silisocs.adapters.concordia.prefab`; this module keeps
``class_path: silisocs.agents.concordia.ConcordiaAgent`` working for existing configs
(and checkpoints that recorded it). New configs should use the adapter path.
"""

from __future__ import annotations

from silisocs.adapters.concordia.prefab import (
    DEFAULT_GOAL_COMPONENT_KEY,
    DEFAULT_ROLEPLAYING_INSTRUCTIONS,
    INSTRUCTIONS_COMPONENT_KEY,
    OBSERVATION_TO_MEMORY_KEY,
    PERSONA_INFORMATION_KEY,
    WORLD_CONTEXT_KEY,
    ConcordiaAgent,
)

__all__ = [
    "DEFAULT_GOAL_COMPONENT_KEY",
    "DEFAULT_ROLEPLAYING_INSTRUCTIONS",
    "INSTRUCTIONS_COMPONENT_KEY",
    "OBSERVATION_TO_MEMORY_KEY",
    "PERSONA_INFORMATION_KEY",
    "WORLD_CONTEXT_KEY",
    "ConcordiaAgent",
]
