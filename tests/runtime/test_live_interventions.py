"""Live interventions: requests a running run applies at a boundary, records and replays.

Scripted runs (no API key) driven like Studio drives them: held by the
``control_file`` controller, sent requests, then released.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from silisocs.runtime.execution.resume import inherit_live_interventions
from silisocs.runtime.execution.session import compose_config, run_simulation
from silisocs.simulation_engines.control import (
    INTERVENTION_INBOX,
    append_live_intervention,
    read_live_interventions,
    write_control_file,
    write_intervention_request,
)
from silisocs.simulation_engines.interventions import (
    InterventionContext,
    intervention_templates,
    validate_intervention_action,
)
from silisocs.simulation_engines.interventions.base import InterventionHandler, registered_handler

_SILENCE = {
    "kind": "set_participation",
    "slot": {"built_in": "activity_probability", "params": {"active_probability": 0.0}},
}
_NEWS = {"kind": "inject_post", "author": "Newsroom", "text": "Breaking: live news"}
_BAD = {"kind": "set_recsys", "recsys_type": "bogus"}


def _run(out: Path, *, steps: int, paused: bool, extra: tuple[str, ...] = ()) -> Path:
    overrides = [
        *extra,
        "num_agents=2",
        "sim.llm.provider=scripted",
        "sim.max_concurrent_actions=2",
        f"num_steps={steps}",
        "sim.checkpoint.every_n_steps=1",
        "sim.engine.control.built_in=control_file",
        f"sim.engine.control.control_file={out / 'run.control'}",
        f"sim.engine.control.start_paused={str(paused).lower()}",
        "sim.engine.control.poll_interval=0.05",
    ]
    return run_simulation(compose_config(overrides=overrides), output_dir=out)


def _events(out: Path) -> list[dict[str, Any]]:
    path = out / "run_events.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _wait_held(out: Path, step: int) -> None:
    deadline = time.time() + 120
    while time.time() < deadline:
        if any(e["kind"] == "held" and e.get("step") == step for e in _events(out)):
            return
        time.sleep(0.05)
    raise AssertionError(f"the run never held at step {step}")


def _actions(out: Path) -> list[dict[str, Any]]:
    path = out / "action_events.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _agent_rows(out: Path, episode: int) -> list[dict[str, Any]]:
    return [
        row
        for row in _actions(out)
        if row.get("episode") == episode
        and row.get("source_user") not in {"system", "Newsroom"}
        and not str(row.get("label", "")).startswith("init")
    ]


@pytest.fixture(scope="module")
def steered_run(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Held at step 2: silence everyone, inject a post, and send one bad request."""
    out = tmp_path_factory.mktemp("live") / "run"
    out.mkdir()

    def operator() -> None:
        _wait_held(out, 0)
        write_control_file(out / "run.control", target=2)
        _wait_held(out, 2)
        for action in (_SILENCE, _NEWS, _BAD):
            write_intervention_request(out, action)
        write_control_file(out / "run.control", target=None)

    thread = threading.Thread(target=operator, daemon=True)
    thread.start()
    _run(out, steps=4, paused=True)
    thread.join(timeout=10)
    return out


def test_a_request_sent_while_held_applies_at_that_step_and_is_recorded(steered_run: Path):
    record = read_live_interventions(steered_run)
    assert [(row["at_step"], row["action"]["kind"]) for row in record] == [
        (2, "set_participation"),
        (2, "inject_post"),
    ]
    applied = [e for e in _events(steered_run) if e["kind"] == "intervention_applied"]
    assert [(e["step"], e["action_kind"]) for e in applied] == [
        (2, "set_participation"),
        (2, "inject_post"),
    ]
    # Agents acted before the silence and not after it; the post landed at step 2.
    assert _agent_rows(steered_run, 1)
    assert not _agent_rows(steered_run, 2) and not _agent_rows(steered_run, 3)
    news = [row for row in _actions(steered_run) if row.get("source_user") == "Newsroom"]
    assert [row["episode"] for row in news if "post" in str(row.get("label"))] == [2]
    assert not (steered_run / INTERVENTION_INBOX).exists() or not any(
        (steered_run / INTERVENTION_INBOX).iterdir()
    )


