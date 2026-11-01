"""Process sandboxes for out-of-process harness agents (the ``sandbox`` slot).

A coding-agent CLI given real built-in tools has a shell and a file system. Its own
sandbox confines only the shell commands it runs, not its file tools or MCP servers, so
a swarm of such agents needs each CLI *process* wrapped. A :class:`Sandbox` does that
per agent: it turns the adapter's command line into a sandboxed one and, when the
sandbox has a lifecycle (a container), starts it at bind time and stops it with the
run. The adapter declares what its CLI needs inside (:class:`SandboxProfile`): the
install the CLI reads, the login file it needs, the environment it must receive, and
the hosts its own model calls reach. Three built-ins, selected with
``params.sandbox: {built_in: ..., params: {...}}`` on any CLI harness class:

- ``bwrap`` (Linux, no privileges): bubblewrap with the host read-only, a private
  ``/tmp``, and the user's home replaced by a per-agent home under the agent's
  workspace, so sessions, config and caches persist across turns but never leak
  between agents or into the user's own. The network is the host's (the run's MCP
  tool server is on loopback).
- ``srt`` (macOS, Linux, Windows): Anthropic's ``sandbox-runtime``. Seatbelt on macOS,
  bubblewrap on Linux, WFP on Windows, with a *network allowlist*: only the CLI's model
  API, the run's MCP tool server and ``allowed_domains`` are reachable. Needs ``srt``
  installed (``npm i -g @anthropic-ai/sandbox-runtime``; Linux also needs ``socat``).
- ``docker`` (anywhere Docker runs, the Windows answer): one container per agent, kept
  alive for the run, the CLI invoked with ``docker exec``. The image must have the CLI
  installed; the login file is mounted read-only. With ``network: host`` (Linux) the
  container shares the host's loopback; any other network makes the run's MCP tool
  server listen on every interface (bearer tokens still guard it) and points the
  container at ``host.docker.internal``.

A custom sandbox is a ``class_path`` to a :class:`Sandbox` subclass.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from silisocs.runtime.class_loading import build_slot, slot_parts

LOOPBACK = "127.0.0.1"
ANY_HOST = "0.0.0.0"
DOCKER_HOST_ALIAS = "host.docker.internal"
_AGENT_HOME_DIR = ".home"
_SRT_SETTINGS_FILE = ".srt-settings.json"


class SandboxError(RuntimeError):
    """A sandbox cannot be set up or run here; the message says what is missing."""


@dataclass(frozen=True)
class SandboxProfile:
    """What one CLI needs inside its sandbox (declared by its adapter).

    ``install_paths`` and ``credential_paths`` are host paths (``~`` allowed) exposed
    read-only; the executable's own location is found with ``which`` and added. The
    CLI writes its sessions and config under ``state_paths``. ``env`` names the
    variables the CLI must receive from the adapter's environment (the MCP token, the
    isolation switches); ``domains`` are the hosts its own model calls reach.
    """

    executable: str
    install_paths: tuple[str, ...] = ()
    credential_paths: tuple[str, ...] = ()
    state_paths: tuple[str, ...] = ()
    env: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()

    def install_dirs(self) -> list[Path]:
        """Existing directories the CLI is installed in (``which`` + its real location)."""
        dirs: dict[Path, None] = {}
        found = shutil.which(self.executable)
        if found:
            program = Path(found)
            dirs[program.parent] = None
            dirs[program.resolve().parent] = None
        for raw in self.install_paths:
            path = _expand(raw)
            if path.exists():
                dirs[path] = None
        return list(dirs)

    def credentials(self) -> list[Path]:
        """The login files that exist on this host."""
        return [path for raw in self.credential_paths if (path := _expand(raw)).exists()]


def _expand(raw: str) -> Path:
    return Path(os.path.expandvars(str(raw))).expanduser()


class Sandbox:
    """The sandbox contract; the defaults are a plain pass-through with no lifecycle."""

    # Where the run's MCP tool server must listen for this sandbox's processes to reach
    # it (loopback unless the sandbox has its own network namespace).
    server_host: str = LOOPBACK

    def mcp_url(self, url: str) -> str:
        """The MCP tool server's URL as seen from inside the sandbox."""
        return url

    def setup(self, *, agent: str, workspace: Path, profile: SandboxProfile) -> None:
        """Prepare the agent's sandbox once, at bind time (a per-agent home, a container)."""

    def wrap(
        self,
        command: Sequence[str],
        *,
        agent: str,
        workspace: Path,
        profile: SandboxProfile,
        mcp_url: str,
    ) -> list[str]:
        """The sandboxed command line for one CLI invocation."""
        raise NotImplementedError

    def close(self) -> None:
        """Release what :meth:`setup` created; called when the run ends."""


def _require(executable: str, hint: str) -> str:
    found = shutil.which(executable)
    if not found:
        raise SandboxError(f"{executable!r} is not installed or not on PATH. {hint}")
    return found


