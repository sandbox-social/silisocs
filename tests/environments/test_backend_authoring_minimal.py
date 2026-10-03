"""A custom backend written like the docs/backends.md example works end to end.

The framework machinery — argument parsing, omitted-optional defaults, the
``raise ValueError`` rejection idiom, the state lock, cached action metadata,
checkpoint replay — must stay invisible: the author writes only ``name``,
``description``, ``@app_action`` methods, and ``observe``.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import textwrap
import threading
import typing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from silisocs.environments.backends.base import BackendApp, Parameter, app_action
from silisocs.environments.backends.factory import create_backend_app
from silisocs.environments.backends.public_goods.app import PublicGoodsApp
from silisocs.environments.backends.resource_market.app import ResourceMarketApp
from silisocs.environments.backends.social.app import CustomVerb, SocialBackendApp
from silisocs.environments.backends.twitter_like.engine import TwitterLikePlatform
from silisocs.environments.gm.components.observe import AppObservationComponent
from silisocs.environments.gm.components.social_media.observe import TimelineMakeObservation
from silisocs.environments.gm.components.social_media.resolve import ParsedActionResolveComponent
from silisocs.runtime.telemetry.collector import SimMetricsCollector

_DOCS = Path(__file__).resolve().parents[2] / "docs" / "backends.md"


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


def test_the_backend_guide_example_runs_verbatim() -> None:
    """docs/backends.md's "implement a new generic environment" code must work as written."""
    block = re.search(
        r"```python\n(\s*from silisocs[^`]*class YourBackendApp[^`]*)```", _DOCS.read_text()
    )
    assert block is not None
    namespace: dict[str, Any] = {}
    exec(textwrap.dedent(block.group(1)), namespace)
    app = namespace["YourBackendApp"]()
    app.initialize(["Ada"])
    assert app.invoke_action_detailed("act", {"agent_name": "Ada", "value": 2})[0] is True
    assert app.invoke_action_detailed("act", {"agent_name": "Ada", "value": 0})[0] is False
    assert app.observe("Ada") == "Your score: 2"


class _Fragile(BackendApp):
    def name(self) -> str:
        return "fragile"

    def description(self) -> str:
        return "fragile"

    @app_action
    def parse(self, agent_name: str) -> str:
        """Parse something (a bug: invalid JSON from library code).

        Args:
            agent_name: The acting agent.
        """
        return json.loads("{not json")


def test_value_error_subclasses_are_bugs_not_rejections() -> None:
    metrics = SimMetricsCollector.reset()
    committed, _ = _Fragile().invoke_action_detailed("parse", {"agent_name": "Ada"})
    assert committed is False
    assert metrics.counter("backend_action_errors") == 1  # JSONDecodeError is counted


def test_committed_log_order_matches_state_order() -> None:
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        app = Counter()
        app.initialize([f"a{i}" for i in range(32)])
        with ThreadPoolExecutor(32) as pool:
            list(
                pool.map(
                    lambda i: app.invoke_action_detailed("add", {"agent_name": f"a{i % 32}"}),
                    range(4000),
                )
            )
        totals = [int(e["data"]["message"].rsplit(" ", 1)[1]) for e in app.iter_committed_events()]
        per_agent: dict[str, list[int]] = {}
        for event, total in zip(app.iter_committed_events(), totals, strict=True):
            per_agent.setdefault(event["source_user"], []).append(total)
        assert all(seq == sorted(seq) for seq in per_agent.values())
    finally:
        sys.setswitchinterval(previous)


def test_optional_list_argument_parses_as_a_list() -> None:
    assert Parameter("x", list[str] | None, None, False).value_from_text("12,34") == ["12", "34"]


def test_contribution_amount_is_required() -> None:
    app = PublicGoodsApp()
    app.initialize(["A", "B"])
    committed, message = app.invoke_action_detailed("contribute", {"agent_name": "A"})
    assert committed is False and "Missing required argument" in message


def test_read_only_view_of_a_pre_rank_database(tmp_path: Path) -> None:
    path = str(tmp_path / "old.db")
    platform = TwitterLikePlatform(path)
    platform.create_users([("a", ""), ("b", "")])
    post_id = platform.create_post("a", "hi")
    platform.shutdown()
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE recommendations")
        conn.execute(
            "CREATE TABLE recommendations (user_id INTEGER, post_id INTEGER, recsys_type TEXT)"
        )
        conn.execute("INSERT INTO recommendations VALUES (2, ?, 'twitter')", (post_id,))
    view = TwitterLikePlatform(path, read_only=True)
    try:
        assert [p["id"] for p in view.get_recommendations("b", 5)] == [post_id]
    finally:
        view.shutdown()


class _LockCheckingBackend(SocialBackendApp):
    """A social backend declaring one custom verb; records whether the lock was held."""

    held: list[bool]

    def name(self) -> str:
        return "lock-check"

    def description(self) -> str:
        return "Shout things."

    def custom_verbs(self) -> dict[str, CustomVerb]:
        return {"post": CustomVerb("shout", lambda content, _target: {"text": content})}

    @app_action
    def shout(self, agent_name: str, text: str) -> str:
        """Shout something."""
        self.held.append(self.state_lock._is_owned())  # type: ignore[attr-defined]
        return f"{agent_name}: {text}"

    def get_timeline_mode(self, *_args: Any, **_kwargs: Any) -> list[dict]:
        self.held.append(self.state_lock._is_owned())  # type: ignore[attr-defined]
        return []

    def format_timeline_for_observation(self, timeline: list[dict]) -> str:
        return ""


def test_custom_mode_and_timeline_observe_run_under_the_state_lock() -> None:
    backend = _LockCheckingBackend()
    backend.held = []
    result = ParsedActionResolveComponent(backend=backend).resolve(
        active_agent="Ada", action="ACTION TYPE: POST\nTARGET ID:\nCONTENT: hi\n"
    )
    assert result == "Ada: hi"
    TimelineMakeObservation(model=None, agent_names=["Ada"], backend=backend).make_observation(
        "Ada"
    )
    assert backend.held == [True, True]


def test_backend_app_body_is_the_authoring_contract() -> None:
    """Machinery lives in the mixins; the base class body stays the contract an author reads."""
    contract = {
        "name",
        "description",
        "initialize",
        "update",
        "observe",
        "shutdown",
        "get_state",
        "set_state",
        "checkpoint_state",
        "restore_checkpoint_state",
        "replay_skipped_labels",
        "finish_action_episode",
        "provides_checkpoint_state",
        "supports_checkpoint_branching",
        "visualizer",
        "event_semantics",
        "non_replayable_labels",
        "replay_mapper",
    }
    own = {name for name in vars(BackendApp) if not name.startswith("__") and name != "_abc_impl"}
    assert own == contract
