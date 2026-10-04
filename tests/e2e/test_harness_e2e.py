"""End-to-end harness runs through the real runner (subprocess).

Complements ``tests/agents/test_harness_agent_contract.py`` (in-process component contract) by
proving the full runtime path: a harness persona class composes, runs on a real backend
through the session, lands actions in ``action_events.jsonl``, writes per-call detail to
``harness_events.jsonl``, and gets indexed in ``run_manifest.json``. Also asserts the
config preflight rejects a harness class under a non-harness resolve.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.subprocess

_REPO = Path(__file__).resolve().parents[2]


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _write_overlay(tmp_path: Path) -> Path:
    """Overlay that disables probes and pins a scripted (probe-only) model."""
    overlay = tmp_path / "conf"
    overlay.mkdir(parents=True, exist_ok=True)
    (overlay / "eval.yaml").write_text(
        yaml.safe_dump({"probes": {"deployment": {"enabled": False}, "probes": {}}}),
        encoding="utf-8",
    )
    # No tool_calling / resolve / action_prompt overrides: harness agents run on the
    # FULLY DEFAULT twitter_like game master (tool_calling: single, resolve: tool_calling).
    (overlay / "sim.yaml").write_text(
        yaml.safe_dump(
            {
                "llm": {"provider": "scripted", "name": "scripted"},
                "engine": {"turn_policy": {"built_in": "single_action", "params": {}}},
            }
        ),
        encoding="utf-8",
    )
    return overlay


def _run(tmp_path: Path, extra: list[str]) -> subprocess.CompletedProcess:
    overlay = _write_overlay(tmp_path)
    output_dir = tmp_path / "run"
    hydra_dir = tmp_path / "hydra"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "silisocs.runtime.runner",
            "--overlay-config-path",
            str(overlay),
            "world=default",
            "agents=default",
            "env=twitter_like",
            "num_agents=2",
            "num_steps=2",
            "agents.persona_pipeline.classes.user.class_path=silisocs.agents.harness.fake.FakeHarnessAgent",
            "env.gm.components.update.built_in=disabled",
            f"output_dir={output_dir}",
            f"hydra.run.dir={hydra_dir}",
            "hydra.output_subdir=configs",
            *extra,
        ],
        cwd=_REPO,
        check=False,
        text=True,
        capture_output=True,
    )


def test_harness_run_writes_actions_and_harness_events(tmp_path: Path) -> None:
    # Zero-config: only the persona class_path changes — the DEFAULT game master binds
    # the Tool Bridge and records the harness turn (no harness component config).
    result = _run(tmp_path, [])
    assert result.returncode == 0, result.stdout + result.stderr
    output_dir = tmp_path / "run"

    # Actions landed in the backend event log (logging is at the backend layer).
    action_rows = _read_jsonl(output_dir / "action_events.jsonl")
    labels = {str(row.get("label", "")) for row in action_rows}
    assert "post" in labels

    # Harness per-call detail was written and is well-formed.
    harness_path = output_dir / "harness_events.jsonl"
    assert harness_path.is_file()
    harness_rows = _read_jsonl(harness_path)
    kinds = {str(row.get("kind", "")) for row in harness_rows}
    assert "tool_executed" in kinds
    assert "turn_completed" in kinds
    assert all(row.get("event_type") == "harness" for row in harness_rows)

    # The run manifest indexes the new artifact.
    manifest = json.loads((output_dir / "run_manifest.json").read_text(encoding="utf-8"))
    assert "harness_events" in manifest["artifacts"]
    assert manifest["artifacts"]["harness_events"] == ["harness_events.jsonl"]

    # RunArtifact exposes harness events.
    from silisocs.evaluations.run_artifact import load_run

    artifact = load_run(output_dir)
    events = list(artifact.iter_harness_events())
    assert any(row.get("kind") == "turn_completed" for row in events)


def test_harness_checkpoint_restore_roundtrip(tmp_path: Path) -> None:
    first = _run(tmp_path / "a", ["sim.checkpoint.every_n_steps=1"])
    assert first.returncode == 0, first.stdout + first.stderr
    checkpoint = tmp_path / "a" / "run" / "checkpoints" / "step_2_checkpoint.json"
    assert checkpoint.is_file()
    payload = json.loads(checkpoint.read_text(encoding="utf-8"))
    # Harness agent state (adapter snapshot) is captured in the checkpoint objects.
    agent_states = [
        obj
        for obj in payload["objects"].values()
        if isinstance(obj.get("state"), dict) and "adapter" in obj["state"]
    ]
    assert agent_states, "expected at least one harness agent with adapter state"


_FAKE_CLI = _REPO / "tests" / "agents" / "_fake_harness_cli.py"


@pytest.mark.parametrize(
    ("class_path", "persona_file", "usage_label"),
    [
        ("silisocs.agents.harness.claude_code.ClaudeCodeAgent", "persona.md", "claude:default"),
        ("silisocs.agents.harness.codex.CodexAgent", "AGENTS.md", "codex:default"),
    ],
)
def test_cli_harness_run_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    class_path: str,
    persona_file: str,
    usage_label: str,
) -> None:
    """A coding-agent CLI acts through the run's MCP tool server (the CLI is the fake)."""
    monkeypatch.setenv("FAKE_CLI_DIR", str(tmp_path))
    prefix = json.dumps([sys.executable, str(_FAKE_CLI)])
    result = _run(
        tmp_path,
        [
            f"agents.persona_pipeline.classes.user.class_path={class_path}",
            f"++agents.persona_pipeline.classes.user.params.command_prefix={prefix}",
            "sim.checkpoint.every_n_steps=1",
        ],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    output_dir = tmp_path / "run"

    # Each agent posted once per step through its Tool Bridge.
    posts = [
        row for row in _read_jsonl(output_dir / "action_events.jsonl") if row.get("label") == "post"
    ]
    assert len(posts) == 4
    # The turn rows carry the CLI's transcript.
    turns = [
        row
        for row in _read_jsonl(output_dir / "harness_events.jsonl")
        if row["kind"] == "turn_completed"
    ]
    assert len(turns) == 4 and all(row.get("transcript") for row in turns)
    # Each agent's workspace holds its persona; the CLI's usage is in llm_usage.
    workspaces = sorted((output_dir / "harness_workspaces").iterdir())
    assert len(workspaces) == 2 and all((ws / persona_file).is_file() for ws in workspaces)
    metrics = json.loads((output_dir / "sim_metrics.json").read_text(encoding="utf-8"))
    (usage,) = [
        row for row in metrics["meta"]["llm_usage"]["per_model"] if row["model"] == usage_label
    ]
    assert usage["calls_with_usage"] == 4 and usage["prompt_tokens"] > 0
    # The checkpoint records each agent's CLI session.
    payload = json.loads((output_dir / "checkpoints" / "step_2_checkpoint.json").read_text())
    sessions = [
        obj["state"]["adapter"]["session_id"]
        for obj in payload["objects"].values()
        if isinstance(obj.get("state"), dict) and "adapter" in obj["state"]
    ]
    assert len(sessions) == 2 and all(sessions)


def test_autonomous_episodes_run_through_the_runner(tmp_path: Path) -> None:
    """``sim.engine.step.built_in=autonomous``: agents free-run until their action budget.

    The scripted harness agent posts once per act, so with a budget of two committed
    actions per agent per episode, two agents and two episodes commit eight posts, each
    episode's row in ``sim_metrics.json`` reports why every agent stopped, and the
    checkpoint after each episode sees a quiescent world.
    """
    result = _run(
        tmp_path,
        [
            "sim.engine.step.built_in=autonomous",
            "++sim.engine.step.params.actions_per_agent=2",
            "sim.checkpoint.every_n_steps=1",
        ],
    )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
    output_dir = tmp_path / "run"
    posts = [
        row for row in _read_jsonl(output_dir / "action_events.jsonl") if row.get("label") == "post"
    ]
    assert len(posts) == 8
    assert {row["episode"] for row in posts} == {0, 1}
    # The budget was enforced inside the harness turns: refusals are logged, not failures.
    harness_rows = _read_jsonl(output_dir / "harness_events.jsonl")
    assert not any(row.get("error") == "budget-exhausted" for row in harness_rows), (
        "the scripted harness posts once per turn and never exceeds its budget"
    )
    metrics = json.loads((output_dir / "sim_metrics.json").read_text(encoding="utf-8"))
    episodes = metrics["episode_metrics"]
    assert len(episodes) == 2
    for episode in episodes:
        summary = episode["action_phase"]["autonomous"]
        assert summary["committed"] == 4 and summary["acts"] == 4
        assert set(summary["ended"].values()) == {"budget"}
    assert metrics["counters"].get("harness_tool_failures", 0) == 0
    run_events = _read_jsonl(output_dir / "run_events.jsonl")
    assert sum(1 for row in run_events if row.get("kind") == "autonomous_episode") == 2
    assert (output_dir / "checkpoints" / "step_2_checkpoint.json").is_file()
