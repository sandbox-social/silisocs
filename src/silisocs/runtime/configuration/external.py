"""External Hydra config-path support."""

from __future__ import annotations

import functools
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import yaml
from hydra.core.hydra_config import HydraConfig
from omegaconf import DictConfig, OmegaConf


def _hydra_task_overrides() -> list[str]:
    """The run's CLI overrides, or ``[]`` when not running under a Hydra app.

    ``HydraConfig.get()`` raising ``ValueError`` means there is no Hydra context
    (programmatic use, e.g. tests calling the merge directly); anything else is a
    real failure and must propagate.
    """
    try:
        hydra_cfg = HydraConfig.get()
    except ValueError:
        return []
    return [str(item) for item in hydra_cfg.overrides.task]


# Scenario flat group files (``<conf>/<group>.yaml``), merged under their group key.
_FLAT_GROUP_FILES: tuple[str, ...] = ("agents", "env", "eval", "sim")
# Groups whose ``<conf>/<group>/<world variant>.yaml`` follows a ``world=`` selection.
_WORLD_VARIANT_GROUPS: tuple[str, ...] = ("env", "sim", "eval")
# Group-selection overrides (``env=messaging``): Hydra already applied them at compose
# time, and they are not ``key=value`` assignments, so they are never re-applied.
_GROUP_SELECTION_KEYS: frozenset[str] = frozenset({"world", "agents", "env", "eval", "sim"})


def merge_external_group_overrides(
    cfg: DictConfig, *, value_overrides: Sequence[str] | None = None
) -> DictConfig:
    """Merge scenario flat group files, then re-apply the user's value overrides.

    ``value_overrides`` defaults to the Hydra invocation's CLI overrides; the
    programmatic path (:func:`compose_config`) passes its own list explicitly —
    outside a Hydra app there are no task overrides to recover, and without
    re-application a scenario's flat ``sim.yaml``/``env.yaml`` would silently
    clobber the caller's overrides.
    """
    paths_csv = os.environ.get("SILISOCS_EXTERNAL_CONFIG_DIRS", "").strip()
    if not paths_csv:
        return cfg

    task_overrides = (
        list(value_overrides) if value_overrides is not None else _hydra_task_overrides()
    )
    world_variant = _world_variant(task_overrides)

    OmegaConf.set_struct(cfg, False)
    merged_cfg: DictConfig = cfg
    for raw_dir in [p for p in paths_csv.split(os.pathsep) if p]:
        merged_cfg = _merge_conf_dir(merged_cfg, Path(raw_dir), world_variant)

    # Re-apply the user's CLI value overrides on top of the external merges so
    # `--config-path ... sim.llm.temperature=0.9` keeps winning. A malformed
    # override must fail the run here, not be silently dropped.
    assignments, deletions = _split_task_overrides(task_overrides)
    if assignments:
        override_cfg = OmegaConf.from_dotlist(assignments)
        merged_cfg = cast(DictConfig, OmegaConf.merge(merged_cfg, override_cfg))
    _apply_deletions(merged_cfg, deletions)
    return merged_cfg


def _world_variant(task_overrides: Sequence[str]) -> str:
    """Return the first ``world=<variant>`` selection in ``task_overrides``, or ``""``."""
    for item in task_overrides:
        if item.startswith("world="):
            return item.split("=", 1)[1].strip()
    return ""


def _merge_conf_dir(cfg: DictConfig, conf_dir: Path, world_variant: str) -> DictConfig:
    """Merge one config dir's flat group files, then its world-variant group files."""
    group_files = [(group, conf_dir / f"{group}.yaml") for group in _FLAT_GROUP_FILES]
    if world_variant:
        group_files += [
            (group, conf_dir / group / f"{world_variant}.yaml") for group in _WORLD_VARIANT_GROUPS
        ]
    for group, file_path in group_files:
        if not file_path.is_file():
            continue
        loaded = _load_group_mapping(file_path)
        _drop_replaced_slot_params(cfg.get(group), loaded)
        cfg = cast(DictConfig, OmegaConf.merge(cfg, OmegaConf.create({group: loaded})))
    return cfg


