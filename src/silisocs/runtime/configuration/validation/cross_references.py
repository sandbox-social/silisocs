"""Cross-reference checks: config values that must name something declared elsewhere."""

from collections.abc import Mapping
from typing import Any

from omegaconf import DictConfig, ListConfig, OmegaConf

from silisocs.runtime.configuration.validation._persona import (
    FIXED_ACTION_SETS_PATHS,
    select_persona_classes,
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
    whole simulation and produces no probe data at all. An entry naming neither a
    ``probe_type`` nor a ``class_path`` fails ``build_probe`` mid-run.

    The deployer resolves ``deployment.enabled`` BEFORE it reads the probe class, so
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
        if not any(str(entry.get(key) or "").strip() for key in ("probe_type", "class_path")):
            errors.append(f"{where} must declare a `probe_type` or a `class_path`.")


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
    _validate_fixed_action_refs(cfg, errors)
    _validate_probe_entries(cfg, errors)

    if errors:
        raise ValueError(
            "Cross-reference validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
        )

    print("✓ Cross-reference validation passed")
