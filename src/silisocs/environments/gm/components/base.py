"""Base interfaces for native game-master components."""

from __future__ import annotations

import logging
import warnings
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, ClassVar

from silisocs.environments.gm.components.action_filter import FlowActionFilter
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from silisocs.runtime.types import (
    FINISH_TOKENS,
    ActionOutput,
    ActionSpec,
    ResolveReport,
    flow_of,
)

_LOGGER = logging.getLogger(__name__)

ACTION_FLOW_FILTERED_COUNTER = "action_flow_filtered"
# One completed harness turn recorded by the game master (see ComponentGameMaster).
HARNESS_TURNS_COUNTER = "harness_turns"

ComponentState = Mapping[str, Any]


class BaseComponent:
    """Small native component base with optional checkpoint + runtime-tuning hooks."""

    # Parameter names that may be retuned mid-run (the ``set_component_params``
    # intervention, custom orchestration). For each declared name,
    # ``set_params`` calls ``set_<name>(value)`` when the component defines it,
    # otherwise assigns the same-named attribute. Undeclared names are ignored
    # (not applied), so one params mapping can address several components.
    runtime_tunable: ClassVar[frozenset[str]] = frozenset()

    # The backend interface this component calls beyond ``BackendApp`` (e.g.
    # ``SocialBackendApp`` for a timeline reader). The game master refuses to build
    # — or hot-swap in — a component whose backend is not an instance of it, so a
    # mismatch fails at build time instead of as an AttributeError mid-run.
    # None: any BackendApp.
    required_backend: ClassVar[type | None] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Warn when a subclass sets the deprecated ``requires_social_backend``.

        Only a truthy value warns: an explicit ``requires_social_backend = False``
        is how a subclass of a social component opts out of the requirement.
        """
        super().__init_subclass__(**kwargs)
        if vars(cls).get("requires_social_backend"):
            warnings.warn(
                f"{cls.__qualname__}.requires_social_backend is deprecated; declare "
                "required_backend = SocialBackendApp instead (still honoured).",
                DeprecationWarning,
                stacklevel=2,
            )

    def __init__(self) -> None:
        """Take no parameters, so a subclass's own ``__init__`` signature is its contract.

        A component without an ``__init__`` therefore accepts NO ``params``: the
        slot's strict check refuses any key at build instead of swallowing it.
        """

    def check_params(self, params: Mapping[str, Any]) -> set[str]:
        """Return the names in ``params`` this component would apply, changing nothing.

        Raises on a value the component refuses: ``set_params`` checks first, and a
        scheduled retune is checked before the run's first step. Override to
        validate a value, returning ``super().check_params(params)``.
        """
        names = {name for name in params if name in self.runtime_tunable}
        for name in names:
            if not callable(getattr(self, f"set_{name}", None)) and not hasattr(self, name):
                raise ValueError(
                    f"{type(self).__name__} declares runtime-tunable '{name}' but has "
                    f"neither a set_{name}() setter nor a '{name}' attribute."
                )
        return names

    def set_params(self, params: Mapping[str, Any]) -> set[str]:
        """Apply runtime-tunable parameters; return the names actually applied."""
        applied = self.check_params(params)  # A compose's include its parts' names.
        for name in (name for name in params if name in self.runtime_tunable):
            setter = getattr(self, f"set_{name}", None)
            if callable(setter):
                setter(params[name])
            else:
                setattr(self, name, params[name])
        return applied

    def get_state(self) -> ComponentState:
        return {}

    def set_state(self, state: Mapping[str, Any]) -> None:
        del state


class InitializeComponent(BaseComponent, ABC):
    """Base class for components that initialize one game master."""

    @abstractmethod
    def initialize(self, *, agents: Sequence[Any], gm_context: Any, context: Any) -> None:
        """Initialize backend/environment state for one game master."""


class NextActingComponent(BaseComponent, ABC):
    """Base class for components that select acting agents."""

    def select_acting(self, candidates: Sequence[str], *, step: int) -> list[str]:
        """Return the names among ``candidates`` that act at ``step``.

        The game master's entry point, called once per scheduled batch (so possibly
        several times per step, once per flow or chain hop). The default delegates
        to :meth:`acting_agent_names`, keeping components written against that
        original zero-argument surface working; the GM drops names outside
        ``candidates`` either way.
        """
        del candidates, step
        return self.acting_agent_names()

    @abstractmethod
    def acting_agent_names(self) -> list[str]:
        """Return selected agent names (the legacy, candidate-unaware surface)."""


class ActionPromptComponent(BaseComponent, ABC):
    """Base class for components that build one agent action prompt."""

    @abstractmethod
    def action_prompt(self, agent_name: str) -> ActionSpec:
        """Return an action spec for one agent."""


def episode_observation(backend: Any) -> str:
    """The bare ``EPISODE: <n>`` observation a fixed/pre-scripted agent parses."""
    return f"EPISODE: {backend.current_episode()}"


class ObservationComponent(BaseComponent):
    """Base class for components that build one agent observation.

    Implement :meth:`observe_agent` (the observation for an agent of a given flow)
    and the base supplies the rest: the backend, the agent -> flow tags, and the
    ``episode_observation_flows`` short-circuit — an agent whose flow is listed
    receives the bare ``EPISODE: <n>`` observation instead. A component that needs
    full control overrides :meth:`make_observation` itself.
    """

    # Declare True when make_observation neither mutates GM/component state nor
    # performs backend writes; the engine then skips the per-GM lock around it,
    # so a step's observation reads run concurrently (SQLite WAL reads on
    # thread-local connections are safe alongside the single writer). Defaults
    # to False so custom components keep the serialized path unless they opt in.
    read_only: bool = False
    # Defaults for a subclass whose own __init__ does not call super().__init__.
    _backend: Any = None
    _agent_flow_tags: Mapping[str, str] = MappingProxyType({})
    _episode_observation_flows: frozenset[str] = frozenset()

    def __init__(
        self,
        *,
        backend: Any | None = None,
        agent_flow_tags: Mapping[str, str] | None = None,
        episode_observation_flows: Sequence[str] | None = None,
        episode_observation_flow: str | None = None,
    ) -> None:
        self._backend = backend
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

    def flow_for(self, agent_name: str) -> str:
        """The flow tag of ``agent_name`` (``default`` when untagged)."""
        return flow_of(self._agent_flow_tags, agent_name)

    def make_observation(self, agent_name: str) -> str:
        """Return an observation for one agent."""
        name = str(agent_name or "").strip()
        flow = self.flow_for(name)
        if flow in self._episode_observation_flows:
            return episode_observation(self._backend)
        return self.observe_agent(name, flow)

    def observe_agent(self, agent_name: str, flow: str) -> str:
        """Return ``agent_name``'s observation (its flow is not short-circuited)."""
        raise NotImplementedError(
            f"{type(self).__name__} must implement observe_agent(agent_name, flow) "
            "or override make_observation(agent_name)."
        )