def _drop_replaced_slot_params(base: Any, override: dict[str, Any]) -> None:
    """Clear ``params`` of each slot in ``base`` that ``override`` points at another class.

    A slot's ``params`` are its class's constructor arguments, so a scenario file
    that changes a slot's ``built_in`` / ``class_path`` / backend ``type`` (e.g. the base env's social
    initializer to a ``compose``) starts from that class's own params instead of
    merging over the old class's, which it would refuse.
    """
    if not isinstance(base, DictConfig):
        return
    for key, value in override.items():
        node = base.get(key) if key in base else None
        if not isinstance(value, dict) or not isinstance(node, DictConfig):
            continue
        if "params" in node and _selects_another_class(node, value):
            node["params"] = None
        _drop_replaced_slot_params(node, value)


# What names a slot's class: ``class_path``, else ``built_in`` (a backend: ``type``).
_SELECTION_KEYS = ("class_path", "built_in", "type")


def _selects_another_class(base: DictConfig, override: dict[str, Any]) -> bool:
    if not any(key in override for key in _SELECTION_KEYS):
        return False

    def selected(slot: Any) -> tuple[str, str]:
        class_path = str(slot.get("class_path") or "")
        named = slot.get("built_in") or slot.get("type")
        return (class_path, "" if class_path else str(named or ""))

    # Only the selection keys: the old params may hold interpolations that no
    # longer resolve (they are being dropped).
    merged = {key: override.get(key, base.get(key)) for key in _SELECTION_KEYS}
    return selected(base) != selected(merged)


def _load_group_mapping(file_path: Path) -> dict[str, Any]:
    """Load one group YAML file, which must hold a mapping (an empty file is ``{}``)."""
    loaded = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected mapping in {file_path}, got {type(loaded).__name__}")
    return loaded


def _split_task_overrides(task_overrides: Sequence[str]) -> tuple[list[str], list[str]]:
    """Split CLI overrides into ``(key=value assignments, deleted keys)`` to re-apply.

    Group selections are skipped; a non-deletion without ``=`` raises.
    """
    assignments: list[str] = []
    deletions: list[str] = []
    for text in task_overrides:
        if text.startswith("~"):
            # A Hydra deletion (applied at compose time) must survive a flat group
            # file that re-declares the key: re-apply it after the merge.
            deletions.append(text[1:].split("=", 1)[0].strip())
            continue
        # `+key=value` additions merge exactly like plain assignments here.
        assignment = text.lstrip("+")
        if "=" not in assignment:
            raise ValueError(
                f"Malformed override {assignment!r}: expected 'key=value'. It cannot be "
                "re-applied on top of the scenario's flat sim.yaml/env.yaml group "
                "files, so dropping it would silently run with the scenario's value."
            )
        key = assignment.split("=", 1)[0].strip()
        if key in _GROUP_SELECTION_KEYS:
            continue
        assignments.append(assignment)
    return assignments, deletions


def _apply_deletions(cfg: DictConfig, deletions: Sequence[str]) -> None:
    """Delete each dotted key from ``cfg`` in place; an absent key is a no-op."""
    for key in deletions:
        parent_key, _, leaf = key.rpartition(".")
        parent = OmegaConf.select(cfg, parent_key) if parent_key else cfg
        if isinstance(parent, DictConfig) and leaf in parent:
            del parent[leaf]


def _resolve_config_dir_argument(raw: str) -> Path | None:
    """Resolve a --config-path argument to a directory.

    Accepts a filesystem path, or — when that does not exist — a repository
    scenario reference (``election``, ``scenarios/election/conf``), so
    documented invocations work from any directory within a repo checkout.
    """
    directory = Path(raw).resolve()
    if directory.is_dir():
        return directory
    from silisocs.scenario_library import scenario_conf_path

    try:
        return scenario_conf_path(raw)
    except FileNotFoundError:
        return None


