"""Claude Code as a silisocs harness: one headless ``claude -p`` run per turn.

The shared CLI machinery (tool binding, session forks, usage, workspace) lives in
:mod:`.cli`; this module only builds the command line and parses Claude Code's
``stream-json`` events. The defaults lock the CLI down to the silisocs tools:

- ``--strict-mcp-config`` with only the run's MCP tool server, whose bearer token is
  read from the environment (``${SILISOCS_MCP_TOKEN}`` in the header);
- ``--tools ""`` (no built-in tools) and ``--permission-mode dontAsk``, so nothing
  outside ``--allowedTools`` runs. ``builtin_tools`` names built-in tools to keep
  (pre-approved), each a tool name or a Claude Code permission rule that narrows it
  (``Bash(git *)``, ``WebFetch(domain:arxiv.org)``), or ``[default]`` for all of them,
  which needs a ``permission_mode`` that lets them run (``bypassPermissions``, in a
  sandbox); ``mcp_servers`` adds MCP servers (Claude's ``mcpServers`` shape), whose
  tools are pre-approved;
- the agent's only instructions are its persona, appended to Claude Code's system
  prompt (``--append-system-prompt-file``). ``CLAUDE.md``/``AGENTS.md`` discovery and
  auto-memory are off (``CLAUDE_CODE_DISABLE_CLAUDE_MDS``,
  ``CLAUDE_CODE_DISABLE_AUTO_MEMORY`` and the same in ``--settings``), so a run
  directory inside a repository never hands an agent that repository's instructions, and
  agents never share Claude's per-project memory. ``--setting-sources project`` and
  ``--disable-slash-commands`` keep the user's settings, hooks, plugins and skills out.

Requires the ``claude`` CLI, authenticated (``silisocs doctor`` reports it).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from silisocs.agents.harness.adapter import HarnessProcessBinding
from silisocs.agents.harness.base import HarnessAgent
from silisocs.agents.harness.cli import CliHarnessAdapter, CliRun, jsonl_events, preview
from silisocs.agents.harness.mcp_server import MCP_SERVER_NAME, MCP_TOKEN_ENV
from silisocs.runtime.language_models import LanguageModel

# ``builtin_tools: [default]`` keeps every built-in tool (``--tools default``).
_ALL_TOOLS = "default"
# Instruction files and memory the CLI would otherwise load from outside the agent.
_ISOLATION_SETTINGS = {
    "claudeMdExcludes": ["**/CLAUDE.md", "**/CLAUDE.local.md", "**/AGENTS.md"],
    "autoMemoryEnabled": False,
}


class ClaudeCodeAdapter(CliHarnessAdapter):
    """Drive one Claude Code headless run per harness turn."""

    executable = "claude"
    # Not CLAUDE.md: instruction-file discovery is off; this is appended to the prompt.
    persona_file = "persona.md"
    # Inside a sandbox: the native install, the login file, where it keeps state.
    sandbox_install_paths = ("~/.local/share/claude",)
    sandbox_credential_paths = ("~/.claude/.credentials.json",)
    sandbox_state_paths = ("~/.claude", "~/.claude.json")
    sandbox_domains = ("api.anthropic.com", "*.anthropic.com")
    credential_env = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")

    def __init__(
        self, *, builtin_tools: Sequence[str] = (), permission_mode: str = "dontAsk", **cli: Any
    ) -> None:
        super().__init__(**cli)
        # Each entry is a tool name or a permission rule (``Tool(specifier)``) narrowing it.
        self._builtin_tools = [str(tool).strip() for tool in builtin_tools]
        self._all_builtin = _ALL_TOOLS in self._builtin_tools
        if self._all_builtin and self._builtin_tools != [_ALL_TOOLS]:
            raise ValueError(f"builtin_tools: [{_ALL_TOOLS}] cannot be combined with tool names.")
        if self._all_builtin and permission_mode == "dontAsk":
            raise ValueError(
                "builtin_tools: [default] offers every built-in tool, but permission_mode "
                "dontAsk denies any tool not named in builtin_tools. Name the tools, or set "
                "permission_mode: bypassPermissions and run the agent in a sandbox."
            )
        self._permission_mode = str(permission_mode)

    def _isolation_env(self) -> dict[str, str]:
        return {"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}

    def _offers_other_tools(self) -> bool:
        return bool(self._builtin_tools) or super()._offers_other_tools()

    def _tool_names(self) -> list[str]:
        """The bare tool names behind ``builtin_tools`` (``--tools`` takes names, not rules)."""
        return list(dict.fromkeys(_rule_tool_name(rule) for rule in self._builtin_tools))

    def _command(self, binding: HarnessProcessBinding, *, session_id: str, fork: bool) -> list[str]:
        server = {
            "type": "http",
            "url": binding.url,
            "headers": {"Authorization": f"Bearer ${{{MCP_TOKEN_ENV}}}"},
        }
        servers = {MCP_SERVER_NAME: server, **self._mcp_servers}
        approved = [f"mcp__{name}" for name in servers]
        if not self._all_builtin:
            approved += self._builtin_tools
        command = [
            self._program,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--mcp-config",
            json.dumps({"mcpServers": servers}),
            "--strict-mcp-config",
            "--tools",
            ",".join(self._tool_names()),
            "--allowedTools",
            ",".join(approved),
            "--permission-mode",
            self._permission_mode,
            "--setting-sources",
            "project",
            "--settings",
            json.dumps(_ISOLATION_SETTINGS),
            "--disable-slash-commands",
            "--append-system-prompt-file",
            str(binding.workspace / self.persona_file),
        ]
        if self._model:
            command += ["--model", self._model]
        if session_id:
            command += ["--resume", session_id, *(["--fork-session"] if fork else [])]
        return [*command, *self._extra_args]

    def _parse(self, stdout: str) -> CliRun:
        run = CliRun()
        result: Mapping[str, Any] | None = None
        for event in jsonl_events(stdout):
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "init":
                run.session_id = str(event.get("session_id") or "")
                run.error = _mcp_server_error(event)
                if run.error:
                    return run
            elif kind in ("assistant", "user"):
                run.transcript.extend(_transcript_steps(event))
            elif kind == "result":
                result = event
        if result is None:
            run.error = run.error or "Claude Code produced no result event."
            return run
        run.session_id = str(result.get("session_id") or run.session_id)
        run.final_text = str(result.get("result") or "")
        if result.get("is_error"):
            run.error = run.final_text or str(result.get("subtype") or "error result")
        per_model = result.get("modelUsage") or {}
        for usage in per_model.values() if isinstance(per_model, Mapping) else ():
            run.prompt_tokens += sum(
                int(usage.get(key) or 0)
                for key in ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
            )
            run.completion_tokens += int(usage.get("outputTokens") or 0)
        run.usage = {
            "prompt_tokens": run.prompt_tokens,
            "completion_tokens": run.completion_tokens,
            "cost_usd": result.get("total_cost_usd"),
            "num_turns": result.get("num_turns"),
            "models": dict(per_model) if isinstance(per_model, Mapping) else {},
        }
        return run


def _rule_tool_name(rule: str) -> str:
    """The tool a permission rule names: ``Bash(git *)`` -> ``Bash``; a bare name stays."""
    return rule.split("(", 1)[0].strip()


def _mcp_server_error(init: Mapping[str, Any]) -> str:
    """Why the silisocs tool server is not connected (``""`` when it is)."""
    for server in init.get("mcp_servers") or ():
        if isinstance(server, Mapping) and server.get("name") == MCP_SERVER_NAME:
            status = str(server.get("status") or "")
            return "" if status == "connected" else f"silisocs MCP server is {status!r}."
    return "silisocs MCP server is missing from the session."


def _block_text(content: Any) -> str:
    """A tool result's text: a plain string, or the text parts of a content list."""
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "") for part in content if isinstance(part, Mapping)
        )
    return str(content or "")