def test_a_refused_request_is_reported_counted_and_the_run_continues(steered_run: Path):
    rejected = [e for e in _events(steered_run) if e["kind"] == "intervention_rejected"]
    assert [(e["step"], e["action_kind"]) for e in rejected] == [(2, "set_recsys")]
    assert "bogus" in rejected[0]["reason"]
    manifest = json.loads((steered_run / "run_manifest.json").read_text())
    assert manifest["status"] == "success"
    assert manifest["health"]["live_interventions_rejected"] == 1
    assert manifest["artifacts"]["live_interventions"] == "live_interventions.jsonl"


def test_a_resume_replays_live_settings_not_one_shot_events(steered_run: Path, tmp_path: Path):
    import shutil

    out = tmp_path / "resumed"
    shutil.copytree(steered_run, out)
    (out / "checkpoints" / "step_4_checkpoint.json").unlink()
    # A request left from before this process started is discarded, never applied.
    stale = write_intervention_request(out, _NEWS)
    for path in (out / INTERVENTION_INBOX).iterdir():
        os.utime(path, (time.time() - 3600, time.time() - 3600))
    _run(out, steps=5, paused=False)  # extends the finished run from checkpoint 3

    # Steps 3-4 ran from the checkpoint: the silence was replayed, the post not re-posted.
    assert not _agent_rows(out, 3) and not _agent_rows(out, 4)
    news = [row for row in _actions(out) if row.get("source_user") == "Newsroom"]
    assert [row["episode"] for row in news if "post" in str(row.get("label"))] == [2]
    assert len(read_live_interventions(out)) == 2
    discarded = [
        e for e in _events(out) if e["kind"] == "intervention_rejected" and e["id"] == stale["id"]
    ]
    assert discarded and discarded[0]["step"] is None


def test_a_resume_into_a_new_directory_inherits_the_live_record(steered_run: Path, tmp_path: Path):
    """Without a branch id too: the live settings applied before the checkpoint are
    the new directory's history, so they replay like the configured ones.
    """
    out = tmp_path / "continued"
    out.mkdir()
    source = (f"sim.checkpoint.source_run={steered_run}", "sim.checkpoint.source_step=3")
    record = read_live_interventions(steered_run)
    _run(out, steps=5, paused=False, extra=source)

    assert read_live_interventions(out) == record
    assert read_live_interventions(steered_run) == record  # the source is untouched
    assert not _agent_rows(out, 3) and not _agent_rows(out, 4)  # the silence replayed


def test_a_rewind_moves_the_abandoned_live_record_aside_and_does_not_refire_it(
    steered_run: Path, tmp_path: Path
):
    import shutil

    out = tmp_path / "rewound"
    shutil.copytree(steered_run, out)
    record = read_live_interventions(out)
    rewind = (f"sim.checkpoint.source_run={out}", "sim.checkpoint.source_step=2")
    _run(out, steps=4, paused=False, extra=rewind)

    # The silence and the post were the abandoned timeline's: not applied again.
    assert read_live_interventions(out) == []
    assert _agent_rows(out, 2)
    news = [row for row in _actions(out) if row.get("source_user") == "Newsroom"]
    assert not [row for row in news if "post" in str(row.get("label"))]
    archived = [e for e in _events(out) if e["kind"] == "timeline_archived"]
    assert [e["step"] for e in archived] == [2]
    assert read_live_interventions(out / archived[0]["path"]) == record


def test_a_branch_inherits_the_live_interventions_before_its_step(tmp_path: Path):
    parent, child = tmp_path / "parent", tmp_path / "child"
    parent.mkdir()
    child.mkdir()
    rows = [{"id": str(at), "at_step": at, "action": _NEWS, "applied_at": "t"} for at in (1, 3)]
    for row in rows:
        append_live_intervention(parent, row)
    inherit_live_interventions(parent, child, 2)
    assert read_live_interventions(child) == rows[:1]
    inherit_live_interventions(parent, child, 2)  # a re-launch agrees: no duplicates
    assert read_live_interventions(child) == rows[:1]

    other = tmp_path / "other"
    other.mkdir()
    append_live_intervention(other, {**rows[0], "action": _SILENCE})
    with pytest.raises(ValueError, match="cannot change"):
        inherit_live_interventions(parent, other, 2)


def test_a_torn_last_record_line_is_ignored(tmp_path: Path):
    append_live_intervention(tmp_path, {"id": "a", "at_step": 0, "action": _NEWS})
    with (tmp_path / "live_interventions.jsonl").open("a") as handle:
        handle.write('{"id": "b", "at_')
    assert [row["id"] for row in read_live_interventions(tmp_path)] == ["a"]


