"""The ``sandbox`` slot of the CLI harnesses: bwrap, srt and docker around every CLI process.

The adapters drive the fake CLI (``_fake_harness_cli.py``) exactly as in
``test_harness_cli.py``, but through a sandbox: a real bubblewrap when this host can run
one, a stand-in ``docker`` that records its calls and executes the ``exec`` command, and
the pure command/settings composition for srt.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from silisocs.agents.harness.adapter import HarnessTurnRequest
from silisocs.agents.harness.bridge import ToolSurface
from silisocs.agents.harness.claude_code import ClaudeCodeAdapter, ClaudeCodeAgent
from silisocs.agents.harness.codex import CodexAdapter
from silisocs.agents.harness.mcp_server import McpToolServer
from silisocs.agents.harness.proxy import HarnessModelProxy
from silisocs.agents.harness.runtime import harness_adapter_closers, setup_harness_tool_server
from silisocs.agents.harness.sandbox import (
    BwrapSandbox,
    DockerSandbox,
    SandboxError,
    SandboxProfile,
    SrtSandbox,
    build_sandbox,
)
from silisocs.environments.backends.twitter_like.app import TwitterLikeApp
from silisocs.runtime.language_models import NoLanguageModel
from tests._game_master import bridge_over, recorded

_REPO = Path(__file__).resolve().parents[2]
_FAKE_CLI = _REPO / "tests" / "agents" / "_fake_harness_cli.py"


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


def _fake_claude(tmp_path: Path) -> Path:
    """An executable ``claude`` that is the fake CLI (so a sandbox wraps a real program)."""
    program = tmp_path / "bin" / "claude"
    program.parent.mkdir(parents=True, exist_ok=True)
    program.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{_FAKE_CLI}" claude "$@"\n')
    program.chmod(0o755)
    return program


def _calls(fake_dir: Path) -> list[dict[str, Any]]:
    path = fake_dir / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _turn(agent: Any, backend: TwitterLikeApp) -> tuple[Any, ToolSurface]:
    surface = bridge_over(backend, agent.name)
    request = HarnessTurnRequest(agent_name=agent.name, prompt="What now?", surface=surface)
    return agent.adapter.run_turn(request), surface


# --------------------------------------------------------------------------- #
# bwrap
# --------------------------------------------------------------------------- #


def _bwrap_works() -> bool:
    if shutil.which("bwrap") is None:
        return False
    probe = subprocess.run(
        ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "true"],
        capture_output=True,
        check=False,
    )
    return probe.returncode == 0


def test_bwrap_hides_the_home_and_mounts_the_cli_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".local" / "share" / "claude").mkdir(parents=True)
    (home / ".claude").mkdir()
    (home / ".claude" / ".credentials.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    workspace = tmp_path / "ws" / "Alice"
    sandbox = BwrapSandbox(ro_binds=["/data"], rw_binds=[str(tmp_path / "scratch")])
    profile = SandboxProfile(
        executable="/usr/bin/true",
        install_paths=("~/.local/share/claude",),
        credential_paths=("~/.claude/.credentials.json", "~/.codex/auth.json"),
    )
    argv = sandbox.wrap(
        ["claude", "-p"], agent="Alice", workspace=workspace, profile=profile, mcp_url=""
    )

    text = " ".join(argv)
    assert argv[:9] == [
        "bwrap",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
    ]
    assert f"--bind {workspace / '.home'} {home}" in text, "a per-agent home replaces the user's"
    assert f"--ro-bind {home / '.local/share/claude'} {home / '.local/share/claude'}" in text
    assert f"--ro-bind {home / '.claude/.credentials.json'}" in text
    assert "auth.json" not in text, "a login file that does not exist is not mounted"
    assert "/usr/bin" not in text, "paths outside the home are already visible read-only"
    assert f"--bind {workspace} {workspace}" in text
    assert "--ro-bind /data /data" in text and f"--bind {tmp_path / 'scratch'}" in text
    assert argv[-5:] == ["--die-with-parent", "--unshare-pid", "claude", "-p"][-5:] or argv[
        -2:
    ] == [
        "claude",
        "-p",
    ]
    assert text.index("--chdir") < text.index("claude -p")


@pytest.mark.skipif(not _bwrap_works(), reason="bubblewrap cannot run here")
def test_a_bwrap_agent_keeps_its_own_home_across_turns(
    backend: TwitterLikeApp,
    proxy: HarnessModelProxy,
    fake_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only here does the fake CLI write under its home: inside the sandbox that home is
    # the agent's private one, so the user's real home must stay untouched.
    real_marker = Path.home() / ".fake-cli"
    assert not real_marker.exists(), f"{real_marker} is left over from an earlier run"
    monkeypatch.setenv("FAKE_CLI_TRACK_HOME", "1")
    program = _fake_claude(tmp_path)
    agent = ClaudeCodeAgent(
        NoLanguageModel(),
        name="Alice",
        executable=str(program),
        sandbox={
            "built_in": "bwrap",
            "params": {
                # The interpreter (its uv install, symlink aliases included) and this
                # repository live under the hidden home; the fake CLI's files under the
                # private /tmp.
                "ro_binds": [sys.prefix, str(Path(sys.base_prefix).parent), str(_REPO)],
                "rw_binds": [str(tmp_path)],
            },
        },
    )
    server = setup_harness_tool_server([agent], proxy=proxy, workspace_root=tmp_path / "ws")
    assert server is not None
    try:
        _turn(agent, backend)
        _turn(agent, backend)
    finally:
        server.stop()

    assert backend.count_committed_events(labels=["post"], agent="Alice") == 2
    first, second = _calls(fake_dir)
    # The CLI saw the usual home path, but it was the agent's private directory...
    assert first["home"] == str(Path.home())
    private_home = tmp_path / "ws" / "Alice" / ".home"
    assert (private_home / ".fake-cli" / "calls").read_text() == "2"
    assert not real_marker.exists()
    # ...which persisted between the two turns (sessions survive, as resume needs).
    assert (first["home_calls_before"], second["home_calls_before"]) == (0, 1)
    assert second["resume"] == first["session"]


def test_bwrap_needs_linux_and_the_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = SandboxProfile(executable="claude")
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(SandboxError, match="needs Linux"):
        BwrapSandbox().setup(agent="A", workspace=tmp_path, profile=profile)
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(SandboxError, match="not installed"):
        BwrapSandbox(executable="bwrap-that-does-not-exist").setup(
            agent="A", workspace=tmp_path, profile=profile
        )


# --------------------------------------------------------------------------- #
# srt
# --------------------------------------------------------------------------- #


def test_srt_writes_an_allowlist_settings_file_per_agent(tmp_path: Path) -> None:
    workspace = tmp_path / "ws" / "Alice"
    workspace.mkdir(parents=True)
    sandbox = SrtSandbox(allowed_domains=["pypi.org"], allow_write=["/scratch"])
    profile = SandboxProfile(
        executable="claude",
        state_paths=("~/.claude", "~/.claude.json"),
        domains=("api.anthropic.com",),
    )
    argv = sandbox.wrap(
        ["claude", "-p"],
        agent="Alice",
        workspace=workspace,
        profile=profile,
        mcp_url="http://127.0.0.1:4321/mcp",
    )
    settings_path = workspace / ".srt-settings.json"
    assert argv == ["srt", "--settings", str(settings_path), "--", "claude", "-p"]
    settings = json.loads(settings_path.read_text())
    # The model API, the run's MCP server as the IP literal srt needs for loopback, extras.
    assert settings["network"]["allowedDomains"] == [
        "api.anthropic.com",
        "127.0.0.1:4321",
        "pypi.org",
    ]
    assert settings["filesystem"]["allowWrite"] == [
        str(workspace),
        "~/.claude",
        "~/.claude.json",
        "/tmp",
        "/scratch",
    ]
    assert "~/.ssh" in settings["filesystem"]["denyRead"]
    with pytest.raises(SandboxError, match="sandbox-runtime"):
        SrtSandbox(executable="srt-that-does-not-exist").setup(
            agent="A", workspace=workspace, profile=profile
        )


# --------------------------------------------------------------------------- #
# docker
# --------------------------------------------------------------------------- #


def _fake_docker(tmp_path: Path) -> Path:
    """A ``docker`` that logs every call and, for ``exec``, runs the command on the host."""
    program = tmp_path / "bin" / "docker"
    program.parent.mkdir(parents=True, exist_ok=True)
    log = tmp_path / "docker.log"
    program.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{log}"\n'
        'if [ "$1" != "exec" ]; then exit 0; fi\n'
        "shift\n"
        # skip the exec flags (-i, -w DIR, -e VAR) and the container name
        'while [ $# -gt 0 ]; do case "$1" in -i) shift;; -w|-e) shift 2;; *) break;; esac; done\n'
        "shift\n"
        'exec "$@"\n'
    )
    program.chmod(0o755)
    return program


def test_a_docker_sandbox_runs_one_container_per_agent_for_the_run(
    backend: TwitterLikeApp, proxy: HarnessModelProxy, fake_dir: Path, tmp_path: Path
) -> None:
    docker = _fake_docker(tmp_path)
    agent = ClaudeCodeAgent(
        NoLanguageModel(),
        name="Alice",
        executable=str(_fake_claude(tmp_path)),
        sandbox={
            "built_in": "docker",
            "params": {
                "image": "ghcr.io/example/claude:latest",
                "executable": str(docker),
                "run_args": ["--memory", "2g"],
                "mounts": ["/data:/data:ro"],
            },
        },
    )
    server = setup_harness_tool_server([agent], proxy=proxy, workspace_root=tmp_path / "ws")
    assert server is not None
    try:
        assert server.url.startswith("http://127.0.0.1:")
        _turn(agent, backend)
    finally:
        server.stop()
    for closer in harness_adapter_closers([agent]):
        closer()

    assert backend.count_committed_events(labels=["post"], agent="Alice") == 1
    run, exec_, rm = (tmp_path / "docker.log").read_text().splitlines()
    workspace = tmp_path / "ws" / "Alice"
    name = f"silisocs-Alice-{os.getpid()}"
    assert run.startswith(f"run -d --rm --name {name} --network host -v {workspace}:{workspace}")
    assert "-v /data:/data:ro" in run and "--memory 2g" in run
    assert run.endswith("ghcr.io/example/claude:latest sleep infinity")
    # The token and the isolation switches travel as pass-through environment.
    assert exec_.startswith(f"exec -i -w {workspace} -e SILISOCS_MCP_TOKEN -e CLAUDE_CODE_DISABLE_")
    assert f" {name} " in exec_
    assert rm == f"rm -f {name}"
    (call,) = _calls(fake_dir)
    assert call["env"]["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"


def test_a_container_off_the_host_network_reaches_the_server_on_every_interface(
    proxy: HarnessModelProxy, tmp_path: Path
) -> None:
    sandbox = DockerSandbox(image="img", network="bridge")
    assert sandbox.server_host == "0.0.0.0"
    assert sandbox.mcp_url("http://127.0.0.1:4321/mcp") == "http://host.docker.internal:4321/mcp"
    assert (
        DockerSandbox(image="img").mcp_url("http://127.0.0.1:4321/mcp")
        == "http://127.0.0.1:4321/mcp"
    )
    assert (
        DockerSandbox(image="img", network="bridge", mcp_host="10.0.0.5").mcp_url(
            "http://127.0.0.1:1/mcp"
        )
        == "http://10.0.0.5:1/mcp"
    )

    class _Adapter:
        server_host = "0.0.0.0"
        usage_label = "x"

        def bind_process(self, binding: Any) -> None:
            self.binding = binding

    adapter = _Adapter()
    agent = ClaudeCodeAgent(NoLanguageModel(), name="Alice")
    agent._adapter = adapter  # a process adapter asking for every interface
    server = setup_harness_tool_server([agent], proxy=proxy, workspace_root=tmp_path / "ws")
    assert server is not None
    try:
        assert server._server.server_address[0] == "0.0.0.0"  # type: ignore[union-attr]
        assert server.url.startswith("http://127.0.0.1:"), "host-side clients still use loopback"
        assert adapter.binding.url == server.url
    finally:
        server.stop()


def test_docker_reports_a_failed_run_and_needs_an_image(tmp_path: Path) -> None:
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\necho 'no such image' >&2\nexit 125\n")
    docker.chmod(0o755)
    with pytest.raises(SandboxError, match="no such image"):
        DockerSandbox(image="img", executable=str(docker)).setup(
            agent="A", workspace=tmp_path, profile=SandboxProfile(executable="claude")
        )
    with pytest.raises(ValueError, match="needs an image"):
        DockerSandbox(image="")
    with pytest.raises(SandboxError, match="setup"):
        DockerSandbox(image="img").wrap(
            ["claude"],
            agent="A",
            workspace=tmp_path,
            profile=SandboxProfile(executable="claude"),
            mcp_url="",
        )


# --------------------------------------------------------------------------- #
# The slot
# --------------------------------------------------------------------------- #


def test_the_sandbox_slot_resolves_like_every_slot() -> None:
    assert build_sandbox(None) is None
    assert build_sandbox({"built_in": "none"}) is None
    assert isinstance(build_sandbox({"built_in": "bwrap"}), BwrapSandbox)
    with pytest.raises(ValueError, match="params.sandbox"):
        build_sandbox({"built_in": "bwrap", "params": {"ro_bind": ["/x"]}})
    with pytest.raises(ValueError):
        build_sandbox({"built_in": "firejail"})


def test_a_sandboxed_codex_agent_skips_the_host_home_check(tmp_path: Path) -> None:
    home = tmp_path / "codex_home"
    home.mkdir()
    (home / "AGENTS.md").write_text("Always answer in haiku.")
    docker = _fake_docker(tmp_path)
    sandbox = {"built_in": "docker", "params": {"image": "img", "executable": str(docker)}}
    sandboxed = CodexAdapter(name="A", codex_home=str(home), sandbox=sandbox)
    plain = CodexAdapter(name="A", codex_home=str(home))
    binding_kwargs = {
        "url": "http://127.0.0.1:1/mcp",
        "token": "t",
        "registry": None,
        "workspace": tmp_path / "ws",
        "record_usage": lambda *_: None,
    }
    from silisocs.agents.harness.adapter import HarnessProcessBinding

    with pytest.raises(ValueError, match="user instructions"):
        plain.bind_process(HarnessProcessBinding(**binding_kwargs))  # type: ignore[arg-type]
    sandboxed.bind_process(HarnessProcessBinding(**binding_kwargs))  # type: ignore[arg-type]
    assert sandboxed.sandboxed and not plain.sandboxed
    sandboxed.close()
    assert (tmp_path / "docker.log").read_text().splitlines()[-1].startswith("rm -f silisocs-A-")


def test_side_tools_are_explained_as_not_acting(tmp_path: Path) -> None:
    from silisocs.agents.harness.adapter import HarnessProcessBinding

    def instructions(adapter: Any) -> str:
        adapter.bind_process(
            HarnessProcessBinding(
                url="http://127.0.0.1:1/mcp",
                token="t",
                registry=None,  # type: ignore[arg-type]
                workspace=tmp_path / adapter._name,
                record_usage=lambda *_: None,
            )
        )
        return (tmp_path / adapter._name / adapter.persona_file).read_text()

    assert "change nothing in the environment" not in instructions(ClaudeCodeAdapter(name="Plain"))
    assert "change nothing in the environment" in instructions(
        ClaudeCodeAdapter(name="Shell", builtin_tools=["Bash(git *)"])
    )
    assert "change nothing in the environment" in instructions(
        CodexAdapter(name="Web", builtin_tools=["web_search"], codex_home=str(tmp_path / "ch"))
    )


def test_claude_declares_what_it_needs_in_a_sandbox() -> None:
    profile = ClaudeCodeAdapter(name="A").sandbox_profile()
    assert profile.executable == "claude"
    assert profile.credential_paths == ("~/.claude/.credentials.json",)
    assert profile.env == (
        "SILISOCS_MCP_TOKEN",
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
    )
    assert "api.anthropic.com" in profile.domains
    codex = CodexAdapter(name="A", codex_home="/x").sandbox_profile()
    assert codex.credential_paths == ("~/.codex/auth.json",) and "CODEX_HOME" in codex.env
    # McpToolServer is imported for the type of the fixture; keep the import used.
    assert McpToolServer is not None


def test_bwrap_binds_a_symlinked_path_at_its_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlinked bind (a linked virtualenv) is bound at its target.

    bwrap cannot mount onto a symlink; the link is recreated when the private home
    hides it.
    """
    home = tmp_path / "home"
    target = tmp_path / "venvs" / "project"
    target.mkdir(parents=True)
    link = home / "project" / ".venv"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    monkeypatch.setenv("HOME", str(home))

    argv = BwrapSandbox(ro_binds=[str(link)]).wrap(
        ["cli"],
        agent="A",
        workspace=tmp_path / "ws",
        profile=SandboxProfile(executable="definitely-not-installed"),
        mcp_url="",
    )

    joined = " ".join(argv)
    assert f"--ro-bind {target} {target}" in joined
    assert f"--symlink {target} {link}" in joined
    assert f"--ro-bind {link} {link}" not in joined
