"""Generic native observation components for game masters."""

from __future__ import annotations

import warnings
from collections.abc import Mapping, Sequence
from typing import Any

from silisocs.environments.gm.components.base import (
    ObservationComponent as ObservationComponentBase,
)
from silisocs.runtime.class_loading import reject_unsupported_kwargs, supported_kwargs
from silisocs.runtime.types import flow_of


def episode_observation(backend: Any) -> str:
    """The bare ``EPISODE: <n>`` observation a fixed/pre-scripted agent parses."""
    return f"EPISODE: {backend.current_episode()}"


class ObservationComponent(ObservationComponentBase):
    """Base class for native per-agent observation components.

    Owns what every observe component shares: the backend, the agent -> flow tags,
    and the ``episode_observation_flows`` short-circuit — an agent whose flow is
    listed receives the bare ``EPISODE: <n>`` observation instead of
    :meth:`observe_agent` (how fixed/pre-scripted flows such as ``fixed_pre`` are
    wired). Subclasses implement :meth:`observe_agent`; the list is empty by default,
    so no flow is short-circuited unless configured.
    """

    def __init__(
        self,
        *,
        backend: Any | None = None,
        agent_flow_tags: Mapping[str, str] | None = None,
        episode_observation_flows: Sequence[str] | None = None,
        episode_observation_flow: str | None = None,
        model: Any | None = None,
        agent_names: Sequence[str] = (),
    ) -> None:
        del model
        super().__init__()
        self._backend: Any = backend
        self._agent_names = list(agent_names)
        self._agent_flow_tags = dict(agent_flow_tags or {})
        flows = list(episode_observation_flows or ())
        if episode_observation_flow is not None:
            warnings.warn(
                "observe param episode_observation_flow (singular) is deprecated; use "
                "episode_observation_flows: [<flow>] instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            flows.append(episode_observation_flow)
        self._episode_observation_flows = frozenset(
            str(flow).strip() for flow in flows if str(flow).strip()
        )

    def _agent_name(self, agent_name: str) -> str:
        return str(agent_name or "").strip()

    def flow_for(self, agent_name: str) -> str:
        """The flow tag of ``agent_name`` (``default`` when untagged)."""
        return flow_of(self._agent_flow_tags, agent_name)

    def make_observation(self, agent_name: str) -> str:
        name = self._agent_name(agent_name)
        flow = self.flow_for(name)
        if flow in self._episode_observation_flows:
            return episode_observation(self._backend)
        return self.observe_agent(name, flow)

    def observe_agent(self, agent_name: str, flow: str) -> str:
        """Return ``agent_name``'s observation (its flow is not short-circuited)."""
        del agent_name, flow
        return ""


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
        model: Any | None = None,
        agent_names: Sequence[str] = (),
        context: Any | None = None,
        **observe_params: Any,
    ):
        """Initialize a generic app-backed observation component."""
        del context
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
            model=model,
            agent_names=agent_names,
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