def test_an_append_after_a_torn_line_keeps_the_record_readable(tmp_path: Path):
    append_live_intervention(tmp_path, {"id": "a", "at_step": 0, "action": _NEWS})
    with (tmp_path / "live_interventions.jsonl").open("a") as handle:
        handle.write('{"id": "b", "at_')
    append_live_intervention(tmp_path, {"id": "c", "at_step": 1, "action": _NEWS})
    append_live_intervention(tmp_path, {"id": "d", "at_step": 2, "action": _NEWS})
    assert [row["id"] for row in read_live_interventions(tmp_path)] == ["a", "c", "d"]


def _stale(path: Path) -> None:
    os.utime(path, (1.0, 1.0))


def test_a_restart_rejects_stale_requests_but_not_ones_already_recorded(tmp_path: Path):
    from silisocs.simulation_engines.interventions.schedule import InterventionSchedule

    applied = write_intervention_request(tmp_path, _NEWS)
    waiting = write_intervention_request(tmp_path, _NEWS)
    inbox = tmp_path / INTERVENTION_INBOX
    for path in inbox.iterdir():
        _stale(path)
    append_live_intervention(tmp_path, {"id": applied["id"], "at_step": 0, "action": _NEWS})
    rejected: list[str] = []

    schedule = InterventionSchedule([], {})
    schedule.take_requests(tmp_path, emit=lambda _event, **row: rejected.append(row["id"]))
    assert rejected == [waiting["id"]]
    assert list(inbox.iterdir()) == []


def test_requests_still_waiting_when_the_run_ends_are_rejected(tmp_path: Path):
    from silisocs.simulation_engines.interventions.schedule import InterventionSchedule

    schedule = InterventionSchedule([], {})
    schedule.take_requests(tmp_path)
    late = write_intervention_request(tmp_path, _NEWS)
    rejected: list[dict[str, Any]] = []
    schedule.reject_pending_requests(emit=lambda _event, **row: rejected.append(row))
    assert [row["id"] for row in rejected] == [late["id"]]
    assert "run ended" in rejected[0]["reason"]
    assert list((tmp_path / INTERVENTION_INBOX).iterdir()) == []


def test_a_run_stopped_with_a_request_waiting_rejects_it(tmp_path: Path):
    out = tmp_path / "run"
    out.mkdir()

    def operator() -> None:
        _wait_held(out, 0)
        write_control_file(out / "run.control", target=1)
        _wait_held(out, 1)
        write_intervention_request(out, _NEWS)
        write_control_file(out / "run.control", stopped=True)

    thread = threading.Thread(target=operator, daemon=True)
    thread.start()
    _run(out, steps=3, paused=True)
    thread.join(timeout=10)

    rejected = [e for e in _events(out) if e["kind"] == "intervention_rejected"]
    assert [e["reason"] for e in rejected] == ["the run ended before applying it"]
    assert read_live_interventions(out) == []
    assert list((out / INTERVENTION_INBOX).iterdir()) == []


def test_flow_policies_and_routers_are_checked_against_the_step_strategy():
    engine = SimpleNamespace(step_strategy=SimpleNamespace(name="sequential"))
    ctx = InterventionContext(engine=engine, game_masters=[], agents=[], sim_roles={}, step=3)
    policy = registered_handler("set_turn_policy")
    router = registered_handler("set_router")
    assert policy is not None and router is not None
    slot = {"built_in": "single_action"}
    with pytest.raises(ValueError, match="no set_flow_turn_policy"):
        policy.check({"kind": "set_turn_policy", "flow": "a", "slot": slot}, ctx)
    with pytest.raises(ValueError, match="no set_branch_router"):
        router.check({"kind": "set_router", "flow": "a", "slot": {"built_in": "x"}}, ctx)


def _gm(name: str, *actions: str) -> Any:
    schemas = [{"type": "function", "function": {"name": action}} for action in actions]
    return SimpleNamespace(
        name=name, backend=SimpleNamespace(generate_tool_schemas=lambda: schemas)
    )


