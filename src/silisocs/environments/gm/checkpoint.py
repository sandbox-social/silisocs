"""A component game master's checkpoint payload: save and restore.

The game master's ``get_state``/``set_state`` delegate here. The payload carries
each component's state (and class, to detect a mid-run swap), the backend's
authoritative snapshot when it provides one, and a scheduling fingerprint that
warns when a resume re-routes agents to different flows.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from silisocs.environments.gm.components.base import BaseComponent

_LOGGER = logging.getLogger("silisocs.environments.gm.game_master")


def _class_id(obj: Any) -> str:
    """Fully-qualified class name, used to detect a mid-run component swap on resume."""
    cls = type(obj)
    return f"{cls.__module__}.{cls.__qualname__}"


def game_master_state(self: Any) -> dict[str, Any]:
    component_states = {
        key: component.get_state()
        for key, component in self._component_registry.items()
        if callable(getattr(component, "get_state", None))
    }
    state: dict[str, Any] = {
        "initialized": self._initialized,
        "components": component_states,
        # All component identities are branch-compatibility metadata. The
        # restore path still uses component_classes below only for stateful
        # swap handling; a branch planner needs to detect stateless swaps too.
        "component_types": {
            key: _class_id(component) for key, component in self._component_registry.items()
        },
        # agent->flow tags are re-materialized from config on resume, not from
        # the checkpoint. Record a fingerprint so a config change that would
        # silently mis-route checkpoint replay (or diverge the second half of a
        # run) is detected on restore. See set_state's validation below. The
        # flow->GM routing topology (flow_chains) is engine config, not GM state.
        "scheduling": {
            "agent_flow_tags": dict(self.agent_flow_tags),
            "owned_flows": list(self.owned_flows),
        },
    }
    # Record the class of each STATEFUL component so set_state can detect a
    # mid-run swap_component that replaced it and skip (not blind-apply) foreign
    # state onto the wrong class. Only stateful entries need it.
    stateful_classes = {
        key: _class_id(self._component_registry[key])
        for key, value in component_states.items()
        if value
    }
    if stateful_classes:
        state["component_classes"] = stateful_classes
    # Use the explicit capability signal, not dict-truthiness: a backend that
    # legitimately has empty state this step must still be marked authoritative,
    # while a non-snapshotable backend (e.g. a live external server) must be
    # left out so the restore path falls through to the configured restore
    # strategy.
    if getattr(self.backend, "provides_checkpoint_state", False):
        state["backend"] = {
            "backend_type": self.backend_type,
            "backend_class": _class_id(self.backend),
            "state": self.backend.checkpoint_state(),
        }
    return state


def restore_game_master_state(self: Any, state: Mapping[str, Any]) -> None:
    data = dict(state or {})
    self._initialized = bool(data.get("initialized", self._initialized))
    backend_payload = data.get("backend")
    if backend_payload is not None:
        _restore_backend_state(self, backend_payload)
    scheduling = data.get("scheduling")
    if isinstance(scheduling, Mapping):
        _warn_on_scheduling_drift(self, scheduling)
    component_states = data.get("components", {})
    if not isinstance(component_states, Mapping):
        return
    saved_classes = data.get("component_classes")
    saved_classes = saved_classes if isinstance(saved_classes, Mapping) else {}
    for key, value in component_states.items():
        component = self._component_registry.get(str(key))
        if component is not None:
            _restore_component_state(self, key, component, value, saved_classes.get(str(key)))


def _restore_backend_state(self: Any, backend_payload: Any) -> None:
    """Apply a checkpoint's authoritative backend snapshot after checking it fits."""
    if not isinstance(backend_payload, Mapping):
        raise TypeError("Game master checkpoint backend state must be a mapping.")
    backend_type = str(backend_payload.get("backend_type") or "")
    if backend_type and backend_type != self.backend_type:
        raise ValueError(
            f"Checkpoint backend type {backend_type!r} does not match "
            f"game master backend type {self.backend_type!r}."
        )
    # Compared only when present, like backend_type: checkpoints written
    # before the class was recorded must still resume.
    backend_class = str(backend_payload.get("backend_class") or "")
    if backend_class and backend_class != _class_id(self.backend):
        raise ValueError(
            f"Checkpoint backend class {backend_class!r} does not match "
            f"game master backend class {_class_id(self.backend)!r}."
        )
    backend_state = backend_payload.get("state")
    if not isinstance(backend_state, Mapping):
        raise TypeError("Game master checkpoint backend.state must be a mapping.")
    self.backend.restore_checkpoint_state(backend_state)


def _restore_component_state(
    self: Any, key: Any, component: Any, value: Any, expected: Any
) -> None:
    """Restore one component's checkpoint state (``expected``: its saved class id)."""
    if expected and _class_id(component) != str(expected):
        _LOGGER.warning(
            "Skipping checkpoint state for component %r on game master %r: the "
            "checkpoint saved %s but the live component is %s (a mid-run "
            "swap_component changed it). The live component keeps its fresh state.",
            key,
            self.name,
            expected,
            _class_id(component),
        )
        return
    if value and getattr(type(component), "set_state", None) is BaseComponent.set_state:
        raise ValueError(
            f"Component {key!r} on game master {self.name!r} saved non-empty state, "
            f"but {type(component).__name__} only inherits the no-op set_state(); "
            "implement set_state() so a resume restores it."
        )
    component.set_state(value)


def _warn_on_scheduling_drift(self: Any, checkpointed: Mapping[str, Any]) -> None:
    """Warn loudly if resume-time agent->flow tags diverge from the checkpoint.

    The agent->flow mapping (this GM's component-routing surface) is rebuilt
    from the live config, not restored from the checkpoint. If a tag changed,
    checkpoint replay routes historical events by the *new* tag, which can
    mis-route or raise. We warn rather than hard-fail because some changes
    (e.g. adding agents) are legitimate, but the divergence must be visible.
    We compare only agents present in BOTH maps, so a legitimate roster change
    (an agent added or removed) does not warn — only a changed existing tag.
    (The flow->GM routing topology is engine config, owned by the step strategy
    and the restore router; it is not checkpointed here.)
    """
    saved_tags = dict(checkpointed.get("agent_flow_tags") or {})
    live_tags = {str(k): str(v) for k, v in self.agent_flow_tags.items()}
    changed_tags = {
        agent: (saved_tags.get(agent), live_tags.get(agent))
        for agent in set(saved_tags) & set(live_tags)
        if str(saved_tags.get(agent)) != str(live_tags.get(agent))
    }
    if changed_tags:
        _LOGGER.warning(
            "Game master %r resumed with agent->flow tags that differ from the "
            "checkpoint (changed: %s). Checkpoint replay routes historical events "
            "by the current config, so this can mis-route actions. Resume with the "
            "original flow configuration unless the change is intentional.",
            self.name,
            changed_tags,
        )
