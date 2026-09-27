"""The one config-drift check shared by auto-resume and branch children.

Both compare a run's effective config against the one its checkpoint was written
under. Leaf paths are compared; interpolated values are skipped (they derive from
paths compared directly), and paths the current config gained are reported
separately — a newer silisocs adding a default is not a change the user can revert.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from omegaconf import DictConfig, OmegaConf

_MISSING = object()


def under(path: str, root: str) -> bool:
    """Whether dotted ``path`` is ``root`` or lies beneath it."""
    return path == root or path.startswith(f"{root}.")


def leaves(node: Any, path: str = "") -> dict[str, Any]:
    """Flatten a plain config container to ``{dotted leaf path: value}``."""
    if not isinstance(node, Mapping) or not node:
        return {path: node}
    flat: dict[str, Any] = {}
    for key, value in node.items():
        flat.update(leaves(value, f"{path}.{key}" if path else str(key)))
    return flat


def interpolated_paths(cfg: DictConfig) -> frozenset[str]:
    """Leaf paths of ``cfg`` whose value is an interpolation (``${...}``)."""
    return frozenset(
        path
        for path, value in leaves(OmegaConf.to_container(cfg, resolve=False)).items()
        if isinstance(value, str) and "${" in value
    )


def config_drift(
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
    *,
    exempt: Collection[str] = (),
    derived: Collection[str] = (),
) -> tuple[list[str], list[str]]:
    """Return ``(changed, added)`` leaf paths between two effective configs.

    ``changed`` differ (or were removed); ``added`` exist only in ``current``. Paths
    under an ``exempt`` root and ``derived`` (interpolated) paths are ignored.
    """
    old, new = leaves(previous), leaves(current)
    compared = [
        path
        for path in old.keys() | new.keys()
        if path not in derived and not any(under(path, root) for root in exempt)
    ]
    changed = sorted(p for p in compared if p in old and old[p] != new.get(p, _MISSING))
    added = sorted(p for p in compared if p not in old)
    return changed, added
