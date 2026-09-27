"""Normalized runtime config projection and validation."""

from __future__ import annotations

import functools
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from omegaconf import DictConfig, ListConfig, OmegaConf

from silisocs.environments.backends.factory import resolve_backend_class
from silisocs.environments.gm.components.factory import (
    default_resolve_built_in,
    resolve_component_class,
)
from silisocs.runtime.class_loading import slot_parts

_ACTION_MODES = {"custom", "generic"}
_TOOL_CALLING_MODES = {"none", "single", "multi"}


def normalize_action_mode(value: Any) -> str:
    """Normalize an action_mode string. Empty/None -> '' (unset)."""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if text not in _ACTION_MODES:
        raise ValueError(f"Unsupported sim.action_mode='{text}'. Allowed values: custom, generic.")
    return text


def normalize_tool_calling_mode(value: Any) -> str:
    """Normalize a tool_calling mode string. Empty/None -> '' (unset)."""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if text not in _TOOL_CALLING_MODES:
        raise ValueError(
            f"Unsupported sim.tool_calling.mode='{text}'. Allowed values: none, single, multi."
        )
    return text


def validate_resolve_tool_calling(
    *,
    tool_calling_mode: str,
    resolve_class: type[Any],
    resolve_path: str,
) -> None:
    """Assert tool-calling mode and the selected resolver stay aligned (single source).

    Asks the resolver class (built-in or ``class_path``) for its declared
    ``consumes_tool_calls`` capability: a tool-calling mode needs a resolver that
    consumes tool calls, a text mode one that does not.
    """
    mode_uses_tool_calling = str(tool_calling_mode).strip().lower() not in {"", "none"}
    consumes_tool_calls = bool(getattr(resolve_class, "consumes_tool_calls", False))
    if mode_uses_tool_calling == consumes_tool_calls:
        return
    name = resolve_class.__name__
    if mode_uses_tool_calling:
        raise ValueError(
            "Tool-calling mode must match resolver selection: tool-calling mode "
            f"'{tool_calling_mode}' needs a resolver that consumes tool calls, but "
            f"{resolve_path} selects {name} (consumes_tool_calls = False). Set "
            f"{resolve_path}.built_in=tool_calling (or a class_path resolver declaring "
            "consumes_tool_calls = True), or set the tool-calling mode to none."
        )
    raise ValueError(
        "Tool-calling mode must match resolver selection: "
        f"{resolve_path} selects {name}, which consumes tool calls, but the tool-calling "
        f"mode is '{tool_calling_mode or 'none'}'. Set the tool-calling mode to single/multi, "
        f"or select a text resolver at {resolve_path} (e.g. built_in=generic_action)."
    )


def selected_resolve_class(
    slot: Any, *, backend: Callable[[], type[Any] | None], action_mode: str
) -> tuple[str, type[Any]]:
    """Return ``(built_in name, class)`` a resolve slot selects, without building it.

    ``class_path`` wins (the name is then ''); a slot naming neither gets the
    components factory's default for the GM's backend class — ``backend`` is only
    called in that case, so a configured slot never imports its backend.
    """
    built_in, class_path, _ = slot_parts(slot or {})
    backend_cls = None if (built_in or class_path) else backend()
    if not (built_in or class_path):
        built_in = default_resolve_built_in(backend_cls, action_mode=action_mode)
    resolve_class = resolve_component_class(
        {"built_in": built_in, "class_path": class_path}, backend=backend_cls
    )
    return ("" if class_path else built_in), resolve_class


def _backend_class(cfg: DictConfig, prefix: str) -> type[Any] | None:
    """The backend class configured at ``{prefix}.backend`` (None when no type is set)."""
    backend_type = str(OmegaConf.select(cfg, f"{prefix}.backend.type") or "").strip()
    class_path = str(OmegaConf.select(cfg, f"{prefix}.backend.class_path") or "").strip()
    if not backend_type and not class_path:
        return None
    return resolve_backend_class(backend_type, class_path=class_path or None)


