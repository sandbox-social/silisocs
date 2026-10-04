"""The backend contract: what a custom backend declares and implements.

A backend subclasses :class:`BackendApp`, implements ``name()`` and
``description()``, and exposes ``@app_action`` methods; everything else is optional
(``initialize``/``update``/``observe`` hooks, ``get_state``/``set_state`` for
checkpoints, and the capability ClassVars below). The machinery it inherits lives
beside this module: :mod:`.actions` (declaring actions), :mod:`.action_surface`
(catalog, filters, invocation, tool schemas) and :mod:`.event_log` (loggers,
episode stamping, the committed-events mirror).
"""

from __future__ import annotations

import abc
import dataclasses
import typing
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any

from silisocs.environments.backends.action_surface import COLOR_TYPE, ActionSurface
from silisocs.environments.backends.actions import (
    ActionDescriptor,
    ActionResult,
    Parameter,
    app_action,
)
from silisocs.environments.backends.event_log import COMMITTED_EVENTS_KEY, EventLog
from silisocs.environments.backends.event_semantics import EventSemantics
from silisocs.runtime.types import ActionOutput

__all__ = [
    "COLOR_TYPE",
    "COMMITTED_EVENTS_KEY",
    "ActionDescriptor",
    "ActionResult",
    "BackendApp",
    "Parameter",
    "VisualizerSpec",
    "app_action",
]


@dataclasses.dataclass(frozen=True)
class VisualizerSpec:
    """How a backend's optional read-only visualizer is served.

    Every field is optional; declare the delivery path(s) your viewer has:

    ``app_factory`` (``"module:function"``) names a callable taking a
    :class:`~silisocs.environments.backends.viewer.ViewerSource` (the run
    directory, the game master, and its database if it has one) and returning
    an ASGI app. Studio mounts it in-process: same origin, no subprocess, no
    port, no readiness race. This is the path every shipped visualizer takes,
    and the only one a backend without a database (an in-memory backend
    rendering from checkpoints or event logs; ``requires_database=False``) can
    use.

    ``module``/``env_var``/``default_port``/``port_env`` describe the standalone
    ``python -m <module>`` server: ``env_var`` names the database it opens and
    ``port_env`` (default ``SILISOCS_VIEWER_PORT``) overrides ``default_port``.
    :func:`~silisocs.environments.backends.viewer.run_standalone` serves an
    ``app_factory`` that way; ``module`` is also the fallback Studio launches for
    a viewer that is not an ASGI app.
    """

    env_var: str | None = None
    module: str | None = None
    default_port: int | None = None
    port_env: str = "SILISOCS_VIEWER_PORT"
    app_factory: str | None = None
    requires_database: bool = True


