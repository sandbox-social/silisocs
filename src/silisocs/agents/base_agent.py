"""The :class:`Agent` interface every agent runtime implements.

A custom agent implements ``name``, ``observe`` and ``act`` (returning an
``ActionOutput``); ``_call_model`` routes a context and action spec to the bound
model. Shared primitives live beside it and are re-exported here:
:mod:`.model_call` (:func:`plan_model_call`) and :mod:`.history`
(:func:`history_size`, :func:`text_items`, :class:`ObservationWindow`).
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, ClassVar

from silisocs.agents.history import ObservationWindow, history_size, text_items
from silisocs.agents.model_call import ModelCallPlan, plan_model_call
from silisocs.runtime.types import ActionOutput, ActionSpec

if TYPE_CHECKING:
    from silisocs.runtime.language_models import LanguageModel

__all__ = [
    "Agent",
    "ModelCallPlan",
    "ObservationWindow",
    "history_size",
    "plan_model_call",
    "text_items",
]


class Agent(ABC):
    """Abstract base class for social-media simulation agents.

    All agents, whether component-based or custom implementations, must
    implement these core methods.
    """

    # Declared capability: this agent consumes the bare ``EPISODE: <n>`` observation
    # (it follows a pre-scripted, episode-keyed plan) instead of the backend's
    # observation. Every game master serves that observation to an acting agent
    # declaring it, whatever observe component is configured for its flow.
    wants_episode_observation: ClassVar[bool] = False
    # Declared capability: this agent reads the action prompt's text to learn which
    # actions exist. An agent that never does (a scripted plan) declares False, so a
    # text-mode game master need not carry a prompt for it.
    reads_action_prompt: ClassVar[bool] = True

    def __init__(self, model: LanguageModel) -> None:
        """Store the language model used by this agent."""
        self._model = model

    @property
    def model(self) -> LanguageModel:
        """Return the language model bound to this agent."""
        return self._model

    @property
    @abstractmethod
    def name(self) -> str:
        """Return the agent's display name.

        Returns
        -------
        str
            The agent's name used in logs and output.
        """

    @abstractmethod
    def observe(self, observation: str) -> None:
        """Process an observation from the environment.

        Called at the start of each action cycle to inform the agent about the
        current state of the social-media timeline or environment.

        Parameters
        ----------
        observation : str
            A text observation (timeline, episode number, etc.)
        """

    def initialize(self, context: Any | None = None) -> None:
        """Initialize the agent before the simulation loop starts.

        Runtime initializers may pass shared memories, specific memories, or
        other setup context here. Simple custom agents can ignore it.
        """
        del context

    def get_state(self) -> dict[str, Any]:
        """Return serializable agent state for checkpoints."""
        return {}

    def set_state(self, state: dict[str, Any]) -> None:
        """Restore agent state from a checkpoint payload."""
        del state

    @abstractmethod
    def act(self, action_spec: Any) -> ActionOutput:
        """Generate the next action based on the current action specification.

        Called to request an action from the agent. The action_spec encodes the
        current context and desired behavior for this action cycle.

        Parameters
        ----------
        action_spec : Any
            ActionSpec object providing context, prompts, and constraints.

        Returns
        -------
        ActionOutput
            A typed action response for the engine and game master to resolve.
        """

    async def act_async(self, action_spec: Any) -> ActionOutput:
        """Async twin of :meth:`act`, used by the asyncio turn executor.

        The default runs the sync ``act`` on a helper thread, so an agent that
        only implements ``act`` is blocking-safe under the asyncio executor and
        mixes freely with async-native agents in the same step. Override this
        (typically routing through :meth:`_call_model_async`) to act on the
        event loop itself, where thousands of turns can be in flight at once.
        Sync ``act`` remains the required contract; this override is optional.
        """
        return await asyncio.to_thread(self.act, action_spec)

    def _call_model(self, context: str, action_spec: ActionSpec) -> ActionOutput:
        """Route one curated agent context and action spec to the bound model.

        Agent subclasses should build their local context inside ``act()`` and
        then call this helper to sample the correct model method for the
        requested output type.
        """
        plan = plan_model_call(context, action_spec)
        return plan if isinstance(plan, ActionOutput) else plan.run(self.model)

    async def _call_model_async(self, context: str, action_spec: ActionSpec) -> ActionOutput:
        """Async twin of :meth:`_call_model` for ``act_async`` implementations.

        Awaits the model's ``<method>_async`` twin when it provides one (native
        or the thread-wrapping default on :class:`LanguageModel`); a duck-typed
        model without async twins falls back to its sync method on a helper
        thread, so any model works here.
        """
        plan = plan_model_call(context, action_spec)
        return plan if isinstance(plan, ActionOutput) else await plan.run_async(self.model)
