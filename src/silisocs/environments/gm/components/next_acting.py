"""Native next-acting components for game masters.

This slot is the home of ENVIRONMENT-derived selection (turn order, backend
state). Config-derived activity models (``activity_probability``,
``activity_markov``) live at the sim layer as participation policies —
``sim.engine.participation`` — which filter the step roster before any GM's
next_acting runs.
"""

from __future__ import annotations

from collections.abc import Sequence

from silisocs.environments.gm.components.base import ComponentState, NextActingComponent


class AllAgentsNextActing(NextActingComponent):
    """Select every configured agent."""

    def __init__(self, *, agent_names: Sequence[str]) -> None:
        super().__init__()
        self._agent_names = list(agent_names)

    def acting_agent_names(self) -> list[str]:
        """Return selected agent names."""
        return list(self._agent_names)


class FixedOrderNextActing(AllAgentsNextActing):
    """Select one agent per step in fixed cyclic order.

    Step ``s`` belongs to ``sequence[s % len(sequence)]``; that agent acts in
    whichever batch it is a candidate of (so flow grouping and multi-GM hops never
    skip it) and is absent when participation filtered it out. Selection is a pure
    function of the step, so resume and replay reproduce it with no state.
    """

    def __init__(self, *, sequence: Sequence[str] | None = None, agent_names: Sequence[str] = ()):
        super().__init__(agent_names=sequence or agent_names)
        self._step: int | None = None  # the last step the GM selected for

    def select_acting(self, candidates: Sequence[str], *, step: int) -> list[str]:
        self._step = step
        return [name for name in self.acting_agent_names() if name in candidates]

    def acting_agent_names(self) -> list[str]:
        """The current step's agent (the legacy surface, consistent with select_acting)."""
        if not self._agent_names:
            return []
        if self._step is None:
            raise RuntimeError(
                "fixed_order selects by step, but no step was announced: the engine must "
                "call the game master's update(step=...) before selecting turns."
            )
        return [self._agent_names[self._step % len(self._agent_names)]]

    def set_state(self, state: ComponentState) -> None:
        """Accept (and ignore) a pre-stateless checkpoint's ``idx`` cursor.

        Under the built-in engine that cursor always equalled the step count, which
        the step now supplies directly on every selection.
        """
        del state