@dataclass(frozen=True)
class RuntimeProjection:
    """Normalized runtime settings derived from Hydra config."""

    action_mode: str
    tool_calling_mode: str
    resolve_built_in: str
    engine_step: str

    @classmethod
    def from_cfg(cls, cfg: DictConfig) -> RuntimeProjection:
        """Build a validated runtime projection from composed config."""
        action_mode = str(
            getattr(getattr(cfg, "sim", object()), "action_mode", "custom") or "custom"
        )
        action_mode = action_mode.strip().lower()
        if action_mode not in _ACTION_MODES:
            raise ValueError(
                f"Unsupported sim.action_mode='{action_mode}'. Allowed values: custom, generic."
            )

        tool_calling_mode = (
            str(OmegaConf.select(cfg, "sim.tool_calling.mode", default="none") or "none")
            .strip()
            .lower()
        )
        if tool_calling_mode not in _TOOL_CALLING_MODES:
            raise ValueError(
                f"Unsupported sim.tool_calling.mode='{tool_calling_mode}'. "
                "Allowed values: none, single, multi."
            )

        resolve_built_in = ""
        for index, prefix in enumerate(_globally_governed_gm_prefixes(cfg)):
            built_in, resolve_class = selected_resolve_class(
                OmegaConf.select(cfg, f"{prefix}.components.resolve"),
                backend=functools.partial(_backend_class, cfg, prefix),
                action_mode=(
                    normalize_action_mode(OmegaConf.select(cfg, f"{prefix}.action_mode"))
                    or action_mode
                ),
            )
            validate_resolve_tool_calling(
                tool_calling_mode=tool_calling_mode,
                resolve_class=resolve_class,
                resolve_path=f"{prefix}.components.resolve",
            )
            if index == 0:
                resolve_built_in = built_in

        engine_step = str(OmegaConf.select(cfg, "sim.engine.step.built_in") or "base")

        return cls(
            action_mode=action_mode,
            tool_calling_mode=tool_calling_mode,
            resolve_built_in=resolve_built_in,
            engine_step=engine_step,
        )


def _gm_has_tool_calling_override(cfg: DictConfig, prefix: str) -> bool:
    """True if a GM declares its own ``tool_calling`` (or a retired form) at ``prefix``.

    A declared override — or a retired ``tool_calling_mode``/``tool_calling: {mode: ...}``
    form — makes the global resolve-mode check skip this GM so the per-GM validator in
    build_game_masters governs. That surfaces either the effective-mode mismatch or the
    targeted migration error (game_masters._gm_tool_calling_mode) instead of a generic
    global resolve-mismatch error.
    """
    if OmegaConf.select(cfg, f"{prefix}.tool_calling_mode") is not None:
        return True
    alias = OmegaConf.select(cfg, f"{prefix}.tool_calling")
    if alias is None:
        return False
    if isinstance(alias, Mapping):
        # A retired mapping form is still an override attempt: routing it here lets the
        # targeted migration error surface per-GM instead of a generic global one.
        return True
    return bool(str(alias).strip())


def _globally_governed_gm_prefixes(cfg: DictConfig) -> list[str]:
    """Config prefixes of the GMs whose resolver the global tool_calling mode governs.

    GMs that declare their own ``tool_calling``/``tool_calling_mode`` are validated
    per-GM in build_game_masters against their effective mode, so they are skipped
    here to avoid checking them against the (possibly different) global mode.
    """
    gms = OmegaConf.select(cfg, "env.gm_orchestration.gms")
    if isinstance(gms, (list, tuple, ListConfig)) and gms:
        prefixes = [f"env.gm_orchestration.gms.{idx}" for idx in range(len(gms))]
    else:
        prefixes = ["env.gm"]
    return [prefix for prefix in prefixes if not _gm_has_tool_calling_override(cfg, prefix)]
