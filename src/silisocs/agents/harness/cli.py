"""Coding-agent CLIs (Claude Code, Codex) as silisocs harnesses: the shared machinery.

A CLI harness runs out of process: one headless CLI invocation is one harness turn (the
CLI's own agentic loop runs to completion inside it). :class:`CliHarnessAdapter` owns
everything the concrete CLIs share, so each of them only builds its command line and
parses its event stream:

- **Tools.** The CLI reaches the backend only through the run's MCP tool server
  (:mod:`.mcp_server`). The adapter binds the turn's :class:`ToolSurface` under the
  agent's name around the invocation, so every tool call goes through the agent's Tool
  Bridge (catalog, flow filter, actor injection, ``action_events.jsonl``). The bearer
  token travels in the :data:`MCP_TOKEN_ENV` environment variable, never on the command
  line. The concrete adapters disable the CLI's built-in tools by default.
- **Memory.** The CLI keeps its own session; the adapter resumes it every turn. A
  checkpoint must not see later turns appended to the session it recorded, so right
  after :meth:`snapshot` (and after :meth:`restore`) the next turn FORKS the session:
  a checkpointed session id is never written to again, and a resumed or branched run
  continues from exactly the checkpointed conversation. Probes always run on a fork, so
  they never enter the agent's memory, and no surface is bound, so they cannot act.
- **Persona and isolation.** The composed persona plus the operating instructions are
  written to the agent's own workspace, the directory the CLI runs in, and are the only
  instructions it gets: each CLI switches off the instruction files it would otherwise
  discover (parent directories, the user's own files) and its own cross-session memory.
- **Tools.** By default only the silisocs tools. ``builtin_tools`` re-enables the CLI's
  own tools (by name, or ``default`` for all of them) and ``mcp_servers`` adds MCP
  servers in the CLI's own config shape; neither reaches the Tool Bridge, so give such
  agents a sandbox (``command_prefix``).
- **Usage.** The CLI's model calls never pass through the Model Proxy, so the adapter
  books the usage each run reports into the run's ``llm_usage`` under its
  ``usage_label`` (``<cli>:<model>``), one aggregate call per invocation; the turn's
  ``harness_events.jsonl`` row keeps the CLI's own per-model breakdown.
- **Sandboxes.** ``sandbox`` is a slot (:mod:`.sandbox`: ``bwrap`` / ``srt`` /
  ``docker`` or a ``class_path``) that wraps every CLI process per agent and owns its
  lifecycle; the adapter declares what its CLI needs inside (:meth:`sandbox_profile`).
  ``command_prefix`` is the manual alternative, e.g. ``["docker", "exec", "-i", "-e",
  "SILISOCS_MCP_TOKEN", "-w", "{workspace}", "agent-{agent}"]``; ``{agent}`` and
  ``{workspace}`` are filled per agent. Both may be set: the prefix is outermost.

A failed invocation (non-zero exit, an error result, the tool server unreachable, a
timeout) raises :class:`HarnessProcessError`: the engine isolates and counts that one
agent turn, as for any failed turn.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, ClassVar

from silisocs.agents.harness.adapter import (
    HarnessProbeRequest,
    HarnessProcessBinding,
    HarnessTurnRequest,
)
from silisocs.agents.harness.mcp_server import MCP_SERVER_NAME, MCP_TOKEN_ENV
from silisocs.agents.harness.sandbox import LOOPBACK, Sandbox, SandboxProfile, build_sandbox
from silisocs.agents.harness.types import HarnessTurnResult
from silisocs.runtime.io.redaction import is_secret_key

_PREVIEW_CHARS = 500
_STDERR_TAIL_CHARS = 2000


class HarnessProcessError(RuntimeError):
    """One CLI harness invocation failed; the message says why."""


def preview(value: Any) -> str:
    """A bounded text preview of a transcript value."""
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= _PREVIEW_CHARS else text[:_PREVIEW_CHARS] + "…"


def workspace_dirname(agent_name: str) -> str:
    """A filesystem-safe directory name for an agent's workspace."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(agent_name)).strip("._") or "agent"


