"""Coding-agent CLI harnesses (Claude Code, Codex) and the MCP tool server they act through.

The adapters run a real subprocess, ``_fake_harness_cli.py``, which speaks each CLI's
headless contract and calls the real :class:`McpToolServer` over HTTP. So every test
here crosses the same seams a live run does: command line, stdin prompt, bearer token in
the environment, MCP over HTTP, Tool Bridge, backend commit, event-stream parsing.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from silisocs.agents.harness.adapter import (
    HarnessProbeRequest,
    HarnessProcessBinding,
    HarnessTurnRequest,
)
from silisocs.agents.harness.bridge import SurfaceRegistry, ToolSurface
from silisocs.agents.harness.claude_code import ClaudeCodeAdapter, ClaudeCodeAgent
from silisocs.agents.harness.cli import HarnessProcessError
from silisocs.agents.harness.codex import CodexAdapter, CodexAgent
from silisocs.agents.harness.mcp_server import MCP_TOKEN_ENV, McpToolServer
from silisocs.agents.harness.proxy import HarnessModelProxy
from silisocs.agents.harness.runtime import setup_harness_tool_server
from silisocs.environments.backends.twitter_like.app import TwitterLikeApp
from silisocs.runtime.io.redaction import is_secret_key
from silisocs.runtime.language_models import NoLanguageModel
from tests._game_master import bridge_over, recorded

_FAKE_CLI = str(Path(__file__).with_name("_fake_harness_cli.py"))


class _Log:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def log(self, row: dict[str, Any]) -> None:
        self.rows.append(row)


@pytest.fixture
def backend(tmp_path: Path) -> Iterator[TwitterLikeApp]:
    app = recorded(TwitterLikeApp(db_path=str(tmp_path / "tw.db")))
    app.setup_social_state(agent_names=["Alice", "Bob"], following_graph={})
    recorded(app, action_logger=_Log())
    yield app
    app.shutdown()


@pytest.fixture
def proxy() -> Iterator[HarnessModelProxy]:
    with HarnessModelProxy() as running:
        yield running


@pytest.fixture
def fake_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "fake_cli"
    root.mkdir()
    monkeypatch.setenv("FAKE_CLI_DIR", str(root))
    return root


def _calls(fake_dir: Path) -> list[dict[str, Any]]:
    path = fake_dir / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _agent(cls: type, name: str = "Alice", **params: Any) -> Any:
    return cls(
        NoLanguageModel(),
        name=name,
        command_prefix=[sys.executable, _FAKE_CLI],
        bio=f"{name} is a careful reader.",
        **params,
    )


def _bound(agents: list[Any], proxy: HarnessModelProxy, tmp_path: Path) -> McpToolServer:
    server = setup_harness_tool_server(agents, proxy=proxy, workspace_root=tmp_path / "ws")
    assert server is not None
    return server


def _turn(agent: Any, backend: TwitterLikeApp) -> Any:
    surface = bridge_over(backend, agent.name)
    request = HarnessTurnRequest(agent_name=agent.name, prompt="What now?", surface=surface)
    return agent.adapter.run_turn(request), surface


@pytest.mark.parametrize("cls", [ClaudeCodeAgent, CodexAgent])
def test_a_cli_turn_acts_through_the_tool_bridge_and_books_usage(
    cls: type, backend: TwitterLikeApp, proxy: HarnessModelProxy, fake_dir: Path, tmp_path: Path
) -> None:
    agent = _agent(cls)
    server = _bound([agent], proxy, tmp_path)
    try:
        result, surface = _turn(agent, backend)
    finally:
        server.stop()

    # The CLI's create_tweet went through the agent's Tool Bridge and committed.
    assert [(call.name, call.ok) for call in surface.executed] == [("create_tweet", True)]
    assert backend.count_committed_events(labels=["post"], agent="Alice") == 1
    assert result.final_text == "turn done; history=0"
    assert [step["type"] for step in result.transcript] == (
        ["tool_use", "tool_result", "text"] if cls is ClaudeCodeAgent else ["tool_use", "text"]
    )
    # Usage is booked under the CLI's label, in the action phase.
    label = agent.adapter.usage_label
    counters = proxy.accumulator_for(label).get_usage_counters("action")
    assert counters["prompt_tokens"] == (15 if cls is ClaudeCodeAgent else 12)
    assert label in {model.model_name for model in proxy.usage_models()}
    # The persona and operating instructions are the CLI's project instruction file.
    instructions = (tmp_path / "ws" / "Alice" / agent.adapter.persona_file).read_text()
    assert "Alice is a careful reader." in instructions
    assert "silisocs" in instructions
    # The bearer token travels in the environment, never on the command line.
    (call,) = _calls(fake_dir)
    assert not any(arg.startswith("silisocs-mcp-") for arg in call["argv"])


def test_claude_code_is_locked_down_to_the_silisocs_tools(
    proxy: HarnessModelProxy, fake_dir: Path, tmp_path: Path, backend: TwitterLikeApp
) -> None:
    agent = _agent(ClaudeCodeAgent, claude_model="haiku")
    server = _bound([agent], proxy, tmp_path)
    try:
        _turn(agent, backend)
    finally:
        server.stop()
    (call,) = _calls(fake_dir)
    argv = call["argv"]
    assert "--strict-mcp-config" in argv
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--allowedTools") + 1] == "mcp__silisocs"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--setting-sources") + 1] == "project"
    assert argv[argv.index("--model") + 1] == "haiku"
    # Its only instructions are its persona: no CLAUDE.md/AGENTS.md discovery, no memory.
    persona = argv[argv.index("--append-system-prompt-file") + 1]
    assert persona == str(tmp_path / "ws" / "Alice" / "persona.md")
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["autoMemoryEnabled"] is False
    assert "**/AGENTS.md" in settings["claudeMdExcludes"]
    assert call["env"] == {
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    }


def test_codex_is_locked_down_to_the_silisocs_tools(
    proxy: HarnessModelProxy, fake_dir: Path, tmp_path: Path, backend: TwitterLikeApp
) -> None:
    agent = _agent(CodexAgent)
    server = _bound([agent], proxy, tmp_path)
    try:
        _turn(agent, backend)
    finally:
        server.stop()
    (call,) = _calls(fake_dir)
    argv = call["argv"]
    disabled = {argv[i + 1] for i, arg in enumerate(argv) if arg == "--disable"}
    assert {"apps", "plugins", "shell_tool", "unified_exec", "multi_agent"} <= disabled
    assert {"--ignore-user-config", "--ignore-rules"} <= set(argv)
    assert 'sandbox_mode="read-only"' in argv and 'approval_policy="never"' in argv
    assert 'web_search="disabled"' in argv
    # Only the workspace's AGENTS.md: no collecting them from parent directories.
    assert "project_root_markers=[]" in argv and "memories" in disabled


def _command(adapter: Any, tmp_path: Path) -> list[str]:
    binding = HarnessProcessBinding(
        url="http://127.0.0.1:1/mcp",
        token="t",
        registry=SurfaceRegistry(),
        workspace=tmp_path,
        record_usage=lambda *_: None,
    )
    return list(adapter._command(binding, session_id="", fork=False))


def test_claude_code_tools_and_mcp_servers_are_configurable(tmp_path: Path) -> None:
    extra = {"search": {"type": "http", "url": "http://127.0.0.1:2/mcp"}}
    argv = _command(
        ClaudeCodeAdapter(name="A", builtin_tools=["Read", "Bash"], mcp_servers=extra), tmp_path
    )
    assert argv[argv.index("--tools") + 1] == "Read,Bash"
    assert argv[argv.index("--allowedTools") + 1] == "mcp__silisocs,mcp__search,Read,Bash"
    assert set(json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]) == {
        "silisocs",
        "search",
    }
    # A permission rule narrows a tool: --tools takes the name, --allowedTools the rule.
    narrowed = ClaudeCodeAdapter(
        name="A", builtin_tools=["Bash(git *)", "Bash(ls *)", "WebFetch(domain:arxiv.org)"]
    )
    argv = _command(narrowed, tmp_path)
    assert argv[argv.index("--tools") + 1] == "Bash,WebFetch"
    assert argv[argv.index("--allowedTools") + 1] == (
        "mcp__silisocs,Bash(git *),Bash(ls *),WebFetch(domain:arxiv.org)"
    )

    everything = ClaudeCodeAdapter(
        name="A", builtin_tools=["default"], permission_mode="bypassPermissions"
    )
    argv = _command(everything, tmp_path)
    assert argv[argv.index("--tools") + 1] == "default"
    assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"
    with pytest.raises(ValueError, match="dontAsk"):
        ClaudeCodeAdapter(name="A", builtin_tools=["default"])
    with pytest.raises(ValueError, match="own tool server"):
        ClaudeCodeAdapter(name="A", mcp_servers={"silisocs": {}})


def test_codex_tools_and_mcp_servers_are_configurable(tmp_path: Path) -> None:
    def disabled(argv: list[str]) -> set[str]:
        return {argv[i + 1] for i, arg in enumerate(argv) if arg == "--disable"}

    shell = _command(
        CodexAdapter(name="A", builtin_tools=["shell"], shell_sandbox="workspace-write"), tmp_path
    )
    assert not {"shell_tool", "unified_exec"} & disabled(shell)
    assert {"multi_agent", "apps", "plugins", "memories"} <= disabled(shell)
    assert 'web_search="disabled"' in shell and 'sandbox_mode="workspace-write"' in shell

    everything = _command(CodexAdapter(name="A", builtin_tools=["default"]), tmp_path)
    assert disabled(everything) == {"apps", "plugins", "memories"}
    assert 'web_search="disabled"' not in everything

    extra = {"docs": {"command": "npx", "args": ["-y", "docs-mcp"], "env": {"A B": "1"}}}
    argv = _command(CodexAdapter(name="A", mcp_servers=extra), tmp_path)
    assert (
        'mcp_servers.docs={command = "npx", args = ["-y", "docs-mcp"], env = {"A B" = "1"}}' in argv
    )
    with pytest.raises(ValueError, match="Unknown Codex builtin_tools"):
        CodexAdapter(name="A", builtin_tools=["browser"])


def test_codex_refuses_a_home_with_user_instructions(tmp_path: Path) -> None:
    binding = HarnessProcessBinding(
        url="http://127.0.0.1:1/mcp",
        token="t",
        registry=SurfaceRegistry(),
        workspace=tmp_path / "ws",
        record_usage=lambda *_: None,
    )
    home = tmp_path / "codex_home"
    (home / "skills" / ".system" / "imagegen").mkdir(parents=True)  # Codex's own: fine
    (home / "AGENTS.md").write_text("")  # empty: fine
    adapter = CodexAdapter(name="A", codex_home=str(home))
    adapter.bind_process(binding)
    assert adapter._env()["CODEX_HOME"] == str(home)

    (home / "AGENTS.md").write_text("Always answer in French.")
    with pytest.raises(ValueError, match="user instructions"):
        CodexAdapter(name="A", codex_home=str(home)).bind_process(binding)
    (home / "AGENTS.md").write_text("")
    (home / "skills" / "my-skill").mkdir()
    with pytest.raises(ValueError, match="my-skill"):
        CodexAdapter(name="A", codex_home=str(home)).bind_process(binding)


@pytest.mark.parametrize("cls", [ClaudeCodeAgent, CodexAgent])
def test_sessions_resume_and_fork_after_a_checkpoint(
    cls: type, backend: TwitterLikeApp, proxy: HarnessModelProxy, fake_dir: Path, tmp_path: Path
) -> None:
    agent = _agent(cls)
    server = _bound([agent], proxy, tmp_path)
    try:
        _turn(agent, backend)
        first = agent.adapter.snapshot()["session_id"]  # a checkpoint after turn 1
        assert first
        second, _ = _turn(agent, backend)  # forks: the checkpointed session stays frozen
        assert second.final_text == "turn done; history=1"
        assert agent.adapter.snapshot()["session_id"] != first
        third, _ = _turn(agent, backend)
        assert third.final_text == "turn done; history=2"

        # Restoring the checkpoint continues from exactly turn 1's conversation.
        agent.adapter.restore({"session_id": first})
        restored, _ = _turn(agent, backend)
        assert restored.final_text == "turn done; history=1"
    finally:
        server.stop()
    # The checkpointed session was never written after the checkpoint.
    assert len(json.loads((fake_dir / "sessions" / f"{first}.json").read_text())) == 1


@pytest.mark.parametrize("cls", [ClaudeCodeAgent, CodexAgent])
def test_a_harness_probe_runs_on_a_fork_with_no_tools(
    cls: type, backend: TwitterLikeApp, proxy: HarnessModelProxy, fake_dir: Path, tmp_path: Path
) -> None:
    agent = _agent(cls, probe_mode="harness")
    server = _bound([agent], proxy, tmp_path)
    try:
        _turn(agent, backend)
        session = agent.adapter.snapshot()["session_id"]
        agent.adapter.restore({"session_id": session})  # undo the snapshot's fork flag
        answer = agent.adapter.run_probe(
            HarnessProbeRequest(agent_name="Alice", prompt="Trust?", options=("yes", "no"))
        )
    finally:
        server.stop()
    assert answer == "yes"
    probe = _calls(fake_dir)[-1]
    assert probe["tools"] == []  # no surface bound: the probe cannot act
    assert probe["session"] != session
    assert len(json.loads((fake_dir / "sessions" / f"{session}.json").read_text())) == 1
    assert (
        proxy.accumulator_for(agent.adapter.usage_label).get_usage_counters("probe")[
            "calls_with_usage"
        ]
        == 1
    )


@pytest.mark.parametrize("cls", [ClaudeCodeAgent, CodexAgent])
def test_a_failed_cli_run_raises(
    cls: type,
    backend: TwitterLikeApp,
    proxy: HarnessModelProxy,
    fake_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_CLI_FAIL", "1")
    agent = _agent(cls)
    server = _bound([agent], proxy, tmp_path)
    try:
        with pytest.raises(HarnessProcessError, match="overloaded|usage limit"):
            _turn(agent, backend)
    finally:
        server.stop()


def test_a_failed_claude_result_still_books_its_usage(
    backend: TwitterLikeApp,
    proxy: HarnessModelProxy,
    fake_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Claude Code's error result still carries modelUsage: the tokens were spent.
    monkeypatch.setenv("FAKE_CLI_FAIL", "1")
    agent = _agent(ClaudeCodeAgent)
    server = _bound([agent], proxy, tmp_path)
    try:
        with pytest.raises(HarnessProcessError, match="overloaded"):
            _turn(agent, backend)
    finally:
        server.stop()
    counters = proxy.accumulator_for(agent.adapter.usage_label).get_usage_counters("action")
    assert counters["prompt_tokens"] == 15
    assert counters["completion_tokens"] == 5
    assert counters["calls_with_usage"] == 1


@pytest.mark.parametrize("cls", [ClaudeCodeAgent, CodexAgent])
def test_a_non_zero_exit_after_usage_books_the_usage_then_raises(
    cls: type,
    backend: TwitterLikeApp,
    proxy: HarnessModelProxy,
    fake_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_CLI_EXIT", "3")
    agent = _agent(cls)
    server = _bound([agent], proxy, tmp_path)
    try:
        with pytest.raises(HarnessProcessError, match=r"exit 3"):
            _turn(agent, backend)
    finally:
        server.stop()
    counters = proxy.accumulator_for(agent.adapter.usage_label).get_usage_counters("action")
    assert counters["prompt_tokens"] == (15 if cls is ClaudeCodeAgent else 12)
    assert counters["completion_tokens"] == (5 if cls is ClaudeCodeAgent else 6)
    assert counters["calls_with_usage"] == 1


def _alive(pid: int) -> bool:
    """Whether ``pid`` is still a live (non-zombie) process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return True
    return not re.search(r"^State:\s+Z", status, re.MULTILINE)


