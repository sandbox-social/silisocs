"""Live coding-agent CLI harness runs: real Claude Code / Codex agents in a real run.

Opt-in and paid (each turn spends the CLI's own account): run with

    SILISOCS_LIVE_HARNESS=claude,codex uv run pytest -m llm_e2e tests/e2e/test_harness_cli_live.py

Two agents act for two steps on the default Twitter-like world, through the run's MCP
tool server only. The test checks what a live run must guarantee, not what the model
chooses to say: every turn completed, the agents committed actions, their usage reached
``llm_usage``, and each agent's second turn resumed the session of its first.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from tests.e2e.test_harness_e2e import _read_jsonl, _run

pytestmark = [pytest.mark.llm_e2e, pytest.mark.subprocess]

_LIVE = {name.strip() for name in os.getenv("SILISOCS_LIVE_HARNESS", "").split(",") if name.strip()}

_CASES = [
    pytest.param(
        "claude",
        "silisocs.agents.harness.claude_code.ClaudeCodeAgent",
        "claude_model",
        "haiku",
        id="claude",
    ),
    pytest.param(
        "codex", "silisocs.agents.harness.codex.CodexAgent", "codex_model", "", id="codex"
    ),
]


@pytest.mark.parametrize(("cli", "class_path", "model_key", "model"), _CASES)
def test_live_cli_agents_act_through_the_tool_server(
    tmp_path: Path, cli: str, class_path: str, model_key: str, model: str
) -> None:
    if cli not in _LIVE:
        pytest.skip(f"set SILISOCS_LIVE_HARNESS={cli} to run live {cli} agents")
    if shutil.which(cli) is None:
        pytest.skip(f"{cli} is not installed")
    params = "agents.persona_pipeline.classes.user.params"
    result = _run(
        tmp_path,
        [
            f"agents.persona_pipeline.classes.user.class_path={class_path}",
            *([f"++{params}.{model_key}={model}"] if model else []),
            f"++{params}.timeout_s=600",
            "sim.checkpoint.every_n_steps=1",
        ],
    )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
    output_dir = tmp_path / "run"

    harness_rows = _read_jsonl(output_dir / "harness_events.jsonl")
    turns = [row for row in harness_rows if row["kind"] == "turn_completed"]
    assert len(turns) == 4, "every agent turn completed (a failed CLI turn raises)"
    executed = [row for row in harness_rows if row["kind"] == "tool_executed"]
    assert executed, "the agents committed actions through the MCP tool server"

    metrics = json.loads((output_dir / "sim_metrics.json").read_text(encoding="utf-8"))
    usage = [
        row
        for row in metrics["meta"]["llm_usage"]["per_model"]
        if row["model"].startswith(f"{cli}:")
    ]
    assert usage and usage[0]["calls_with_usage"] == 4

    def sessions(step: int) -> set[str]:
        payload = json.loads(
            (output_dir / "checkpoints" / f"step_{step}_checkpoint.json").read_text()
        )
        return {
            obj["state"]["adapter"]["session_id"]
            for obj in payload["objects"].values()
            if isinstance(obj.get("state"), dict) and "adapter" in obj["state"]
        }

    # Step 2 forked each step-1 session (a checkpoint froze it), so the ids differ.
    first, second = sessions(1), sessions(2)
    assert len(first) == len(second) == 2 and first.isdisjoint(second)