@dataclass
class CliRun:
    """What one CLI invocation produced, parsed from its event stream."""

    session_id: str = ""
    final_text: str = ""
    # The run's usage as the CLI reported it, per model (written to the turn's row).
    usage: dict[str, Any] = field(default_factory=dict)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    transcript: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""


def operating_instructions(agent_name: str, *, other_tools: bool = False) -> str:
    """How a CLI agent takes part, appended to its persona in the instruction file.

    ``other_tools`` adds the division of labour for an agent that also has the CLI's own
    tools (a shell, files, the web) or extra MCP servers: those are for its own work and
    change nothing in the environment, which it acts in only through the silisocs tools.
    """
    text = (
        "## How you take part\n\n"
        f"You are {agent_name}, a participant in a simulated environment. You act in it "
        f"only through the `{MCP_SERVER_NAME}` tools. Each message you receive is one "
        "turn: it shows what you observed since your last turn. Decide what "
        f"{agent_name} does now, take those actions with the tools, then end the turn "
        "with a one-sentence summary of what you did.\n"
    )
    if other_tools:
        text += (
            "\nAny other tools you have (a shell, files, the web, other servers) are for "
            "your own work: research, notes, computation. They change nothing in the "
            f"environment, and only what you do with the `{MCP_SERVER_NAME}` tools counts "
            "as acting in it.\n"
        )
    return text