def test_a_timed_out_cli_run_kills_the_whole_process_group(
    backend: TwitterLikeApp,
    proxy: HarnessModelProxy,
    fake_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only here does the fake CLI hang: it spawns a background child (like a CLI's own
    # helper processes) and sleeps; the child would otherwise outlive the timed-out turn
    # and keep acting under this agent's token.
    pid_file = tmp_path / "child.pid"
    monkeypatch.setenv("FAKE_CLI_HANG", str(pid_file))
    agent = _agent(ClaudeCodeAgent, timeout_s=1.5)
    server = _bound([agent], proxy, tmp_path)
    started = time.monotonic()
    try:
        with pytest.raises(HarnessProcessError, match=r"exceeded timeout_s=1\.5"):
            _turn(agent, backend)
    finally:
        server.stop()
    # The CLI process (which holds the stdout pipe) and its child were both killed, so
    # the turn ended right after the timeout rather than after the child's 60s sleep.
    assert time.monotonic() - started < 20
    assert pid_file.exists(), "the fake CLI never reached its hang point"
    child_pid = int(pid_file.read_text())
    deadline = time.monotonic() + 2.0
    while _alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(child_pid), f"child {child_pid} survived the process-group kill"
    assert not (fake_dir / "calls.jsonl").exists()  # the run never got to act


@pytest.mark.parametrize(
    ("adapter", "kept", "dropped"),
    [
        (
            lambda tmp_path: ClaudeCodeAdapter(name="Alice"),
            "ANTHROPIC_API_KEY",
            ("OPENAI_API_KEY", "GITHUB_TOKEN"),
        ),
        (
            lambda tmp_path: CodexAdapter(name="Alice", codex_home=str(tmp_path / "codex_home")),
            "OPENAI_API_KEY",
            ("ANTHROPIC_API_KEY", "GITHUB_TOKEN"),
        ),
    ],
    ids=["claude", "codex"],
)
def test_the_cli_environment_drops_every_secret_but_its_own(
    adapter: Any,
    kept: str,
    dropped: tuple[str, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    monkeypatch.setenv(MCP_TOKEN_ENV, "stale-token-from-the-runner")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "codex_home").mkdir()
    built = adapter(tmp_path)
    built.bind_process(
        HarnessProcessBinding(
            url="http://127.0.0.1:1/mcp",
            token="the-agents-token",
            registry=SurfaceRegistry(),
            workspace=tmp_path / "ws",
            record_usage=lambda *_: None,
        )
    )
    env = built._env()
    assert env["PATH"] == os.environ["PATH"]
    assert env["HOME"] == str(tmp_path / "home")
    assert env[kept] == os.environ[kept]
    for name in dropped:
        assert name not in env
    # The agent's own token replaces whatever the runner's environment held.
    assert env[MCP_TOKEN_ENV] == "the-agents-token"
    # Nothing else secret-looking leaks: only the CLI's login variables and the token.
    leaked = (
        {k for k in env if is_secret_key(k)} - set(type(built).credential_env) - {MCP_TOKEN_ENV}
    )
    assert leaked == set()


def test_a_missing_cli_or_binding_fails_loudly(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter(name="Alice")
    surface = ToolSurface(
        backend=None, agent_name="Alice", dispatch=lambda name, arguments: (False, "")
    )
    with pytest.raises(HarnessProcessError, match="no process binding"):
        adapter.run_turn(HarnessTurnRequest(agent_name="Alice", prompt="x", surface=surface))
    parsed = ClaudeCodeAdapter(name="Alice")._parse(
        json.dumps(
            {
                "type": "system",
                "subtype": "init",
                "mcp_servers": [{"name": "silisocs", "status": "failed"}],
            }
        )
    )
    assert "failed" in parsed.error
    assert CodexAdapter(name="Alice")._parse("").error


def test_workspace_names_must_not_collide(proxy: HarnessModelProxy, tmp_path: Path) -> None:
    agents = [_agent(ClaudeCodeAgent, name="Ann B"), _agent(ClaudeCodeAgent, name="Ann_B")]
    with pytest.raises(ValueError, match="collide"):
        setup_harness_tool_server(agents, proxy=proxy, workspace_root=tmp_path)


# --------------------------------------------------------------------------- #
# The MCP tool server over HTTP
# --------------------------------------------------------------------------- #


def _post(server: McpToolServer, token: str, payload: Any) -> tuple[int, Any]:
    request = urllib.request.Request(
        server.url,
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read()
            return response.status, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def test_mcp_server_authenticates_routes_and_follows_the_transport(backend: TwitterLikeApp) -> None:
    with McpToolServer() as server:
        token = server.register_agent("Alice")
        assert _post(server, "wrong", {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] == 401

        status, init = _post(
            server,
            token,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            },
        )
        assert status == 200 and init["result"]["protocolVersion"] == "2025-03-26"
        unknown = {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "initialize",
            "params": {"protocolVersion": "1999-01-01"},
        }
        assert _post(server, token, unknown)[1]["result"]["protocolVersion"] == "2025-11-25"
        # A notification is accepted with no body.
        assert _post(server, token, {"jsonrpc": "2.0", "method": "notifications/initialized"}) == (
            202,
            None,
        )

        # Outside a turn the agent has no tools, and a call is refused.
        listed = _post(server, token, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})[1]
        assert listed["result"]["tools"] == []

        surface = bridge_over(backend, "Alice")
        with server.registry.bound("Alice", surface):
            names = [
                tool["name"]
                for tool in _post(
                    server, token, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
                )[1]["result"]["tools"]
            ]
            assert "create_tweet" in names
            call = {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "create_tweet", "arguments": {"status": "hi"}},
            }
            assert _post(server, token, call)[1]["result"]["isError"] is False
        assert backend.count_committed_events(labels=["post"], agent="Alice") == 1

        get = urllib.request.Request(server.url, headers={"Authorization": f"Bearer {token}"})
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(get, timeout=10)
        assert refused.value.code == 405
