"""Flow routing for a game master's components: which component serves a flow.

A plain game master has one component per role (an empty flow map); a
flow-routing one maps each flow to a named instance per role (``flow_map`` in a
role's slot config).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from silisocs.environments.gm.components.roles import COMPONENT_ROLES
from silisocs.runtime.types import DEFAULT_FLOW_TAG


def component_key(
    flow_map: Mapping[str, Mapping[str, str]],
    *,
    flow: str,
    role: str,
) -> str:
    if not flow_map:
        return role
    role_map = flow_map.get(flow) or flow_map.get(DEFAULT_FLOW_TAG, {})
    return str(role_map.get(role, role) or role)


def build_flow_to_component_map(
    agent_flow_tags: Mapping[str, str],
    components_by_role: Mapping[str, Mapping[str, Any]],
    slot_cfg_by_role: Mapping[str, Any],
) -> dict[str, dict[str, str]]:
    flow_maps = {
        role: _normalize_flow_map(dict(slot_cfg_by_role.get(role) or {}).get("flow_map"))
        for role in COMPONENT_ROLES
    }
    flows = {str(flow or DEFAULT_FLOW_TAG) for flow in agent_flow_tags.values()}
    for flow_map in flow_maps.values():
        flows.update(flow_map)
    flows.add(DEFAULT_FLOW_TAG)

    # Sorted, not set order: _components_for_role runs initialize/update components
    # in this mapping's order, which must not depend on PYTHONHASHSEED.
    mapping: dict[str, dict[str, str]] = {}
    for flow in sorted(flows):
        mapping[flow] = {}
        for role in COMPONENT_ROLES:
            available = set(components_by_role[role])
            default_key = role if role in available else min(available)
            requested = (
                flow_maps[role].get(flow) or flow_maps[role].get(DEFAULT_FLOW_TAG) or default_key
            )
            mapping[flow][role] = _resolvecomponent_key(
                role=role,
                requested_key=requested,
                available_keys=available,
                flow=flow,
            )
    return mapping


def _normalize_flow_map(raw_flow_map: Any) -> dict[str, str]:
    if not isinstance(raw_flow_map, Mapping):
        return {}
    return {
        str(flow).strip(): str(component_key).strip()
        for flow, component_key in raw_flow_map.items()
        if str(flow).strip() and str(component_key).strip()
    }


def _resolvecomponent_key(
    *,
    role: str,
    requested_key: str,
    available_keys: set[str],
    flow: str,
) -> str:
    candidate = str(requested_key).strip()
    candidates = [candidate]
    prefix = f"{role}__"
    if not candidate.startswith(prefix):
        candidates.append(f"{prefix}{candidate}")
        candidates.append(f"{prefix}{re.sub(r'(?<!^)(?=[A-Z])', '_', candidate).lower()}")
    for item in candidates:
        if item in available_keys:
            return item
    raise ValueError(
        f"Invalid {role} flow_map for flow '{flow}': requested '{candidate}', "
        f"available keys are {sorted(available_keys)}."
    )
