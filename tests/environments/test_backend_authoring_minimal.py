"""A custom backend written like the docs/backends.md example works end to end.

The framework machinery — argument parsing, omitted-optional defaults, the
``raise ValueError`` rejection idiom, the state lock, cached action metadata,
checkpoint replay — must stay invisible: the author writes only ``name``,
``description``, ``@app_action`` methods, and ``observe``.
"""

from __future__ import annotations

import sys
import threading
import typing
from typing import Any

from silisocs.environments.backends.base import BackendApp, Parameter, app_action
from silisocs.environments.backends.factory import create_backend_app
from silisocs.environments.backends.resource_market.app import ResourceMarketApp
from silisocs.environments.gm.components.observe import AppObservationComponent
from silisocs.runtime.telemetry.collector import SimMetricsCollector


class Counter(BackendApp):
    """The whole backend an author writes (no __init__, no hooks, no locks)."""

    def name(self) -> str:
        return "counter"

    def description(self) -> str:
        return "Count things."

    def initialize(self, agent_names: list[str], **kwargs: Any) -> None:
        self.totals = dict.fromkeys(agent_names, 0)

    @app_action
    def add(self, agent_name: str, amount: int = 1) -> str:
        """Add to your total.

        Args:
            agent_name: The acting agent.
            amount: How much to add.
        """
        if amount <= 0:
            raise ValueError("amount must be positive")
        self.totals[agent_name] += amount
        return f"{agent_name} now has {self.totals[agent_name]}"

    def observe(self, actor_name: str, **kwargs: Any) -> str:
        return f"{actor_name}: {self.totals[actor_name]}"


class _Logger:
    episode_idx = 0

    def __init__(self) -> None:
        self.rows: list[dict] = []

    def log(self, row: dict) -> None:
        self.rows.append(row)


def test_minimal_custom_backend_end_to_end() -> None:
    metrics = SimMetricsCollector.reset()
    app = Counter()
    app.action_logger = _Logger()
    app.initialize(["Ada"])

    # An omitted optional argument gets the method's own default (1), not None.
    assert app.invoke_action_detailed("add", {"agent_name": "Ada"}) == (True, "Ada now has 1")
    # Generic text mode parses the declared type.
    assert app.invoke_action_by_name("add", "agent_name: Ada\namount: 2") == "Ada now has 3"
    # Raising ValueError rejects: uncommitted, message to the agent, not an error.
    committed, message = app.invoke_action_detailed("add", {"agent_name": "Ada", "amount": -1})
    assert committed is False and "amount must be positive" in message
    assert metrics.counter("backend_action_errors") == 0
    assert [row["label"] for row in app.action_logger.rows] == ["add", "add"]

    component = AppObservationComponent(model=None, agent_names=["Ada"], backend=app)
    assert component.make_observation("Ada") == "Ada: 3"
    schema = app.generate_tool_schemas()
    add_schema = next(s for s in schema if s["function"]["name"] == "add")
    assert add_schema["function"]["parameters"]["properties"]["amount"]["type"] == "integer"
    app.shutdown()  # the default is a safe no-op
    app.shutdown()


def test_generic_text_arguments_parse_their_declared_types() -> None:
    def parse(kind: Any, text: str) -> Any:
        return Parameter("x", kind, None, True).value_from_text(text)

    assert parse(bool, "false") is False
    assert parse(list[int], "1, 2") == [1, 2]
    assert parse(typing.Optional[int], "7") == 7  # noqa: UP045 - exercising typing.Optional
    assert parse(typing.Literal["a", "b"], "a") == "a"


def test_alias_calls_still_get_the_actor_injected() -> None:
    app = Counter()
    app.set_action_aliases({"add": "increment"})
    assert app.action_accepts_param("increment", "agent_name")


def test_factory_keeps_backend_default_description() -> None:
    app = create_backend_app("messaging", app_description="")
    assert app.description() == "A direct-messaging channel between the participants."


def test_replaying_updates_the_mirror_without_writing_the_log() -> None:
    app = Counter()
    app.action_logger = _Logger()
    app.initialize(["Ada"])
    with app.replaying(3):
        app.invoke_action_detailed("add", {"agent_name": "Ada"})
    assert app.action_logger.rows == []
    [event] = app.iter_committed_events()
    assert event["episode"] == 3


def test_generic_observe_is_serialized_with_actions() -> None:
    """Lock-free observations used to race actions ('dictionary changed size').

    A tiny thread switch interval makes the unlocked version fail reliably.
    """
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        assert _race_errors() == []
    finally:
        sys.setswitchinterval(previous)


def _race_errors() -> list[BaseException]:
    app = ResourceMarketApp(initial_inventory={"food": 10**6})
    app.initialize(["a", "b"])
    component = AppObservationComponent(model=None, agent_names=["a", "b"], backend=app)
    errors: list[BaseException] = []

    def write() -> None:
        for _ in range(3000):
            app.invoke_action_detailed(
                "list_resource", {"agent_name": "a", "resource": "food", "quantity": 1, "price": 1}
            )

    def read() -> None:
        try:
            for _ in range(300):
                component.make_observation("b")
        except BaseException as exc:  # the race surfaces as RuntimeError
            errors.append(exc)

    threads = [threading.Thread(target=write)] + [threading.Thread(target=read) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return errors
