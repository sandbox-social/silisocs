"""OpenAI Codex as a silisocs harness: one headless ``codex exec`` run per turn.

The shared CLI machinery (tool binding, session forks, usage, workspace) lives in
:mod:`.cli`; this module builds the ``codex exec`` / ``codex exec resume`` command line
and parses its ``--json`` events. ``codex exec`` cannot fork a session, so a fork (after
a checkpoint, and for every probe) is one ``thread/fork`` request to a short-lived
``codex app-server``; the turn then resumes the forked thread. The defaults lock the CLI
down to the silisocs tools:

- the run's MCP tool server is the only MCP server (``--ignore-user-config`` drops the
  user's ``config.toml``); its bearer token is read from ``SILISOCS_MCP_TOKEN``;
- the shell, web search, sub-agent, app-connector, plugin and memory tools are off and
  its shell sandbox is ``read-only``. ``builtin_tools`` re-enables ``shell``,
  ``web_search`` and ``multi_agent`` by name (``[default]`` for all three; pair ``shell``
  with ``shell_sandbox: workspace-write``); ``mcp_servers`` adds MCP servers (Codex's
  ``mcp_servers`` table shape). App connectors and plugins stay off: they reach the
  user's own accounts;
- ``approval_policy = "never"``: nothing waits on a human;
- the agent's only instructions are the ``AGENTS.md`` in its workspace:
  ``project_root_markers = []`` stops Codex collecting ``AGENTS.md`` files from parent
  directories. Codex always reads ``$CODEX_HOME/AGENTS.md`` and the user's skills, so
  a Codex home holding either is refused at startup; point ``codex_home`` at a clean
  home logged in once (``CODEX_HOME=<dir> codex login``). Under a ``sandbox`` or a
  ``command_prefix`` the Codex home is the sandbox's (``bwrap`` gives each agent an
  empty one, with only the login file mounted in), and yours to keep clean.

Requires the ``codex`` CLI, authenticated (``silisocs doctor`` reports it).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from silisocs.agents.harness.adapter import HarnessProcessBinding
from silisocs.agents.harness.base import HarnessAgent
from silisocs.agents.harness.cli import (
    CliHarnessAdapter,
    CliRun,
    HarnessProcessError,
    jsonl_events,
    kill_process_group,
    preview,
)
from silisocs.agents.harness.mcp_server import MCP_SERVER_NAME, MCP_TOKEN_ENV
from silisocs.runtime.language_models import LanguageModel

# Disabled whatever ``builtin_tools`` says: they reach the user's own accounts and
# cross-session memory.
_ALWAYS_DISABLED = ("apps", "plugins", "memories")
# ``builtin_tools`` names -> the Codex features they need (``web_search`` is a setting).
_BUILTIN_TOOLS = {
    "shell": ("shell_tool", "unified_exec"),
    "multi_agent": ("multi_agent",),
    "web_search": (),
}
_ALL_TOOLS = "default"
# What a Codex home may hold that every agent would read: user instructions and skills
# (``skills/.system`` holds Codex's own bundled skills, part of the CLI as shipped).
_USER_INSTRUCTION_FILES = ("AGENTS.md", "AGENTS.override.md")
_FORK_TIMEOUT_S = 60.0


class CodexAdapter(CliHarnessAdapter):
    """Drive one Codex headless run per harness turn."""

    executable = "codex"
    persona_file = "AGENTS.md"
    # Inside a sandbox: the standalone install, the login file, where it keeps state.
    sandbox_install_paths = ("~/.codex/packages",)
    sandbox_credential_paths = ("~/.codex/auth.json",)
    sandbox_state_paths = ("~/.codex",)
    sandbox_domains = ("chatgpt.com", "*.chatgpt.com", "*.openai.com")
    credential_env = ("OPENAI_API_KEY", "CODEX_API_KEY")

    def __init__(
        self,
        *,
        builtin_tools: Sequence[str] = (),
        shell_sandbox: str = "read-only",
        codex_home: str = "",
        **cli: Any,
    ) -> None:
        super().__init__(**cli)
        names = [str(tool) for tool in builtin_tools]
        if _ALL_TOOLS in names:
            if names != [_ALL_TOOLS]:
                raise ValueError(
                    f"builtin_tools: [{_ALL_TOOLS}] cannot be combined with tool names."
                )
            names = list(_BUILTIN_TOOLS)
        unknown = sorted(set(names) - set(_BUILTIN_TOOLS))
        if unknown:
            raise ValueError(
                f"Unknown Codex builtin_tools {unknown}; choose from "
                f"{sorted(_BUILTIN_TOOLS)} or [{_ALL_TOOLS}]."
            )
        self._builtin_tools = set(names)
        self._shell_sandbox = str(shell_sandbox)
        self._codex_home = str(codex_home or "")

    def bind_process(self, binding: HarnessProcessBinding) -> None:
        if not self.sandboxed:
            self._check_codex_home()
        super().bind_process(binding)

    def _check_codex_home(self) -> None:
        """Refuse a Codex home whose user instructions or skills every agent would read."""
        home = Path(self._codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        found = [
            str(home / name)
            for name in _USER_INSTRUCTION_FILES
            if (home / name).is_file() and (home / name).read_text(encoding="utf-8").strip()
        ]
        skills = home / "skills"
        if skills.is_dir():
            found += [
                str(entry) for entry in sorted(skills.iterdir()) if not entry.name.startswith(".")
            ]
        if found:
            raise ValueError(
                f"Codex would give agent {self._name!r} the user instructions in {found}. "
                "Point codex_home at a clean Codex home (log in once with "
                "`CODEX_HOME=<dir> codex login`), or empty those files."
            )

    def _isolation_env(self) -> dict[str, str]:
        return {"CODEX_HOME": self._codex_home} if self._codex_home else {}

    def _offers_other_tools(self) -> bool:
        return bool(self._builtin_tools) or super()._offers_other_tools()

    def _feature_flags(self) -> list[str]:
        kept = {feature for tool in self._builtin_tools for feature in _BUILTIN_TOOLS[tool]}
        disabled = [
            *_ALWAYS_DISABLED,
            *(f for fs in _BUILTIN_TOOLS.values() for f in fs if f not in kept),
        ]
        flags = [arg for feature in disabled for arg in ("--disable", feature)]
        if "web_search" not in self._builtin_tools:
            flags += ["-c", 'web_search="disabled"']
        return flags

    def _mcp_server_flags(self) -> list[str]:
        return [
            arg
            for name, spec in self._mcp_servers.items()
            for arg in ("-c", f"mcp_servers.{_toml_key(name)}={_toml_value(spec)}")
        ]

    def _command(self, binding: HarnessProcessBinding, *, session_id: str, fork: bool) -> list[str]:
        del fork  # forks happen in _prepare_session: codex exec cannot fork
        server = f"mcp_servers.{MCP_SERVER_NAME}"
        options = [
            "--json",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--ignore-rules",
            "-c",
            'approval_policy="never"',
            "-c",
            "project_root_markers=[]",
            "-c",
            f"sandbox_mode={json.dumps(self._shell_sandbox)}",
            "-c",
            f"{server}.url={json.dumps(binding.url)}",
            "-c",
            f"{server}.bearer_token_env_var={json.dumps(MCP_TOKEN_ENV)}",
            *self._feature_flags(),
            *self._mcp_server_flags(),
            *(["-m", self._model] if self._model else []),
            *self._extra_args,
        ]
        if session_id:
            return [self._program, "exec", "resume", *options, session_id, "-"]
        return [self._program, "exec", *options, "-"]

    def _prepare_session(self, session_id: str, fork: bool) -> tuple[str, bool]:
        if fork and session_id:
            return self._fork_thread(session_id), False
        return session_id, False

    def _fork_thread(self, thread_id: str) -> str:
        """Fork ``thread_id`` with one ``thread/fork`` request to ``codex app-server``."""
        argv = self._prefixed(
            [self._program, "app-server", *(f for d in _ALWAYS_DISABLED for f in ("--disable", d))]
        )
        requests = [
            {
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "silisocs", "version": "1"}},
            },
            {"method": "initialized"},
            {
                "id": 2,
                "method": "thread/fork",
                "params": {"threadId": thread_id, "excludeTurns": True},
            },
        ]
        proc = self._spawn(argv, cwd=self._require_binding().workspace, stdin=subprocess.PIPE)
        timer = threading.Timer(_FORK_TIMEOUT_S, proc.kill)
        timer.start()
        try:
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write("".join(json.dumps(request) + "\n" for request in requests))
                proc.stdin.flush()
            except BrokenPipeError as exc:  # the server died before reading its requests
                raise HarnessProcessError(
                    f"codex app-server exited before forking session {thread_id} for "
                    f"{self._name!r}."
                ) from exc
            for line in proc.stdout:  # read as the server answers; it stays running
                reply = next((e for e in jsonl_events(line) if e.get("id") == 2), None)
                if reply is None:
                    continue
                forked = ((reply.get("result") or {}).get("thread") or {}).get("id")
                if not forked:
                    raise HarnessProcessError(
                        f"codex could not fork session {thread_id} for {self._name!r}: "
                        f"{reply.get('error') or reply}"
                    )
                return str(forked)
            raise HarnessProcessError(
                f"codex app-server exited before forking session {thread_id} for {self._name!r}."
            )
        finally:
            timer.cancel()
            kill_process_group(proc)

    def _parse(self, stdout: str) -> CliRun:
        run = CliRun()
        completed = False
        for event in jsonl_events(stdout):
            kind = event.get("type")
            if kind == "thread.started":
                run.session_id = str(event.get("thread_id") or "")
            elif kind == "item.completed":
                item = event.get("item") or {}
                if item.get("type") == "agent_message":
                    run.final_text = str(item.get("text") or "")
                step = _transcript_step(item)
                if step is not None:
                    run.transcript.append(step)
            elif kind == "turn.completed":
                completed = True
                usage = event.get("usage") or {}
                run.prompt_tokens += int(usage.get("input_tokens") or 0)
                run.completion_tokens += int(usage.get("output_tokens") or 0)
                run.usage = {
                    "prompt_tokens": run.prompt_tokens,
                    "completion_tokens": run.completion_tokens,
                    "models": {self.usage_label: dict(usage)},
                }
            elif kind == "turn.failed":
                run.error = str((event.get("error") or {}).get("message") or "turn failed")
            elif kind == "error":
                run.error = str(event.get("message") or "stream error")
        if not completed and not run.error:
            run.error = "Codex produced no turn.completed event."
        return run


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key)


def _toml_value(value: Any) -> str:
    """A value as an inline TOML literal, for a ``-c key=value`` override."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, Mapping):
        items = ", ".join(f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in value.items())
        return "{" + items + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    return json.dumps(str(value))