def is_finish_token(text: Any) -> bool:
    """Whether ``text`` (an action name or a bare agent output) is the finish signal."""
    return str(text or "").strip().upper().rstrip(".!") in FINISH_TOKENS


class ResolveComponent(BaseComponent, ABC):
    """Base class for components that resolve one agent action.

    The game master owns what every resolver shares: it short-circuits a completed
    harness turn before :meth:`resolve_action` is called, and binds the slot's
    ``flow_action_filters`` param (see :meth:`set_flow_action_filters`) so
    :meth:`action_allowed` — also applied by harness Tool Bridges — filters per flow
    for a custom resolver too. A resolver calls :meth:`action_allowed` before
    executing and answers a refusal with :meth:`reject_filtered_action`; it reports
    the turn-ending signal via ``ResolveReport(..., finished=...)``.
    """

    # True when this resolver consumes typed tool calls (``OutputType.TOOL_CALLS``).
    # Config validation keeps it aligned with the GM's tool-calling mode: a
    # tool-calling mode needs a resolver that consumes tool calls, and a text mode
    # one that does not.
    consumes_tool_calls: ClassVar[bool] = False

    # Whether filter names outside the backend catalog are legitimate literal verbs
    # (warned) rather than config typos (refused at build).
    literal_filter_tokens: ClassVar[bool] = False

    # The per-flow filter bound by set_flow_action_filters (None: no filtering).
    action_filter: FlowActionFilter | None = None

    @abstractmethod
    def resolve_action(self, agent_name: str, action: ActionOutput) -> str:
        """Resolve one action through the backend."""

    def set_flow_action_filters(
        self, raw: Any, *, backend: Any, agent_flow_tags: Mapping[str, str] | None
    ) -> None:
        """Bind ``{flow_tag: {enabled_actions, excluded_actions}}`` (falsy: no filter)."""
        self.action_filter = (
            FlowActionFilter(
                raw,
                backend=backend,
                agent_flow_tags=agent_flow_tags,
                literal_tokens=type(self).literal_filter_tokens,
            )
            if raw
            else None
        )

    def action_allowed(self, agent_name: str, action_name: str) -> bool:
        """Return whether ``agent_name``'s flow permits ``action_name``."""
        return self.action_filter is None or self.action_filter.allows(agent_name, action_name)

    def reject_filtered_action(self, agent_name: str, action_name: str) -> ResolveReport:
        """Count and log a flow-filtered action; return the message the agent observes."""
        SimMetricsCollector.get().increment_counter(ACTION_FLOW_FILTERED_COUNTER)
        flow = self.action_filter.flow_of(agent_name) if self.action_filter else "default"
        _LOGGER.warning(
            "Agent '%s' (flow '%s') attempted disallowed action '%s'; blocked by per-flow filter.",
            agent_name,
            flow,
            action_name,
        )
        return ResolveReport(
            f"Action '{action_name}' is not permitted for your role in this scenario. "
            "Choose a different action from your available options.",
            finished=False,
        )


class UpdateComponent(BaseComponent, ABC):
    """Base class for per-step GM update components."""

    # ``update`` receives the step's ACTIVE roster (the engine applies the
    # sim-level participation filter before GM updates). Declare True when the
    # component genuinely needs the full population every step; the game master
    # then passes its full roster instead. Prefer the default: full-roster
    # per-step work is what makes large populations O(N) per step.
    requires_full_roster: bool = False

    @abstractmethod
    def update(self, *, step: int, agents: Sequence[Any], context: Any | None = None) -> None:
        """Run one per-step update before actor selection."""


class NoOpUpdateComponent(UpdateComponent):
    """Update component that intentionally does nothing."""

    def __init__(self, **kwargs: Any) -> None:
        del kwargs
        super().__init__()

    def update(self, *, step: int, agents: Sequence[Any], context: Any | None = None) -> None:
        del step, agents, context