def test_a_finishing_turn_policy_is_refused_where_finished_is_not_offered():
    handler = registered_handler("set_turn_policy")
    assert handler is not None
    action = {"kind": "set_turn_policy", "slot": {"built_in": "open_ended"}}

    def ctx(*gms: Any) -> InterventionContext:
        return InterventionContext(
            engine=None, game_masters=list(gms), agents=[], sim_roles={}, step=3
        )

    handler.check(action, ctx(_gm("gm", "post", "FINISHED")))
    with pytest.raises(ValueError, match="'gm' was built without"):
        handler.check(action, ctx(_gm("gm", "post")))
    # A policy that never ends turns with FINISHED needs nothing.
    handler.check({**action, "slot": {"built_in": "single_action"}}, ctx(_gm("gm", "post")))


def test_requests_are_shaped_and_checked_before_they_are_sent(tmp_path: Path):
    with pytest.raises(ValueError, match="'kind'"):
        write_intervention_request(tmp_path, {"recsys_type": "x"})
    with pytest.raises(ValueError, match="unknown key"):
        validate_intervention_action({"kind": "set_recsys", "recsys": "x"})
    validate_intervention_action({"kind": "set_recsys", "recsys_type": "x"})
    templates = intervention_templates()
    assert templates["set_recsys"]["action"] == {
        "kind": "set_recsys",
        "backend": None,
        "gm": None,
        "recsys_type": None,
    }
    assert templates["set_recsys"]["persistent"] is True
    assert templates["inject_post"]["persistent"] is False


def test_run_readers_name_the_record_the_run_writes() -> None:
    from silisocs.evaluations.action_events import RUN_ARTIFACT_FILES
    from silisocs.simulation_engines.control import LIVE_INTERVENTIONS_FILE

    assert RUN_ARTIFACT_FILES["live_interventions"] == LIVE_INTERVENTIONS_FILE


class _Refused(InterventionHandler):
    """Passes its check, then the backend refuses it (a post the re-run never made)."""

    kind = "refused"
    persistent = False
    allowed_keys = frozenset({"persistent"})

    def apply(self, action: Any, ctx: InterventionContext) -> None:
        raise ValueError("post 7 does not exist")


_REFUSED = {"kind": "custom", "class_path": f"{__name__}._Refused"}


class _RefusedSetting(_Refused):
    persistent = True


def _refire(tmp_path: Path, rows: list[dict[str, Any]], *, start_step: int) -> list[dict[str, Any]]:
    from silisocs.runtime.telemetry import SimMetricsCollector
    from silisocs.simulation_engines.interventions.schedule import InterventionSchedule

    for row in rows:
        append_live_intervention(tmp_path, row)
    emitted: list[dict[str, Any]] = []
    engine = SimpleNamespace(
        run_event_log=SimpleNamespace(emit=lambda kind, **row: emitted.append(dict(row, kind=kind)))
    )
    SimMetricsCollector.reset()
    schedule = InterventionSchedule([], {})
    schedule.load_live_record(tmp_path)
    run: dict[str, Any] = {"engine": engine, "game_masters": [], "agents": []}
    schedule.prepare(**run, start_step=start_step, max_steps=start_step + 2)
    schedule.apply_due(step=start_step, **run)
    assert SimMetricsCollector.get().counter("live_interventions_rejected") == len(emitted)
    return emitted


def test_a_recorded_live_intervention_refused_on_refire_is_rejected_not_fatal(tmp_path: Path):
    setting = {"kind": "custom", "class_path": f"{__name__}._RefusedSetting"}
    rows = [
        {"id": "old", "at_step": 0, "action": setting, "applied_at": "t"},
        {"id": "rerun", "at_step": 1, "action": _REFUSED, "applied_at": "t"},
    ]
    emitted = _refire(tmp_path, rows, start_step=1)
    assert [(e["kind"], e["id"], e["step"]) for e in emitted] == [
        ("intervention_rejected", "old", 0),
        ("intervention_rejected", "rerun", 1),
    ]
    assert all("recorded live intervention" in e["reason"] for e in emitted)
    assert all("post 7 does not exist" in e["reason"] for e in emitted)
    assert len(read_live_interventions(tmp_path)) == 2  # the record is never edited


def test_a_scheduled_intervention_refused_at_fire_time_still_fails_the_run():
    from silisocs.simulation_engines.interventions.schedule import InterventionSchedule

    schedule = InterventionSchedule.parse(
        {"interventions": [{"at_step": 1, "actions": [_REFUSED]}]}
    )
    run: dict[str, Any] = {"engine": SimpleNamespace(), "game_masters": [], "agents": []}
    schedule.prepare(**run, start_step=0, max_steps=3)
    with pytest.raises(ValueError, match="post 7"):
        schedule.apply_due(step=1, **run)