class BwrapSandbox(Sandbox):
    """bubblewrap: read-only host, private ``/tmp``, a per-agent home, the host's network.

    ``ro_binds`` / ``rw_binds`` expose extra host paths read-only / writable at the same
    path (a data set, a tool outside the CLI's install). The per-agent home lives at
    ``<workspace>/.home`` and is mounted at the user's home path, so the CLI's own
    ``~/...`` paths work and its state persists across turns; the CLI's install and
    login file are mounted back into it read-only.
    """

    def __init__(
        self,
        *,
        ro_binds: Sequence[str] = (),
        rw_binds: Sequence[str] = (),
        private_tmp: bool = True,
        unshare_pid: bool = True,
        executable: str = "bwrap",
    ) -> None:
        self._ro_binds = [str(path) for path in ro_binds]
        self._rw_binds = [str(path) for path in rw_binds]
        self._private_tmp = bool(private_tmp)
        self._unshare_pid = bool(unshare_pid)
        self._executable = str(executable)

    def setup(self, *, agent: str, workspace: Path, profile: SandboxProfile) -> None:
        del agent, profile
        if not sys.platform.startswith("linux"):
            raise SandboxError(
                "sandbox 'bwrap' needs Linux (unprivileged user namespaces); use 'srt' on "
                "macOS or 'docker' anywhere Docker runs."
            )
        _require(self._executable, "Install bubblewrap (apt/dnf install bubblewrap).")
        (workspace / _AGENT_HOME_DIR).mkdir(parents=True, exist_ok=True)

    def wrap(
        self,
        command: Sequence[str],
        *,
        agent: str,
        workspace: Path,
        profile: SandboxProfile,
        mcp_url: str,
    ) -> list[str]:
        del agent, mcp_url
        home = Path.home()
        argv = [self._executable, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
        if self._private_tmp:
            argv += ["--tmpfs", "/tmp"]
        argv += ["--bind", str(workspace / _AGENT_HOME_DIR), str(home)]
        # The host is already visible read-only; only paths hidden by the private home
        # need mounting back.
        for path in sorted({*profile.install_dirs(), *profile.credentials()}):
            if _under(path, home):
                argv += _bind_same("--ro-bind", path, home)
        argv += ["--bind", str(workspace), str(workspace)]
        for raw in self._ro_binds:
            argv += _bind_same("--ro-bind", _expand(raw), home)
        for raw in self._rw_binds:
            argv += _bind_same("--bind", _expand(raw), home)
        argv += ["--chdir", str(workspace), "--die-with-parent"]
        if self._unshare_pid:
            argv.append("--unshare-pid")
        return [*argv, *command]


def _under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _bind_same(flag: str, path: Path, home: Path) -> list[str]:
    """The bwrap arguments that expose ``path`` at the same place inside the sandbox.

    bwrap cannot mount onto a symlink, so a symlinked path (a virtualenv linked from a
    project, say) is bound at its target; when the private home hides the link
    itself, the link is recreated so the original path still works.
    """
    real = path.resolve()
    args = [flag, str(real), str(real)]
    if real != path and _under(path, home):
        args += ["--symlink", str(real), str(path)]
    return args


class SrtSandbox(Sandbox):
    """Anthropic's ``sandbox-runtime`` (``srt``): OS sandbox plus a network allowlist.

    A settings file is written per agent in its workspace: the network allows the
    CLI's model API, the run's MCP tool server (as the IP literal srt requires for
    loopback) and ``allowed_domains``; writes are allowed in the workspace, the CLI's
    state paths and ``allow_write``; ``deny_read`` hides the listed paths.
    """

    def __init__(
        self,
        *,
        allowed_domains: Sequence[str] = (),
        allow_write: Sequence[str] = (),
        deny_read: Sequence[str] = ("~/.ssh", "~/.aws", "~/.gnupg"),
        executable: str = "srt",
    ) -> None:
        self._allowed_domains = [str(domain) for domain in allowed_domains]
        self._allow_write = [str(path) for path in allow_write]
        self._deny_read = [str(path) for path in deny_read]
        self._executable = str(executable)

    def setup(self, *, agent: str, workspace: Path, profile: SandboxProfile) -> None:
        del agent, workspace, profile
        _require(
            self._executable,
            "Install it with `npm install -g @anthropic-ai/sandbox-runtime` (Linux also "
            "needs bubblewrap and socat).",
        )

    def settings(self, *, workspace: Path, profile: SandboxProfile, mcp_url: str) -> dict[str, Any]:
        parts = urlsplit(mcp_url)
        server = f"{parts.hostname}:{parts.port}" if parts.port else str(parts.hostname)
        return {
            "network": {
                "allowedDomains": list(
                    dict.fromkeys([*profile.domains, server, *self._allowed_domains])
                ),
                "deniedDomains": [],
            },
            "filesystem": {
                "denyRead": list(self._deny_read),
                "allowWrite": list(
                    dict.fromkeys(
                        [str(workspace), *profile.state_paths, "/tmp", *self._allow_write]
                    )
                ),
            },
        }

    def wrap(
        self,
        command: Sequence[str],
        *,
        agent: str,
        workspace: Path,
        profile: SandboxProfile,
        mcp_url: str,
    ) -> list[str]:
        del agent
        settings_path = workspace / _SRT_SETTINGS_FILE
        settings_path.write_text(
            json.dumps(
                self.settings(workspace=workspace, profile=profile, mcp_url=mcp_url), indent=2
            ),
            encoding="utf-8",
        )
        return [self._executable, "--settings", str(settings_path), "--", *command]


class DockerSandbox(Sandbox):
    """One long-lived container per agent; each turn is a ``docker exec`` into it.

    ``image`` must have the CLI installed. The agent's workspace is mounted at the same
    path (the CLI runs there), the CLI's login files at their place under ``home`` (the
    container user's home) read-only, plus any extra ``mounts`` (``docker -v`` specs).
    ``env`` names extra variables to pass from the adapter's environment; ``run_args``
    are extra ``docker run`` flags (``--memory 2g``, ``--cpus 1``).
    """

    def __init__(
        self,
        *,
        image: str,
        network: str = "host",
        home: str = "/root",
        mounts: Sequence[str] = (),
        env: Sequence[str] = (),
        run_args: Sequence[str] = (),
        mcp_host: str = "",
        executable: str = "docker",
    ) -> None:
        if not str(image or "").strip():
            raise ValueError("sandbox 'docker' needs an image (params.image).")
        self._image = str(image)
        self._network = str(network or "host")
        self._home = str(home or "/root")
        self._mounts = [str(mount) for mount in mounts]
        self._env = [str(name) for name in env]
        self._run_args = [str(arg) for arg in run_args]
        self._mcp_host = str(mcp_host or "")
        self._executable = str(executable)
        self._containers: dict[str, str] = {}

    @property
    def server_host(self) -> str:  # type: ignore[override]
        return LOOPBACK if self._network == "host" else ANY_HOST

    def mcp_url(self, url: str) -> str:
        if self._network == "host":
            return url
        parts = urlsplit(url)
        host = self._mcp_host or DOCKER_HOST_ALIAS
        netloc = f"{host}:{parts.port}" if parts.port else host
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))

    def container_name(self, agent: str) -> str:
        return f"silisocs-{re.sub(r'[^A-Za-z0-9_.-]+', '_', agent)}-{os.getpid()}"

    def setup(self, *, agent: str, workspace: Path, profile: SandboxProfile) -> None:
        docker = _require(self._executable, "Install Docker (Docker Desktop on macOS/Windows).")
        name = self.container_name(agent)
        argv = [docker, "run", "-d", "--rm", "--name", name, "--network", self._network]
        if self._network != "host" and sys.platform.startswith("linux"):
            argv += ["--add-host", f"{DOCKER_HOST_ALIAS}:host-gateway"]
        argv += ["-v", f"{workspace}:{workspace}"]
        home = Path.home()
        for credential in profile.credentials():
            inside = (
                Path(self._home) / credential.relative_to(home)
                if _under(credential, home)
                else credential
            )
            argv += ["-v", f"{credential}:{inside}:ro"]
        for mount in self._mounts:
            argv += ["-v", mount]
        argv += ["-w", str(workspace), *self._run_args, self._image, "sleep", "infinity"]
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise SandboxError(
                f"docker run failed for agent {agent!r} (exit {proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()[-1000:]}"
            )
        self._containers[agent] = name

    def wrap(
        self,
        command: Sequence[str],
        *,
        agent: str,
        workspace: Path,
        profile: SandboxProfile,
        mcp_url: str,
    ) -> list[str]:
        del mcp_url
        name = self._containers.get(agent)
        if name is None:
            raise SandboxError(f"No container for agent {agent!r}: setup() did not run.")
        argv = [self._executable, "exec", "-i", "-w", str(workspace)]
        for variable in dict.fromkeys([*profile.env, *self._env]):
            argv += ["-e", variable]  # the value comes from the adapter's environment
        return [*argv, name, *command]

    def close(self) -> None:
        names, self._containers = list(self._containers.values()), {}
        if names:
            subprocess.run(
                [self._executable, "rm", "-f", *names], capture_output=True, text=True, check=False
            )


_SANDBOX_BUILT_INS: Mapping[str, type[Sandbox]] = {
    "bwrap": BwrapSandbox,
    "srt": SrtSandbox,
    "docker": DockerSandbox,
}


def sandbox_built_ins() -> tuple[str, ...]:
    return tuple(_SANDBOX_BUILT_INS)


def build_sandbox(
    slot: Mapping[str, Any] | None, *, config_path: str = "params.sandbox"
) -> Sandbox | None:
    """Build the ``sandbox`` slot (``None`` / ``built_in: none`` = no sandbox)."""
    if not slot:
        return None
    built_in, class_path, _ = slot_parts(slot)
    if not class_path and (built_in or "none") == "none":
        return None
    sandbox = build_slot(slot, built_ins=_SANDBOX_BUILT_INS, base=Sandbox, config_path=config_path)
    return sandbox  # type: ignore[no-any-return]
