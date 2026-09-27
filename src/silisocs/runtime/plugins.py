"""Plugin loading: make user registrations reachable from YAML-only runs.

Every registry in the framework (``register_llm_provider``,
``register_replay_mapper``, ``register_event_semantics``,
``register_health_counter``, ``register_panel``, ...) requires the user's
module to be imported before the run starts. This module is the mechanism:

- A top-level ``plugins:`` config list names modules to import
  (``plugins: [mypkg.silisocs_setup]``). These are load-bearing config — a
  module that fails to import fails the run with the reason.
- Installed packages may declare a ``silisocs.plugins`` entry point whose
  module is imported automatically on every run. These are ambient — one
  broken installed package must not take down unrelated runs, so failures
  warn and skip.

:func:`load_entry_points` is that ambient policy, shared by every entry-point
group the framework discovers (``silisocs.plugins``, ``silisocs.panels``,
``silisocs.scenes``, Studio pages).
"""

from __future__ import annotations

import importlib
import importlib.metadata
import warnings
from collections.abc import Callable, Sequence
from typing import Any

ENTRY_POINT_GROUP = "silisocs.plugins"


def load_entry_points(group: str, on_load: Callable[[Any], object] | None = None) -> list[str]:
    """Load every installed entry point in ``group``; return the names that loaded.

    Each entry point's object is passed to ``on_load`` (e.g. a registry's
    ``register_*``). Entry points are ambient — one broken installed package must not
    take down an unrelated run or surface — so a failure to import OR register one
    warns naming the group and entry point, then skips it.
    """
    loaded: list[str] = []
    for entry_point in importlib.metadata.entry_points(group=group):
        try:
            target = entry_point.load()
            if on_load is not None:
                on_load(target)
        except Exception as exc:
            warnings.warn(
                f"Skipping {group} entry point {entry_point.name!r}: {exc}",
                RuntimeWarning,
                stacklevel=2,
            )
            continue
        loaded.append(entry_point.name)
    return loaded


def load_plugins(modules: Sequence[str] | None) -> None:
    """Import plugin modules so their registrations run before validation."""
    load_entry_points(ENTRY_POINT_GROUP)
    for name in modules or ():
        module = str(name).strip()
        if not module:
            continue
        try:
            importlib.import_module(module)
        except Exception as exc:
            raise ValueError(
                f"plugins: could not import {module!r} ({exc}). Each entry must "
                "be an importable module whose import registers your providers/"
                "mappers/panels (see docs/configuration.md -> Plugins)."
            ) from exc
