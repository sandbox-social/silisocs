"""Generic native observation components for game masters.

``ObservationComponent`` (the base every observe component subclasses) lives in
``components.base`` and is re-exported here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from silisocs.environments.gm.components.base import (
    ObservationComponent,
    episode_observation,
)
from silisocs.runtime.class_loading import reject_unsupported_kwargs, supported_kwargs


class AppObservationComponent(ObservationComponent):
    """Generic observation component that delegates to ``BackendApp.observe``.

    Its ``params`` (beyond the shared observe params) are forwarded to
    ``backend.observe(...)`` and validated at build against that method's declared
    keyword parameters, so a typo fails loudly instead of vanishing.
    """

    # Safe without the GM lock: ``observe()`` runs under the backend's own state
    # lock, which also serializes every action on that backend.
    read_only = True

    # Supplied by the component itself on every observe() call.
    _FRAMEWORK_OBSERVE_ARGS = frozenset({"actor_name", "step", "flow_tag"})

    def __init__(
        self,
        *,
        backend: Any | None = None,
        agent_flow_tags: Mapping[str, str] | None = None,
        episode_observation_flows: Sequence[str] | None = None,
        episode_observation_flow: str | None = None,
        context: Any | None = None,
        model: Any | None = None,
        agent_names: Sequence[str] = (),
        **observe_params: Any,
    ):
        """Initialize a generic app-backed observation component.

        ``context``/``model``/``agent_names`` are framework-offered and unused here;
        declaring them keeps them out of ``observe_params``.
        """
        del context, model, agent_names
        if "observation_params" in observe_params:
            raise TypeError(
                "AppObservationComponent(observation_params=...) was removed: pass the "
                "backend observe params as keyword params (the slot's params, e.g. limit=5)."
            )
        super().__init__(
            backend=backend,
            agent_flow_tags=agent_flow_tags,
            episode_observation_flows=episode_observation_flows,
            episode_observation_flow=episode_observation_flow,
        )
        observe = getattr(backend, "observe", None)
        if callable(observe) and observe_params:
            supported = supported_kwargs(observe)
            reject_unsupported_kwargs(
                observe,
                observe_params,
                supported=None if supported is None else supported - self._FRAMEWORK_OBSERVE_ARGS,
            )
        self._observe_params = dict(observe_params)

    def observe_agent(self, agent_name: str, flow: str) -> str:
        """Return the environment app observation for one agent."""
        backend = self._backend
        if backend is None or not callable(getattr(backend, "observe", None)):
            return ""
        with backend.state_lock:
            return str(
                backend.observe(
                    agent_name,
                    step=backend.current_episode(),
                    flow_tag=flow,
                    **self._observe_params,
                )
            )


class EpisodeObservation(ObservationComponent):
    """Return only the ``EPISODE: <n>`` observation (fixed/pre-scripted flows).

    With ``episode_observation_flows`` unset, every agent routed to this component
    sees the episode number; with it set, only agents of the listed flows do and the
    rest receive an empty observation.
    """

    # Reads only the backend's episode index; safe without the GM lock.
    read_only = True

    def observe_agent(self, agent_name: str, flow: str) -> str:
        del agent_name, flow
        return "" if self._episode_observation_flows else episode_observation(self._backend)


class NoObservation(ObservationComponent):
    """An empty observation (a compose part leaving one backend unshown on purpose)."""

    read_only = True

    def observe_agent(self, agent_name: str, flow: str) -> str:
        del agent_name, flow
        return ""


__all__ = [
    "AppObservationComponent",
    "EpisodeObservation",
    "NoObservation",
    "ObservationComponent",
    "episode_observation",
]
