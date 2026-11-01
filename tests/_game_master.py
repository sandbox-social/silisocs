"""Test helpers: a backend acts only through a game master, which records it.

``recorded`` attaches a recorder to a bare backend (optionally with test loggers);
``game_master_over`` wraps one in a minimal game master; ``bridge_over`` gives a
harness Tool Bridge over a backend, executing through that game master.
"""

from __future__ import annotations

from typing import Any

from silisocs.agents.harness.bridge import ToolSurface
from silisocs.environments.backends.event_log import EventRecorder, attached_recorder
from silisocs.environments.gm.game_master import ComponentGameMaster


def recorded(backend: Any, **loggers: Any) -> Any:
    """Attach ``backend`` to a recorder (``action_logger=``... test doubles); return it."""
    recorder = attached_recorder(backend) or EventRecorder(**loggers)
    for name, logger in loggers.items():
        setattr(recorder, name, logger)
    return recorder.attach(backend)


def game_master_over(backend: Any, *, backend_type: str = "custom", **kwargs: Any) -> Any:
    """A minimal tool-calling game master around ``backend`` (keeps its recorder)."""
    params: dict[str, Any] = {
        "name": "gm",
        "backend": backend,
        "backend_type": backend_type,
        "components": {"initialize": {"built_in": "none"}, "resolve": {"built_in": "tool_calling"}},
        "tool_calling_mode": "single",
    }
    params.update(kwargs)
    return ComponentGameMaster(**params)


def bridge_over(
    backend: Any, agent_name: str, *, harness_logger: Any = None, **kwargs: Any
) -> ToolSurface:
    """A harness Tool Bridge over ``backend`` for ``agent_name``, through a game master."""
    gm = game_master_over(backend, **kwargs)
    return ToolSurface(
        backend=gm.backend,
        agent_name=agent_name,
        dispatch=lambda name, arguments: gm.execute_tool_call(agent_name, name, arguments),
        harness_logger=harness_logger,
        action_allowed=gm.resolve_component.action_allowed,
    )
