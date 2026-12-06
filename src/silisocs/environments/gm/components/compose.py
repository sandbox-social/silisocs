"""``compose``: a component made of components of its own role.

A built-in of the initialize, observe and update roles. Its ``parts`` param lists
ordinary slots of the same role, run in order (an observation joins theirs). A part
is built like any component, given the game master's backend — or, when it names
one with ``backend:``, only that one of the game master's several backends (its
observation then headed ``[<backend>]``, as the backend's actions are prefixed):

.. code-block:: yaml

    observe:
      built_in: compose
      params:
        parts:
          - {backend: feed, built_in: timeline_every_turn}
          - {backend: market}                  # the market's default observation
    update:
      built_in: compose
      params:
        parts:
          - {built_in: app_update}             # every backend's own update
          - {class_path: my_project.TownNews}  # then a rule of the town's

A compose is one component to the game master: flow routing,
``set_component_params``, hot-swap and checkpoints treat it as one, and its parts'
state checkpoints inside it (``set_component_params(..., backend=<name>)`` retunes
only the parts running on that backend). A custom compose subclasses one of these and reads
``self.parts`` (and ``self.part_backends``, each part's named backend or ``""``).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from typing import Any

from silisocs.environments.gm.backend_set import BackendSet
from silisocs.environments.gm.components.backend_use import component_backend, context_for
from silisocs.environments.gm.components.base import (
    BaseComponent,
    ComponentState,
    InitializeComponent,
    ObservationComponent,
    UpdateComponent,
)


class ComposedComponent(BaseComponent):
    """What every ``compose`` shares: its parts, retuned and checkpointed together."""

    parts: tuple[Any, ...] = ()
    # The backend each part names ("": it was given the game master's backend).
    part_backends: tuple[str, ...] = ()

    def _set_parts(self, parts: Sequence[tuple[str, Any]]) -> None:
        self.part_backends = tuple(name for name, _ in parts)
        self.parts = tuple(part for _, part in parts)

    def check_params(self, params: Mapping[str, Any]) -> set[str]:
        names = super().check_params(params)
        for part in self.parts:
            names.update(part.check_params(params))
        return names

    def set_params(self, params: Mapping[str, Any]) -> set[str]:
        applied = super().set_params(params)
        for part in self.parts:
            applied.update(part.set_params(params))
        return applied

    def _made_of(self) -> list[dict[str, str]]:
        """Each part's backend and class, so a checkpoint restores state into its own part."""
        return [
            {"backend": name, "class": f"{type(part).__module__}.{type(part).__qualname__}"}
            for name, part in zip(self.part_backends, self.parts, strict=True)
        ]

    def get_state(self) -> ComponentState:
        states = [dict(part.get_state()) for part in self.parts]
        if not any(states):
            return {}
        return {
            "parts": [
                {**made, "state": state}
                for made, state in zip(self._made_of(), states, strict=True)
            ]
        }

    def set_state(self, state: Mapping[str, Any]) -> None:
        saved = [dict(entry) for entry in dict(state or {}).get("parts") or []]
        if not saved:
            return
        was = [{key: entry.get(key) for key in ("backend", "class")} for entry in saved]
        if was != self._made_of():
            raise ValueError(
                f"compose was saved made of {was}, but is now made of {self._made_of()}."
            )
        for part, entry in zip(self.parts, saved, strict=True):
            part.set_state(entry.get("state") or {})


def leaf_components(component: Any) -> list[Any]:
    """The update components the game master runs for ``component``, in order.

    A ``compose``'s parts, recursively, so each gets the roster it declares; a compose
    that overrides ``update`` runs its parts itself, so it is run as one component.
    """
    if not isinstance(component, ComposedUpdate) or type(component).update is not (
        ComposedUpdate.update
    ):
        return [component]
    return [leaf for part in component.parts for leaf in leaf_components(part)]


def on_backend(component: Any, given: Any, member: Any) -> list[Any]:
    """The components within ``component``, given backend ``given``, that run on ``member``.

    ``component`` itself when it runs on ``member``; else, for a compose, its parts'
    (a part naming a backend runs on it, any other on what the compose runs on).
    """
    runs_on = component_backend(type(component), given, path=type(component).__name__)
    if runs_on is member:
        return [component]
    if not isinstance(component, ComposedComponent):
        return []
    return [
        found
        for name, part in zip(component.part_backends, component.parts, strict=True)
        for found in on_backend(part, runs_on.backends[name] if name else runs_on, member)
    ]


def backends_run_on(component: Any, given: Any) -> list[Any]:
    """The backends ``component``, given backend ``given``, runs on (a compose: its parts')."""
    runs_on = component_backend(type(component), given, path=type(component).__name__)
    if isinstance(component, ComposedComponent):
        return [
            backend
            for name, part in zip(component.part_backends, component.parts, strict=True)
            for backend in backends_run_on(part, runs_on.backends[name] if name else runs_on)
        ]
    return list(runs_on.backends.values()) if isinstance(runs_on, BackendSet) else [runs_on]


class ComposedInitialize(ComposedComponent, InitializeComponent):
    """Initialize each part in order."""

    def __init__(self, *, parts: Sequence[tuple[str, Any]]) -> None:
        super().__init__()
        self._set_parts(parts)

    def initialize(self, *, agents: Sequence[Any], gm_context: Any, context: Any) -> None:
        for name, part in zip(self.part_backends, self.parts, strict=True):
            part_context = (
                dataclasses.replace(
                    gm_context, backend=getattr(gm_context.backend, "backends", {})[name]
                )
                if name
                else context_for(part, gm_context)
            )
            part.initialize(agents=agents, gm_context=part_context, context=context)


class ComposedObservation(ComposedComponent, ObservationComponent):
    """Each part's observation, in order, joined (a part with nothing to say is left out).

    A part naming a backend is headed ``[<backend>]``. Lock-free exactly when every
    part is.
    """

    def __init__(
        self,
        *,
        parts: Sequence[tuple[str, Any]],
        backend: Any | None = None,
        agent_flow_tags: Mapping[str, str] | None = None,
        episode_observation_flows: Sequence[str] | None = None,
        episode_observation_flow: str | None = None,
    ) -> None:
        super().__init__(
            backend=backend,
            agent_flow_tags=agent_flow_tags,
            episode_observation_flows=episode_observation_flows,
            episode_observation_flow=episode_observation_flow,
        )
        self._set_parts(parts)
        self.read_only = all(getattr(part, "read_only", False) for part in self.parts)

    def observe_agent(self, agent_name: str, flow: str) -> str:
        del flow
        sections = []
        for name, part in zip(self.part_backends, self.parts, strict=True):
            text = str(part.make_observation(agent_name)).strip()
            if text:
                sections.append(f"[{name}]\n{text}" if name else text)
        return "\n\n".join(sections)


class ComposedUpdate(ComposedComponent, UpdateComponent):
    """Update each part in order.

    The game master runs a compose's parts itself (:func:`leaf_components`), so each
    gets the roster it declares (``requires_full_roster``). A subclass overriding
    ``update`` is run as one component instead: it gets the roster it declares, and
    every part it runs gets ``agents``.
    """

    def __init__(self, *, parts: Sequence[tuple[str, Any]]) -> None:
        super().__init__()
        self._set_parts(parts)

    def update(self, *, step: int, agents: Sequence[Any], context: Any | None = None) -> None:
        for part in self.parts:
            part.update(step=step, agents=agents, context=context)


__all__ = [
    "ComposedComponent",
    "ComposedInitialize",
    "ComposedObservation",
    "ComposedUpdate",
    "backends_run_on",
    "leaf_components",
    "on_backend",
]
