"""The game-master component role names: the one list every layer reads.

Kept dependency-free so validation and Studio can read it without importing the
component classes. ``factory.ROLE_SPECS`` defines each role and is checked against
this list at import.
"""

from __future__ import annotations

COMPONENT_ROLES: tuple[str, ...] = (
    "initialize",
    "next_acting",
    "action_prompt",
    "observe",
    "resolve",
    "update",
)

# Roles the ``swap_component`` intervention may hot-swap (stateless components only).
# ``resolve``/``action_prompt`` are coupled to per-GM tool-calling compat and
# ``initialize`` is meaningless mid-run.
HOT_SWAPPABLE_ROLES: tuple[str, ...] = ("observe", "next_acting", "update")
