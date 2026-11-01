"""A custom backend's mistakes surface as errors, not as empty output.

The contracts a backend author must satisfy used to be discoverable only by
noticing that something was missing: a swallowed logger wrote no events (a
game master now records every backend it owns), an empty allow-list exposed no actions, a checkpoint flag with no state
methods restored nothing, and a social component on a generic backend crashed
mid-run. Each of those now fails (or is repaired) where the cause is.
"""

from __future__ import annotations

import logging
from typing import Any, ClassVar

import pytest

from silisocs.environments.backends.base import BackendApp, app_action
from silisocs.environments.backends.event_semantics import (
    EventSemantics,
    event_semantics_for,
    register_event_semantics,
    resolve_event_semantics,
)
from silisocs.environments.backends.factory import build_game_master_backend, create_backend_app
from silisocs.environments.gm.components.factory import ComponentWiring, build_component
from silisocs.environments.gm.context import GameMasterContext
from silisocs.environments.gm.game_master import ComponentGameMaster
from silisocs.evaluations.vocabulary import HEALTH_COUNTERS
from silisocs.runtime.io.jsonl import flush_jsonl_writers
from silisocs.runtime.telemetry import SimMetricsCollector
from tests._game_master import recorded


class _PlainBackend(BackendApp):
    """A hand-written backend: no dataclass fields, a constructor that takes nothing."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__()

    def name(self) -> str:
        return "plain"

    def description(self) -> str:
        return "plain"

    @app_action(selectable_name="ping", description="Ping.")
    def ping(self, agent_name: str) -> str:
        self._log_action_event(source_user=agent_name, label="ping", data={})
        return "pong"


class _DeclaringBackend(_PlainBackend):
    @app_action(tags=("market.trade",), fields={"market.qty": "n"})
    def ping(self, agent_name: str, n: int = 1) -> str:
        return "pong"


class _NoActionsBackend(BackendApp):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__()

    def name(self) -> str:
        return "empty"

    def description(self) -> str:
        return "empty"


class _ClaimsCheckpointState(_PlainBackend):
    provides_checkpoint_state = True


class _HalfCheckpointState(_ClaimsCheckpointState):
    def get_state(self) -> dict[str, Any]:
        return {"episode": 1}  # set_state still inherited


class _WholeCheckpointState(_ClaimsCheckpointState):
    def get_state(self) -> dict[str, Any]:
        return {"episode": 1}

    def set_state(self, state: dict[str, Any]) -> None:
        pass


def _path(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def _build(cls: type, tmp_path, **cfg: Any) -> Any:
    return build_game_master_backend(
        {
            "backend_type": "custom_demo",
            "class_path": _path(cls),
            "output_dir": str(tmp_path),
            **cfg,
        },
        gm_name="gm",
    )


def _game_master(cls: type, tmp_path) -> ComponentGameMaster:
    return ComponentGameMaster(
        name="gm",
        backend_config={
            "backend_type": "custom_demo",
            "class_path": _path(cls),
            "output_dir": str(tmp_path),
        },
    )


def test_the_game_master_records_a_backend_whose_constructor_takes_nothing(tmp_path):
    """The trap: a swallowed logger kwarg used to mean an empty log and no error.

    The game master owns the log, so no constructor can lose it.
    """
    backend = _game_master(_PlainBackend, tmp_path).backend
    assert backend.recorder is not None
    backend.invoke_action_with_kwargs("ping", {"agent_name": "Ada"})
    flush_jsonl_writers()
    rows = (tmp_path / "action_events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1 and '"label": "ping"' in rows[0]


def test_a_backend_with_no_game_master_cannot_act(tmp_path):
    backend = _build(_PlainBackend, tmp_path)
    with pytest.raises(RuntimeError, match="no game master"):
        backend.invoke_action_with_kwargs("ping", {"agent_name": "Ada"})


def test_empty_allow_list_is_rejected_and_says_why(tmp_path):
    with pytest.raises(ValueError) as excinfo:
        _build(_PlainBackend, tmp_path, enabled_actions=[])
    message = str(excinfo.value)
    assert "enabled_actions: []" in message and "enabled_actions: null" in message
    assert "'ping'" in message  # the declared actions it could have named


def test_excluding_every_action_is_rejected(tmp_path):
    """FINISHED survives every exclusion, but it only ends a turn — it is not an action."""
    with pytest.raises(ValueError, match="no callable actions"):
        _build(_PlainBackend, tmp_path, excluded_actions=["ping"])


def test_an_empty_list_is_rejected_under_open_ended_too(tmp_path):
    """open_ended re-adds FINISHED, which must not disguise an empty catalog."""
    with pytest.raises(ValueError, match="no callable actions"):
        _build(_PlainBackend, tmp_path, enabled_actions=[], turn_policy_built_in="open_ended")


def test_a_backend_with_no_actions_warns_rather_than_fails(tmp_path, caplog):
    """An update-only world backend is unusual, not wrong."""
    _build(_NoActionsBackend, tmp_path)
    assert "declares no @app_action methods" in caplog.text


@pytest.mark.parametrize(
    ("cls", "named"),
    [
        (_ClaimsCheckpointState, "get_state() and set_state()"),
        (_HalfCheckpointState, "set_state()"),
    ],
)
def test_claiming_checkpoint_authority_without_the_methods_is_rejected(cls, named):
    with pytest.raises(ValueError) as excinfo:
        create_backend_app("custom_demo", class_path=_path(cls))
    assert named in str(excinfo.value)


def test_overriding_both_state_methods_satisfies_the_flag():
    assert create_backend_app("custom_demo", class_path=_path(_WholeCheckpointState)) is not None


@pytest.mark.parametrize(
    "backend_type",
    [
        "twitter_like",
        "reddit_like",
        "mastodon",
        "resource_market",
        "virtual_space",
        "public_goods",
        "messaging",
    ],
)
def test_shipped_backends_satisfy_the_checkpoint_contract(backend_type, tmp_path):
    from silisocs.environments.backends.factory import (
        _validate_checkpoint_contract,
        resolve_backend_class,
    )

    _validate_checkpoint_contract(resolve_backend_class(backend_type))


def test_class_declared_capabilities_resolve_from_the_class_in_hand():
    """A custom type names no importable class: semantics come from the class itself."""
    semantics = resolve_event_semantics("declaring_demo", _DeclaringBackend)
    assert semantics.labels("market.trade") == frozenset({"ping"})
    assert semantics.tags_of("ping") == ("market.trade",)


def test_an_unbuilt_backend_type_still_resolves_to_empty_capabilities():
    assert event_semantics_for("never_built").roles == {}


def test_an_explicit_registration_wins_over_the_class_declaration():
    create_backend_app("override_demo", class_path=_path(_DeclaringBackend))
    register_event_semantics(
        "override_demo",
        EventSemantics(
            roles={"other": frozenset({"alternate"})},
            label_tags={"alternate": ("other",)},
        ),
    )
    assert event_semantics_for("override_demo").tags_of("alternate") == ("other",)


def test_decorated_actions_extend_a_registered_declaration():
    """A registration no longer shadows the decorators — it merges with them.

    Forking a shipped backend and decorating a NEW action must reach the
    analysis surfaces without editing any central table; the declared entry
    still wins for labels it names.
    """
    register_event_semantics(
        "merge_demo",
        EventSemantics(
            roles={"other": frozenset({"alternate"})},
            label_tags={"alternate": ("other",)},
        ),
    )
    semantics = resolve_event_semantics("merge_demo", _DeclaringBackend)
    # The registered entry is intact...
    assert semantics.tags_of("alternate") == ("other",)
    # ...and the decorator-declared action is visible alongside it.
    assert semantics.labels("market.trade") == frozenset({"ping"})
    assert semantics.tags_of("ping") == ("market.trade",)
    assert semantics.fields["market.qty"] == ("n",)


def test_malformed_class_declaration_fails_loud():
    """A backend author's broken `event_semantics` raises instead of silently
    degrading to empty semantics (which would just hide every panel).
    """
    from silisocs.environments.backends.event_semantics import declared_event_semantics

    class _BrokenDeclaration(BackendApp):
        event_semantics: ClassVar[Any] = {"roles": "not-a-mapping"}  # deliberately malformed

        def name(self) -> str:
            return "broken"

        def description(self) -> str:
            return "broken"

    with pytest.raises(ValueError, match="event_semantics is malformed"):
        declared_event_semantics(_BrokenDeclaration)

    class _NotEvenAMapping(BackendApp):
        event_semantics: ClassVar[Any] = ["roles"]  # deliberately the wrong type

        def name(self) -> str:
            return "broken"

        def description(self) -> str:
            return "broken"

    with pytest.raises(TypeError, match="event_semantics must be"):
        declared_event_semantics(_NotEvenAMapping)


def _context(backend: Any) -> GameMasterContext:
    return GameMasterContext(
        gm_name="gm",
        agents=(),
        model=None,
        agent_names=(),
        backend=backend,
        agent_flow_tags={},
    )


def test_a_generic_backend_omitting_observe_gets_the_generic_component(tmp_path):
    backend = _build(_PlainBackend, tmp_path)
    component = build_component("observe", None, ComponentWiring(_context(backend)))
    assert type(component).__name__ == "AppObservationComponent"


def test_an_omitted_observe_is_backend_neutral_and_shows_the_timeline(tmp_path):
    backend = create_backend_app("twitter_like", db_path=str(tmp_path / "t.db"))
    component = build_component("observe", None, ComponentWiring(_context(backend)))
    assert type(component).__name__ == "AppObservationComponent"
    assert backend.observe.__qualname__ == "SocialBackendApp.observe"  # the timeline


class _SilentBackend(_PlainBackend):
    """Its action runs but opts out of logging: nothing analysis can attribute."""

    @app_action(selectable_name="mumble", description="Mumble.", log=False)
    def mumble(self, agent_name: str) -> str:
        return "ok"


class _GameMaster:
    name = "gm"
    backend_type = "custom_demo"

    def __init__(self, backend: Any) -> None:
        self.backend = backend


def test_a_backend_that_commits_nothing_is_reported_at_run_end(tmp_path, caplog):
    """Actions that ran but committed nothing leave every panel blank: say so."""
    from silisocs.runtime.execution.run_record import warn_silent_backends as _warn_silent_backends

    backend = _game_master(_SilentBackend, tmp_path).backend
    assert backend.invoke_action_with_kwargs("mumble", {"agent_name": "Ada"}) == "ok"

    _warn_silent_backends([_GameMaster(backend)], logging.getLogger("test"))
    assert "committed no structured action events" in caplog.text
    assert "log_event(source_user, label, data)" in caplog.text  # names the fix


def test_a_backend_that_commits_is_not_reported(tmp_path, caplog):
    from silisocs.runtime.execution.run_record import warn_silent_backends as _warn_silent_backends

    backend = _game_master(_PlainBackend, tmp_path).backend
    backend.ping("Ada")

    _warn_silent_backends([_GameMaster(backend)], logging.getLogger("test"))
    assert "committed no structured action events" not in caplog.text


# --------------------------------------------------------------------------- #
# An unannotated action parameter is rejected where it is written
# --------------------------------------------------------------------------- #


def test_unannotated_action_parameter_fails_at_class_definition():
    """Without an annotation the parameter degrades to ``Any``/"string" in the
    generated tool schema and cannot be coerced in generic mode — so it is a
    class-definition error naming the action and the parameter.
    """
    with pytest.raises(TypeError, match="unannotated parameter"):

        class _Sloppy(BackendApp):
            def name(self) -> str:
                return "sloppy"

            def description(self) -> str:
                return "sloppy"

            @app_action
            def shout(self, agent_name: str, volume) -> str:
                return f"{agent_name}:{volume}"


def test_annotated_action_parameters_are_accepted():
    class _Tidy(BackendApp):
        def name(self) -> str:
            return "tidy"

        def description(self) -> str:
            return "tidy"

        @app_action
        def shout(self, agent_name: str, volume: int = 1) -> str:
            return f"{agent_name}:{volume}"

    assert "shout" in [action.name for action in _Tidy().actions()]


# --------------------------------------------------------------------------- #
# Argument coercion is counted honestly: nothing was dropped
# --------------------------------------------------------------------------- #


class _CoercingBackend(BackendApp):
    def name(self) -> str:
        return "coercing"

    def description(self) -> str:
        return "coercing"

    @app_action(selectable_name="SHOUT", description="Shout at a volume.")
    def shout(self, agent_name: str, volume: int = 1) -> str:
        return f"{agent_name}:{volume!r}"


def test_uncoercible_argument_is_not_counted_as_a_dropped_action():
    """The raw string passes through and the action RUNS, so it is not a parse failure.

    ``action_parse_failures`` means "agent actions were dropped as unparseable".
    Counting a survived coercion there overstated how much of the run was lost;
    it gets its own honest counter instead.
    """
    metrics = SimMetricsCollector.reset()
    backend = recorded(_CoercingBackend())

    committed, message = backend.invoke_action_detailed(
        "shout", {"agent_name": "Ada", "volume": "loud"}
    )

    assert committed is True
    assert "'loud'" in message  # the raw string reached the action
    assert metrics.counter("action_argument_coercion_failures") == 1
    assert metrics.counter("action_parse_failures") == 0


def test_the_coercion_counter_is_a_registered_health_counter():
    assert "action_argument_coercion_failures" in HEALTH_COUNTERS
    assert "still ran" in HEALTH_COUNTERS["action_argument_coercion_failures"]
