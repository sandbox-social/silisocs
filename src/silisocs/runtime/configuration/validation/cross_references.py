"""Cross-reference checks: config values that must name something declared elsewhere."""

from collections.abc import Mapping
from typing import Any

from omegaconf import DictConfig, ListConfig, OmegaConf

from silisocs.runtime.configuration.validation._persona import (
    FIXED_ACTION_SETS_PATHS,
    select_persona_classes,
    uses_persona_builder,
)


def _declared_sim_roles(cfg: DictConfig) -> set[str]:
    """Every sim role an agent can carry, as the runtime derives it.

    A persona class's role is its ``sim_role_name``, defaulting to the class name —
    the same value the follow-graph generator matches ``fully_connected_targets``
    against (``environments/backends/social/network.py``). The legacy top-level
    ``roles`` mapping is included for pre-pipeline scenario configs.
    """
    roles: set[str] = set()
    legacy = OmegaConf.select(cfg, "roles")
    if isinstance(legacy, (Mapping, DictConfig)):
        roles.update(str(name) for name in legacy)
    selected = select_persona_classes(cfg)
    if selected is not None:
        for class_name, class_cfg in selected[1].items():
            role = (
                class_cfg.get("sim_role_name")
                if isinstance(class_cfg, (Mapping, DictConfig))
                else None
            )
            roles.add(str(role or class_name))
    return roles


def _collect_key(node: Any, key: str, location: str, found: list[tuple[str, Any]]) -> None:
    """Collect every ``(dotted location, value)`` for ``key`` anywhere in ``node``."""
    if isinstance(node, Mapping):
        for child_key, value in node.items():
            child_location = f"{location}.{child_key}" if location else str(child_key)
            if str(child_key) == key:
                found.append((child_location, value))
            else:
                _collect_key(value, key, child_location, found)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _collect_key(item, key, f"{location}[{index}]", found)


def _validate_follow_graph_roles(cfg: DictConfig, errors: list[str]) -> None:
    """Reject ``fully_connected_targets`` entries that name no declared sim role.

    Collected from anywhere in the config so per-GM orchestration blocks
    (``env.gm_orchestration.gms[i].components.initialize...``) are covered by the
    same rule as the single ``env.gm`` block.

    Skipped entirely under a custom ``agents.builder.class_path``: that builder
    owns the roles its agents carry, and the composed config still carries the base
    persona classes, so the "roles are not statically known" fail-open below would
    never trigger and legitimate targets would be rejected.
    """
    if not uses_persona_builder(cfg):
        return
    roles = _declared_sim_roles(cfg)
    if not roles:
        return  # roles are not statically known; nothing to check against
    found: list[tuple[str, Any]] = []
    _collect_key(OmegaConf.to_container(cfg, resolve=False), "fully_connected_targets", "", found)
    for location, targets in found:
        if not isinstance(targets, list):
            continue
        for role in targets:
            if str(role) not in roles:
                errors.append(
                    f"{location} references unknown sim role '{role}'; declared roles are "
                    f"{sorted(roles)} (a persona class's `sim_role_name`, defaulting to "
                    "the class name)."
                )


def _validate_fixed_action_refs(cfg: DictConfig, errors: list[str]) -> None:
    """Reject a ``fixed_action`` block whose ``action_set_ref`` names no known set."""
    selected = select_persona_classes(cfg)
    if selected is None:
        return
    classes_path, class_pipeline = selected

    inline_names: set[str] = set()
    file_sets: Any = None
    for base in FIXED_ACTION_SETS_PATHS:
        inline = OmegaConf.select(cfg, f"{base}.inline")
        if isinstance(inline, (Mapping, DictConfig)):
            inline_names.update(str(name) for name in inline)
        file_sets = file_sets or OmegaConf.select(cfg, f"{base}.file")

    # File-based set names are only knowable once the file is loaded at build time,
    # so a configured file suppresses the "unknown set" error (the builder still
    # raises there); an inline-only config is fully checkable here.
    for class_name, class_cfg in class_pipeline.items():
        if not isinstance(class_cfg, (Mapping, DictConfig)):
            continue
        fixed_cfg = class_cfg.get("fixed_action")
        if not isinstance(fixed_cfg, (Mapping, DictConfig)):
            continue
        if not bool(fixed_cfg.get("enabled", False)):
            continue
        where = f"{classes_path}.{class_name}.fixed_action"
        set_ref = str(fixed_cfg.get("action_set_ref") or "").strip()
        if not set_ref:
            errors.append(f"{where} has enabled=true but no action_set_ref")
            continue
        if set_ref not in inline_names and not file_sets:
            available = ", ".join(sorted(inline_names)) or "<none>"
            errors.append(
                f"{where}.action_set_ref references unknown fixed-action set "
                f"`{set_ref}`; available inline sets: {available}"
            )


def _validate_probe_entries(cfg: DictConfig, errors: list[str]) -> None:
    """Reject an ``eval.probes.probes`` block the probe deployer would silently drop.

    The deployer skips a non-mapping ``probes`` block and any non-mapping entry
    (``evaluations/probes/deployment.py``), so a mis-shaped probe config runs the
    whole simulation and produces no probe data at all. An entry missing
    ``probe_type`` is an outright ``KeyError`` there, mid-run.

    The deployer resolves ``deployment.enabled`` BEFORE it reads ``probe_type``, so
    a disabled stub never needs one; this check mirrors that order rather than
    rejecting a config the runtime accepts.
    """
    probes = OmegaConf.select(cfg, "eval.probes.probes")
    if probes is None:
        return
    if not isinstance(probes, (Mapping, DictConfig, list, ListConfig)):
        errors.append(
            "eval.probes.probes must be a mapping of probe id -> probe config (or a "
            f"list of probe configs); got {type(probes).__name__}."
        )
        return
    global_enabled = OmegaConf.select(cfg, "eval.probes.deployment.enabled")
    global_enabled = True if global_enabled is None else bool(global_enabled)
    entries = probes.items() if isinstance(probes, (Mapping, DictConfig)) else enumerate(probes)
    for probe_id, entry in entries:
        where = f"eval.probes.probes.{probe_id}"
        if not isinstance(entry, (Mapping, DictConfig)):
            errors.append(f"{where} must be a mapping; got {type(entry).__name__}.")
            continue
        if not _probe_entry_enabled(entry, global_enabled):
            continue
        if not str(entry.get("probe_type") or "").strip():
            errors.append(f"{where} must declare a `probe_type`.")


def _probe_entry_enabled(entry: Mapping[str, Any], global_enabled: bool) -> bool:
    """Effective ``deployment.enabled`` for one probe entry.

    Mirrors the deployer's overlay: a non-empty per-probe ``deployment`` block is
    merged over the global one, so its own ``enabled`` wins and an absent one
    inherits the global value.
    """
    override = entry.get("deployment")
    if isinstance(override, (Mapping, DictConfig)) and len(override) > 0:
        enabled = override.get("enabled")
        return global_enabled if enabled is None else bool(enabled)
    return global_enabled


def validate_cross_references(cfg: DictConfig) -> None:
    """
    Validate that cross-references in config are consistent.

    Args:
        cfg: Full experiment configuration

    Raises
    ------
        ValueError: If cross-references are invalid
    """
    errors: list[str] = []
    _validate_follow_graph_roles(cfg, errors)
    _validate_fixed_action_refs(cfg, errors)
    _validate_probe_entries(cfg, errors)

    if errors:
        raise ValueError(
            "Cross-reference validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
        )

    print("✓ Cross-reference validation passed")
