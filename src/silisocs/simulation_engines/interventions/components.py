"""Component interventions: retune component params, swap a stateless component."""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from typing import Any

from silisocs.environments.gm.components.roles import HOT_SWAPPABLE_ROLES
from silisocs.simulation_engines.interventions.base import (
    InterventionContext,
    InterventionHandler,
    apply_component_params,
    register_intervention,
    resolve_gm,
    validate_gm_target,
)

logger = logging.getLogger(__name__)


@register_intervention
class _SetComponentParams(InterventionHandler):
    """Generic mid-run component retuning: any parameter a component declares.

    ``set_recsys`` is sugar over this same dispatch; new tunables need only a
    ``runtime_tunable`` declaration on the component — no new intervention kind.
    """

    kind = "set_component_params"
    persistent = True
    allowed_keys = frozenset({"params", "gm", "backend"})

    def validate(
        self,
        action: Mapping[str, Any],
        *,
        gm_names: Collection[str],
        flow_names: Collection[str] = (),
    ) -> None:
        params = action.get("params")
        if not isinstance(params, Mapping) or not params:
            raise ValueError("set_component_params requires a non-empty 'params' mapping.")
        validate_gm_target(action, gm_names)

    def check(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        self._retune(action, ctx, dry_run=True)

    def apply(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        self._retune(action, ctx, dry_run=False)

    def _retune(
        self, action: Mapping[str, Any], ctx: InterventionContext, *, dry_run: bool
    ) -> None:
        gm = resolve_gm(action, ctx)
        params = dict(action["params"])
        backend = action.get("backend")
        applied = apply_component_params(
            gm, params, kind=self.kind, backend=backend, dry_run=dry_run
        )
        missing = sorted(set(params) - applied)
        if missing:
            on = f" running on backend '{backend}'" if backend else ""
            raise ValueError(
                f"set_component_params: no component of game master "
                f"'{getattr(gm, 'name', '')}'{on} accepts parameter(s) {missing}; components "
                "declare mid-run tunables via 'runtime_tunable'."
            )


@register_intervention
class _SetRecsys(InterventionHandler):
    """Sugar for ``set_component_params`` with ``params: {recsys_type: ...}``."""

    kind = "set_recsys"
    persistent = True
    allowed_keys = frozenset({"recsys_type", "gm", "backend"})

    def validate(
        self,
        action: Mapping[str, Any],
        *,
        gm_names: Collection[str],
        flow_names: Collection[str] = (),
    ) -> None:
        if not str(action.get("recsys_type") or "").strip():
            raise ValueError("set_recsys requires a non-empty 'recsys_type'.")
        validate_gm_target(action, gm_names)

    def check(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        self._retune(action, ctx, dry_run=True)

    def apply(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        self._retune(action, ctx, dry_run=False)

    def _retune(
        self, action: Mapping[str, Any], ctx: InterventionContext, *, dry_run: bool
    ) -> None:
        gm = resolve_gm(action, ctx)
        backend = action.get("backend")
        params = {"recsys_type": str(action["recsys_type"]).strip()}
        if not apply_component_params(gm, params, kind=self.kind, backend=backend, dry_run=dry_run):
            on = f" running on backend '{backend}'" if backend else ""
            raise ValueError(
                f"set_recsys: game master '{getattr(gm, 'name', '')}' has no recsys-aware "
                f"components{on} (none accepts a 'recsys_type' runtime parameter)."
            )


@register_intervention
class _SwapComponent(InterventionHandler):
    """Hot-swap a STATELESS GM component (``observe`` | ``next_acting`` | ``update``).

    Delegates to the game master's ``rebuild_component`` seam, which rebuilds the
    component from its ``slot`` with the GM's live wiring and refuses the swap when
    either the outgoing or the freshly built incoming component carries non-empty
    ``get_state()`` — a stateful component (e.g. the recsys updater) is retuned via
    ``set_component_params`` instead, never replaced. ``resolve`` / ``action_prompt``
    are excluded (coupled to per-GM tool-calling compat); ``initialize`` is
    meaningless mid-run.
    """

    kind = "swap_component"
    persistent = True
    rebuilds_components = True
    allowed_keys = frozenset({"role", "slot", "gm"})

    def validate(
        self,
        action: Mapping[str, Any],
        *,
        gm_names: Collection[str],
        flow_names: Collection[str] = (),
    ) -> None:
        role = str(action.get("role") or "").strip()
        if role not in HOT_SWAPPABLE_ROLES:
            raise ValueError(
                f"swap_component 'role' must be one of {list(HOT_SWAPPABLE_ROLES)} "
                f"(got {role!r}); resolve/action_prompt/initialize are not hot-swappable."
            )
        slot = action.get("slot")
        if not isinstance(slot, Mapping):
            raise ValueError(
                "swap_component requires a 'slot' mapping ({built_in|class_path, params})."
            )
        # Lazy import: configuration.validation imports THIS module for its own
        # intervention checks, so a top-level import here would be circular.
        from silisocs.runtime.configuration.validation import validate_component_slot_shape

        validate_component_slot_shape(slot, path="interventions.swap_component.slot")
        validate_gm_target(action, gm_names)

    def check(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        self._swap(action, ctx, dry_run=True)

    def apply(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        self._swap(action, ctx, dry_run=False)

    def _swap(self, action: Mapping[str, Any], ctx: InterventionContext, *, dry_run: bool) -> None:
        """Build the incoming component as the swap does; install it unless ``dry_run``."""
        gm = resolve_gm(action, ctx)
        rebuild = getattr(gm, "rebuild_component", None)
        if not callable(rebuild):
            raise ValueError(
                f"swap_component: game master '{getattr(gm, 'name', '')}' does not support "
                "component hot-swap (no rebuild_component method)."
            )
        rebuild(str(action["role"]).strip(), dict(action["slot"]), dry_run=dry_run)