def _transcript_step(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """One completed Codex item as a transcript step (``None`` for reasoning).

    A tool use is marked ``side`` unless it is one of the run's own MCP tools: side
    tools are recorded as the agent's own actions, apart from its backend actions.
    """
    kind = item.get("type")
    if kind == "agent_message":
        return {"type": "text", "text": preview(item.get("text") or "")}
    if kind == "mcp_tool_call":
        return {
            "type": "tool_use",
            "name": f"{item.get('server')}.{item.get('tool')}",
            "input": item.get("arguments"),
            "status": item.get("status"),
            "is_error": bool(item.get("error")),
            "side": item.get("server") != MCP_SERVER_NAME,
        }
    if kind == "command_execution":
        return {
            "type": "tool_use",
            "name": "shell",
            "input": preview(item.get("command") or ""),
            "status": item.get("status"),
            "exit_code": item.get("exit_code"),
            "side": True,
        }
    if kind in ("web_search", "file_change"):
        return {
            "type": "tool_use",
            "name": kind,
            "input": preview(item.get("query") or item.get("changes")),
            "side": True,
        }
    if kind == "error":
        return {"type": "error", "message": preview(item.get("message") or "")}
    return None


class CodexAgent(HarnessAgent):
    """A silisocs agent backed by OpenAI Codex (``codex exec``), one run per turn.

    Referenceable via ``persona_pipeline.classes.<class>.class_path``:
    ``silisocs.agents.harness.codex.CodexAgent``. ``codex_model`` picks Codex's model
    (its default when empty); the class's own ``model`` answers probes in
    ``probe_mode: model``.
    """

    def __init__(
        self,
        model: LanguageModel,
        *,
        name: str,
        codex_model: str = "",
        builtin_tools: Sequence[str] = (),
        shell_sandbox: str = "read-only",
        codex_home: str = "",
        mcp_servers: Mapping[str, Mapping[str, Any]] | None = None,
        sandbox: Mapping[str, Any] | None = None,
        executable: str = "",
        command_prefix: Sequence[str] = (),
        extra_args: Sequence[str] = (),
        timeout_s: float = 900.0,
        **harness: Any,
    ) -> None:
        adapter = CodexAdapter(
            name=name,
            model=codex_model,
            builtin_tools=builtin_tools,
            shell_sandbox=shell_sandbox,
            codex_home=codex_home,
            mcp_servers=mcp_servers,
            sandbox=sandbox,
            executable=executable,
            command_prefix=command_prefix,
            extra_args=extra_args,
            timeout_s=timeout_s,
        )
        super().__init__(model, name=name, adapter=adapter, **harness)