class BackendApp(ActionSurface, EventLog, metaclass=abc.ABCMeta):
    """Base class for environment backends that agents can interact with.

    Extend this class and decorate any method that should be callable from the
    simulation with ``@app_action``. The base contract is intentionally
    domain-neutral: apps expose callable actions, can provide observations, and
    may opt into a generic initialization hook. Social backends layer timeline
    behavior on top through :class:`SocialBackendApp`.
    """

    # Checkpoint capability contract (see docs/configuration.md#checkpointing).
    # ``provides_checkpoint_state``: get_state/set_state round-trip authoritative
    # state, so a checkpoint restores this backend directly from its snapshot.
    # Backends that leave it False (e.g. live external servers) must rely on a
    # configured ``sim.checkpoint.restore`` strategy instead. Action-event replay
    # is one such strategy: a backend opts in by declaring ``replay_mapper`` below
    # (or registering one for its backend_type, runtime/checkpointing/replay_mappers.py).
    # Declared on the base (not left to each subclass), so every read is a plain
    # attribute access: `backend.provides_checkpoint_state`, never a getattr default.
    provides_checkpoint_state: typing.ClassVar[bool] = False
    # Opt-in guarantee that restoring a checkpoint creates an independent world
    # instead of reconnecting to, mutating, or replaying into shared external
    # state. Branch planners use this capability, not backend type names.
    supports_checkpoint_branching: typing.ClassVar[bool] = False
    visualizer: typing.ClassVar[VisualizerSpec | None] = None
    # Optional aggregate semantics for shared or externally declared event
    # shapes: an EventSemantics instance or the portable {roles, fields, labels}
    # mapping. Most backends declare tags and fields directly on each
    # @app_action; decorator declarations MERGE with this (declared wins per
    # entry), so a subclass adding a tagged action extends the semantics.
    event_semantics: typing.ClassVar[
        Mapping[str, Mapping[str, Sequence[str]]] | EventSemantics | None
    ] = None
    # Labels this class logs that change no replayable state (reads, setup rows,
    # the finish no-op). Declare only your own: the replay restore strategy skips
    # every label in replay_skipped_labels() (the union over the class's MRO)
    # before a replay mapper sees the row.
    non_replayable_labels: typing.ClassVar[frozenset[str]] = frozenset({"finish_action_episode"})
    # Replay opt-in for the built-in action-event replay restore strategy: a plain
    # function ``(label, data) -> ActionOutput | None`` mapping one logged event to
    # the action that redoes it (declare with ``staticmethod``). Subclasses inherit it.
    replay_mapper: typing.ClassVar[
        staticmethod[[str, Mapping[str, Any]], ActionOutput | None] | None
    ] = None

    # The component built-ins a game master uses for a slot its config leaves
    # empty, by role. A tier with its own observation/action grammar overrides it.
    default_components: typing.ClassVar[Mapping[str, str]] = MappingProxyType(
        {"observe": "app_observation", "resolve": "generic_action"}
    )

    @classmethod
    def replay_skipped_labels(cls) -> frozenset[str]:
        """Return every ``non_replayable_labels`` declared by this class and its bases."""
        return frozenset().union(*(vars(k).get("non_replayable_labels", ()) for k in cls.__mro__))

    @abc.abstractmethod
    def name(self) -> str:
        """Return the name of the app."""
        raise NotImplementedError

    @abc.abstractmethod
    def description(self) -> str:
        """Return a description of the app."""
        raise NotImplementedError

    def initialize(self, agent_names: list[str], **kwargs: Any) -> None:
        """Optional generic app setup hook.

        Game-master-owned backend initializers call this only for backends that
        opt into the generic ``app_initialize`` path. Social backends should
        prefer explicit setup helpers consumed by the social backend
        initializer.
        """
        del agent_names, kwargs

    def update(self, *, step: int, agent_names: Sequence[str], context: Any | None = None) -> None:
        """Optional per-step world update hook for backend-owned state."""
        del step, agent_names, context

    def get_state(self) -> dict[str, Any]:
        """Return serializable backend state for checkpoints.

        Only the backend's OWN state: the committed-events mirror is saved beside
        it by :meth:`checkpoint_state`, so no backend writes it.
        """
        return {}

    def set_state(self, state: dict[str, Any]) -> None:
        """Restore backend state from a checkpoint payload (what ``get_state`` returned)."""
        del state

    @typing.final
    def checkpoint_state(self) -> dict[str, Any]:
        """Return the checkpoint payload: :meth:`get_state` plus the committed-events mirror.

        The one entry point a checkpoint uses (never ``get_state`` directly), so
        every snapshot backend round-trips its mirror (labels AND episodes) without
        writing a line for it. The mirror sits under the reserved
        :data:`COMMITTED_EVENTS_KEY`, which ``get_state`` must not use.
        """
        state = dict(self.get_state())
        if COMMITTED_EVENTS_KEY in state:
            raise ValueError(
                f"{type(self).__name__}.get_state() returned the reserved key "
                f"{COMMITTED_EVENTS_KEY!r}: the committed-events mirror is checkpointed "
                "for you by checkpoint_state(); drop it from get_state()."
            )
        state[COMMITTED_EVENTS_KEY] = self._committed_events_state()
        return state

    @typing.final
    def restore_checkpoint_state(self, state: Mapping[str, Any]) -> None:
        """Restore a :meth:`checkpoint_state` payload: :meth:`set_state`, then the mirror.

        The mirror is restored before ``set_state`` (so a replaying backend can
        read the history it re-executes through :meth:`iter_committed_events`) and
        again after it (so actions re-fired during that replay leave the mirror
        exactly as checkpointed).
        """
        if not isinstance(state, Mapping):
            raise TypeError(f"{type(self).__name__} checkpoint state must be a mapping.")
        own_state = dict(state)
        events = own_state.pop(COMMITTED_EVENTS_KEY, None)
        self._restore_committed_events(events)
        self.set_state(own_state)
        self._restore_committed_events(events)

    def observe(
        self, actor_name: str, *, step: int | None = None, flow_tag: str = "default"
    ) -> str:
        """Return a domain-specific observation string for an actor.

        The ``app_observation`` component calls it with the current episode ``step``
        and the actor's ``flow_tag``. An override declares any extra keyword params it
        reads (e.g. ``limit``); the component forwards its config ``params`` to them
        and refuses, at build, a param the signature does not declare.
        """
        del actor_name, step, flow_tag
        return ""

    def finalize(self) -> None:
        """Optional hook run once when the episode loop ends (before the run is recorded).

        The place for work no later step would do: a round game resolves the final
        round here, since :meth:`update` runs at the start of a step and the last
        step has none after it. Not called when the run fails mid-loop.
        """

    def shutdown(self) -> None:
        """Release held resources (threads, connections) at run end; safe to call twice."""

    @app_action(
        selectable_name="FINISHED",
        description="To be used when desirable actions for current timestep have been conducted.",
        tags=("control",),
    )
    def finish_action_episode(self, agent_name: str = "") -> str:
        """No-op terminal action for open-ended loops and constrained action sets."""
        del agent_name
        return "Finished action episode"