def set_external_config_dirs(dirs: Sequence[str | Path]) -> None:
    """Programmatic twin of the CLI's ``--config-path``/``--overlay-config-path``.

    Resolves each entry like the CLI flag does (a filesystem path, or a
    repository scenario reference such as ``election``) and points the
    search-path plugin and group merge at them. An empty sequence clears any
    previous selection.
    """
    resolved: list[Path] = []
    for raw in dirs:
        directory = _resolve_config_dir_argument(str(raw))
        if directory is None:
            from silisocs.scenario_library import list_scenarios

            available = ", ".join(list_scenarios()) or "<none>"
            raise FileNotFoundError(
                f"'{raw}' is neither an existing directory nor a known repository "
                f"scenario. Available scenarios: {available}"
            )
        resolved.append(directory)
    os.environ["SILISOCS_EXTERNAL_CONFIG_DIRS"] = os.pathsep.join(str(path) for path in resolved)


def _flag_directory_or_exit(flag: str, value: str | None) -> Path:
    """Resolve the directory argument ``value`` of a ``--config-path``-style CLI ``flag``.

    A missing (``None``) or unresolvable argument prints a CLI error and exits
    with status 1.
    """
    if value is None:
        print(f"ERROR: {flag} requires a directory argument.")
        sys.exit(1)
    directory = _resolve_config_dir_argument(value)
    if directory is None:
        from silisocs.scenario_library import list_scenarios

        available = ", ".join(list_scenarios()) or "<none>"
        print(
            f"ERROR: {flag} '{value}' is neither an existing "
            f"directory nor a known repository scenario. "
            f"Available scenarios: {available}"
        )
        sys.exit(1)
    return directory


def inject_external_config_path() -> None:
    primary_flag = "--config-path"
    overlay_flag = "--overlay-config-path"
    if primary_flag not in sys.argv and overlay_flag not in sys.argv:
        return

    external_dir: Path | None = None
    overlay_dirs: list[Path] = []
    cleaned_argv = [sys.argv[0]]
    i = 1
    while i < len(sys.argv):
        token = sys.argv[i]
        if token in {primary_flag, overlay_flag}:
            value = sys.argv[i + 1] if i + 1 < len(sys.argv) else None
            directory = _flag_directory_or_exit(token, value)
            if token == primary_flag:
                external_dir = directory
            else:
                overlay_dirs.append(directory)
            i += 2
            continue
        cleaned_argv.append(token)
        i += 1

    if external_dir is None and not overlay_dirs:
        return

    sys.argv[:] = cleaned_argv
    if external_dir is not None:
        print(f"External config path: {external_dir}")
    for overlay in overlay_dirs:
        print(f"Overlay config path: {overlay}")

    merge_dirs: list[Path] = []
    if external_dir is not None:
        merge_dirs.append(external_dir)
    merge_dirs.extend(overlay_dirs)
    os.environ["SILISOCS_EXTERNAL_CONFIG_DIRS"] = os.pathsep.join(str(path) for path in merge_dirs)


@functools.cache
def register_search_path_plugin() -> None:
    # Runs once per process (cached): Hydra dedups plugin classes by identity, and
    # this function defines a fresh class per call — run twice, every compose_config
    # call would stack another copy onto Hydra's plugin list.
    import os as _os

    from hydra.core.plugins import Plugins
    from hydra.plugins.search_path_plugin import SearchPathPlugin

    class _ScenarioSearchPathPlugin(SearchPathPlugin):
        def manipulate_search_path(self, search_path: Any) -> None:  # type: ignore[override]
            paths_csv = _os.environ.get("SILISOCS_EXTERNAL_CONFIG_DIRS", "").strip()
            if not paths_csv:
                return
            for raw_dir in [p for p in paths_csv.split(os.pathsep) if p]:
                search_path.prepend("file", raw_dir)

    Plugins.instance().register(_ScenarioSearchPathPlugin)