def _transcript_steps(event: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The text, tool uses and tool results in one assistant/user message.

    A tool use is marked ``side`` unless it is one of the run's own tools (served
    as ``mcp__<server>__<action>``): side tools are recorded as the agent's own
    actions, apart from its backend actions.
    """
    message = event.get("message") or {}
    content = message.get("content") if isinstance(message, Mapping) else None
    steps: list[dict[str, Any]] = []
    for block in content if isinstance(content, list) else ():
        if not isinstance(block, Mapping):
            continue
        kind = block.get("type")
        if kind == "text" and str(block.get("text") or "").strip():
            steps.append({"type": "text", "text": preview(block["text"])})
        elif kind == "tool_use":
            name = str(block.get("name") or "")
            steps.append(
                {
                    "type": "tool_use",
                    "name": name,
                    "input": block.get("input"),
                    "side": not name.startswith(f"mcp__{MCP_SERVER_NAME}__"),
                }
            )
        elif kind == "tool_result":
            steps.append(
                {
                    "type": "tool_result",
                    "is_error": bool(block.get("is_error")),
                    "content": preview(_block_text(block.get("content"))),
                }
            )
    return steps


class ClaudeCodeAgent(HarnessAgent):
    """A silisocs agent backed by Claude Code (``claude -p``), one run per turn.

    Referenceable via ``persona_pipeline.classes.<class>.class_path``:
    ``silisocs.agents.harness.claude_code.ClaudeCodeAgent``. ``claude_model`` picks
    Claude Code's model (its default when empty); the class's own ``model`` answers
    probes in ``probe_mode: model``.
    """

    def __init__(
        self,
        model: LanguageModel,
        *,
        name: str,
        claude_model: str = "",
        builtin_tools: Sequence[str] = (),
        permission_mode: str = "dontAsk",
        mcp_servers: Mapping[str, Mapping[str, Any]] | None = None,
        sandbox: Mapping[str, Any] | None = None,
        executable: str = "",
        command_prefix: Sequence[str] = (),
        extra_args: Sequence[str] = (),
        timeout_s: float = 900.0,
        **harness: Any,
    ) -> None:
        adapter = ClaudeCodeAdapter(
            name=name,
            model=claude_model,
            builtin_tools=builtin_tools,
            permission_mode=permission_mode,
            mcp_servers=mcp_servers,
            sandbox=sandbox,
            executable=executable,
            command_prefix=command_prefix,
            extra_args=extra_args,
            timeout_s=timeout_s,
        )
        super().__init__(model, name=name, adapter=adapter, **harness)