class CliHarnessAdapter:
    """Shared base for a headless coding-agent CLI driven as a harness.

    A concrete CLI declares ``executable`` and ``persona_file`` and implements
    :meth:`_command` and :meth:`_parse`; a CLI that cannot fork a session as part of a
    run overrides :meth:`_prepare_session`.
    """

    executable: ClassVar[str]
    persona_file: ClassVar[str]
    # What the CLI needs inside a sandbox (see ``sandbox_profile``); host paths, ``~`` ok.
    sandbox_install_paths: ClassVar[tuple[str, ...]] = ()
    sandbox_credential_paths: ClassVar[tuple[str, ...]] = ()
    sandbox_state_paths: ClassVar[tuple[str, ...]] = ()
    sandbox_domains: ClassVar[tuple[str, ...]] = ()
    # The CLI's own login variables: the only secret-looking environment variables
    # handed to its process (and into its sandbox).
    credential_env: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self,
        *,
        name: str,
        model: str = "",
        executable: str = "",
        command_prefix: Sequence[str] = (),
        extra_args: Sequence[str] = (),
        mcp_servers: Mapping[str, Mapping[str, Any]] | None = None,
        sandbox: Mapping[str, Any] | None = None,
        timeout_s: float = 900.0,
    ) -> None:
        if MCP_SERVER_NAME in (mcp_servers or {}):
            raise ValueError(
                f"mcp_servers may not define {MCP_SERVER_NAME!r}: it is the run's own tool server."
            )
        self._name = str(name)
        self._model = str(model or "")
        self._program = str(executable or type(self).executable)
        self._command_prefix = [str(part) for part in command_prefix]
        self._extra_args = [str(arg) for arg in extra_args]
        # Extra MCP servers in the CLI's own config shape. Their calls never reach the
        # Tool Bridge (they act outside the simulated world); the transcript records them.
        self._mcp_servers = {str(name): dict(spec) for name, spec in (mcp_servers or {}).items()}
        self._sandbox: Sandbox | None = build_sandbox(sandbox)
        self._timeout_s = float(timeout_s)
        self._persona = ""
        self._binding: HarnessProcessBinding | None = None
        self._session_id = ""
        self._fork_next = False

    # ---- runtime binding -------------------------------------------------- #

    def bind_persona(self, persona: str) -> None:
        self._persona = str(persona or "")
        self._write_persona_file()

    def bind_process(self, binding: HarnessProcessBinding) -> None:
        if self._sandbox is not None:
            binding = replace(binding, url=self._sandbox.mcp_url(binding.url))
        self._binding = binding
        binding.workspace.mkdir(parents=True, exist_ok=True)
        if self._sandbox is not None:
            self._sandbox.setup(
                agent=workspace_dirname(self._name),
                workspace=binding.workspace,
                profile=self.sandbox_profile(),
            )
        self._write_persona_file()

    def close(self) -> None:
        """Release the agent's sandbox (a container), at the end of the run."""
        if self._sandbox is not None:
            self._sandbox.close()

    @property
    def sandboxed(self) -> bool:
        """Whether every CLI process runs inside a sandbox or a ``command_prefix`` wrapper."""
        return self._sandbox is not None or bool(self._command_prefix)

    @property
    def server_host(self) -> str:
        """Where the run's MCP tool server must listen for this agent to reach it."""
        return self._sandbox.server_host if self._sandbox is not None else LOOPBACK

    def sandbox_profile(self) -> SandboxProfile:
        """What this CLI needs inside its sandbox (declared on the class)."""
        return SandboxProfile(
            executable=self._program,
            install_paths=type(self).sandbox_install_paths,
            credential_paths=type(self).sandbox_credential_paths,
            state_paths=type(self).sandbox_state_paths,
            env=(MCP_TOKEN_ENV, *self._isolation_env(), *type(self).credential_env),
            domains=type(self).sandbox_domains,
        )

    def _write_persona_file(self) -> None:
        if self._binding is None:
            return
        instructions = operating_instructions(self._name, other_tools=self._offers_other_tools())
        parts = [f"# {self._name}", self._persona.strip(), instructions]
        text = "\n\n".join(part for part in parts if part)
        (self._binding.workspace / self.persona_file).write_text(text, encoding="utf-8")

    def _require_binding(self) -> HarnessProcessBinding:
        if self._binding is None:
            raise HarnessProcessError(
                f"{type(self).__name__} for {self._name!r} has no process binding: the "
                "runtime binds it to the run's MCP tool server at startup."
            )
        return self._binding

    # ---- turns and probes ------------------------------------------------- #

    def run_turn(self, request: HarnessTurnRequest) -> HarnessTurnResult:
        binding = self._require_binding()
        with binding.registry.bound(self._name, request.surface):
            run = self._invoke(
                request.message, self._session_id, fork=self._fork_next, phase="action"
            )
        self._session_id = run.session_id or self._session_id
        self._fork_next = False
        return HarnessTurnResult(
            final_text=run.final_text,
            usage=run.usage,
            finished=True,
            transcript=tuple(run.transcript),
        )

    def run_probe(self, request: HarnessProbeRequest) -> str:
        """Answer on a fork of the agent's session (never written back), with no tools."""
        run = self._invoke(request.instruction, self._session_id, fork=True, phase="probe")
        return run.final_text

    # ---- checkpoint ------------------------------------------------------- #

    def snapshot(self) -> dict[str, Any]:
        # The recorded session must stay exactly as checkpointed: the next turn forks.
        self._fork_next = bool(self._session_id)
        return {"session_id": self._session_id}

    def restore(self, state: dict[str, Any]) -> None:
        self._session_id = str(state.get("session_id") or "")
        self._fork_next = bool(self._session_id)

    # ---- one invocation --------------------------------------------------- #

    def _invoke(self, message: str, session_id: str, *, fork: bool, phase: str) -> CliRun:
        """Run the CLI once; book the usage it reports (even when the run then fails)."""
        binding = self._require_binding()
        session_id, fork = self._prepare_session(session_id, fork)
        argv = self._prefixed(self._command(binding, session_id=session_id, fork=fork))
        proc = self._spawn(argv, cwd=binding.workspace, stdin=subprocess.PIPE)
        try:
            stdout, stderr = proc.communicate(message, timeout=self._timeout_s)
        except subprocess.TimeoutExpired as exc:
            # The CLI and every process it spawned: a survivor would keep acting
            # under this agent's token in its next turn.
            kill_process_group(proc)
            raise HarnessProcessError(
                f"{self._program} turn for {self._name!r} exceeded timeout_s={self._timeout_s:g}."
            ) from exc
        run = self._parse(stdout)
        self._book(run, phase)
        if proc.returncode != 0 or run.error:
            tail = (stderr or stdout)[-_STDERR_TAIL_CHARS:].strip()
            detail = " ".join(part for part in (run.error, tail) if part)
            raise HarnessProcessError(
                f"{self._program} turn for {self._name!r} failed (exit {proc.returncode}): {detail}"
            )
        return run

    def _spawn(self, argv: Sequence[str], *, cwd: Any, stdin: Any) -> subprocess.Popen[str]:
        """Start the CLI in its own process group, pipes as text, with the agent's env."""
        try:
            return subprocess.Popen(
                argv,
                cwd=cwd,
                env=self._env(),
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise HarnessProcessError(
                f"{self._program!r} is not installed or not on PATH ({exc})."
            ) from exc

    def _prepare_session(self, session_id: str, fork: bool) -> tuple[str, bool]:
        """The session to resume and whether the CLI command itself must fork it."""
        return session_id, fork and bool(session_id)

    def _prefixed(self, command: list[str]) -> list[str]:
        """``command`` inside its sandbox, behind the ``command_prefix`` wrapper."""
        binding = self._require_binding()
        workspace = str(binding.workspace)
        agent = workspace_dirname(self._name)
        if self._sandbox is not None:
            command = self._sandbox.wrap(
                command,
                agent=agent,
                workspace=binding.workspace,
                profile=self.sandbox_profile(),
                mcp_url=binding.url,
            )
        prefix = [
            part.replace("{agent}", agent).replace("{workspace}", workspace)
            for part in self._command_prefix
        ]
        return [*prefix, *command]

    def _env(self) -> dict[str, str]:
        """The CLI's environment: ours minus every secret it does not need.

        Provider keys and other credentials in the runner's environment never reach a
        process that may hold a shell; the CLI's own login variables
        (``credential_env``) and the agent's tool-server token do.
        """
        token = self._require_binding().token
        keep = set(type(self).credential_env)
        inherited = {k: v for k, v in os.environ.items() if k in keep or not is_secret_key(k)}
        return {**inherited, **self._isolation_env(), MCP_TOKEN_ENV: token}

    def _isolation_env(self) -> dict[str, str]:
        """Environment that keeps the user's own instructions and memory out of the CLI."""
        return {}

    def _offers_other_tools(self) -> bool:
        """Whether the agent has tools besides the silisocs ones (a subclass adds its own)."""
        return bool(self._mcp_servers)

    @property
    def usage_label(self) -> str:
        """The ``llm_usage`` model label this agent's CLI usage is booked under."""
        return f"{type(self).executable}:{self._model or 'default'}"

    def _book(self, run: CliRun, phase: str) -> None:
        self._require_binding().record_usage(run.prompt_tokens, run.completion_tokens, phase)

    # ---- per CLI ---------------------------------------------------------- #

    def _command(self, binding: HarnessProcessBinding, *, session_id: str, fork: bool) -> list[str]:
        """The CLI command line (the prompt arrives on stdin)."""
        raise NotImplementedError

    def _parse(self, stdout: str) -> CliRun:
        """Parse the CLI's JSONL event stream."""
        raise NotImplementedError


def kill_process_group(proc: subprocess.Popen[Any]) -> None:
    """Kill a CLI started with ``start_new_session`` and everything it spawned, then reap it."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (AttributeError, ProcessLookupError, PermissionError):  # no killpg, or gone
        proc.kill()
    proc.communicate()


def jsonl_events(stdout: str) -> list[Mapping[str, Any]]:
    """The JSON objects in a JSONL stream, skipping any non-JSON line a CLI prints."""
    events: list[Mapping[str, Any]] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, Mapping):
            events.append(event)
    return events
