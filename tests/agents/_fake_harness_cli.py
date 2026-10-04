"""A stand-in for the ``claude`` and ``codex`` CLIs, run as ``python _fake_harness_cli.py <cli> ...``.

It speaks each CLI's real headless contract closely enough to drive the CLI adapters end
to end without a network or an account: it reads the prompt from stdin, connects to the
MCP tool server named in its arguments with the bearer token from the environment, posts
once when it is offered ``create_tweet``, and prints the CLI's own JSON event stream.

Sessions live in ``$FAKE_CLI_DIR/sessions/<id>.json`` (the prompts seen so far), so
resume and fork semantics are observable; every invocation is appended to
``$FAKE_CLI_DIR/calls.jsonl``. ``FAKE_CLI_FAIL=1`` makes the run report an error;
``FAKE_CLI_EXIT=<code>`` makes it exit with that code after printing its usual event
stream (usage included); ``FAKE_CLI_HANG=<path>`` makes it spawn a background child in
its own session, write the child's pid to ``<path>``, and then hang (a timeout test
checks that both are killed).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(os.environ["FAKE_CLI_DIR"])


def _hang(pid_file: str) -> None:
    """Spawn a long-lived child (same session, like a CLI's own helpers) and never return."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    Path(pid_file).write_text(str(child.pid))
    time.sleep(60)


def _sessions() -> Path:
    path = ROOT / "sessions"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _load(session_id: str) -> list[str]:
    path = _sessions() / f"{session_id}.json"
    if not path.exists():
        print(f"No conversation found with session ID: {session_id}", file=sys.stderr)
        sys.exit(1)
    return json.loads(path.read_text())


def _save(session_id: str, history: list[str]) -> None:
    (_sessions() / f"{session_id}.json").write_text(json.dumps(history))


_ISOLATION_ENV = ("CLAUDE_CODE_DISABLE_CLAUDE_MDS", "CLAUDE_CODE_DISABLE_AUTO_MEMORY", "CODEX_HOME")


def _log(row: dict) -> None:
    row["env"] = {key: os.environ[key] for key in _ISOLATION_ENV if key in os.environ}
    row["home"] = str(Path.home())
    if os.environ.get("FAKE_CLI_TRACK_HOME") == "1":
        # Like a real CLI, keep state under the home directory: a sandbox test reads
        # back which home that was and whether it persisted from the previous call.
        marker = Path.home() / ".fake-cli" / "calls"
        row["home_calls_before"] = int(marker.read_text()) if marker.exists() else 0
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(str(row["home_calls_before"] + 1))
    with (ROOT / "calls.jsonl").open("a") as handle:
        handle.write(json.dumps(row) + "\n")


def _rpc(url: str, token: str, method: str, params: dict, request_id: int = 1) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
    request = urllib.request.Request(
        url,
        data=body.encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())["result"]


def _act(url: str, token: str, prompt: str, history: list[str]) -> tuple[list[str], str, list]:
    """Run the 'agent': list tools, maybe post; return (tools, final text, tool steps)."""
    _rpc(url, token, "initialize", {"protocolVersion": "2025-06-18"})
    tools = [tool["name"] for tool in _rpc(url, token, "tools/list", {})["tools"]]
    steps = []
    if "create_tweet" in tools:
        status = f"post #{len(history)} after {len(history)} earlier turns"
        result = _rpc(
            url, token, "tools/call", {"name": "create_tweet", "arguments": {"status": status}}
        )
        steps.append(("create_tweet", {"status": status}, result))
    options = re.search(r"Answer with exactly one of: (.+)", prompt)
    final = options.group(1).split(", ")[0] if options else f"turn done; history={len(history)}"
    return tools, final, steps


def claude(argv: list[str], prompt: str) -> None:
    resume = argv[argv.index("--resume") + 1] if "--resume" in argv else ""
    fork = "--fork-session" in argv
    config = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["silisocs"]
    # The real CLI expands ${VAR} in an MCP header from its environment; so does this one.
    header = re.fullmatch(r"Bearer \$\{(\w+)\}", config["headers"]["Authorization"])
    if header is None:
        raise SystemExit("the MCP header must read the token from the environment")
    token_env = header.group(1)
    history = _load(resume) if resume else []
    session = str(uuid.uuid4()) if fork or not resume else resume
    tools, final, steps = _act(config["url"], os.environ[token_env], prompt, history)
    _save(session, [*history, prompt])
    _log(
        {
            "cli": "claude",
            "argv": argv,
            "resume": resume,
            "fork": fork,
            "session": session,
            "tools": tools,
        }
    )
    events: list[dict[str, Any]] = [
        {
            "type": "system",
            "subtype": "init",
            "session_id": session,
            "mcp_servers": [{"name": "silisocs", "status": "connected"}],
        }
    ]
    for name, arguments, result in steps:
        events.append(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": f"mcp__silisocs__{name}", "input": arguments}
                    ]
                },
            }
        )
        events.append(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "content": result["content"],
                            "is_error": result["isError"],
                        }
                    ]
                },
            }
        )
    events.append({"type": "assistant", "message": {"content": [{"type": "text", "text": final}]}})
    failed = os.environ.get("FAKE_CLI_FAIL") == "1"
    events.append(
        {
            "type": "result",
            "session_id": session,
            "is_error": failed,
            "result": "API Error: overloaded" if failed else final,
            "num_turns": 2,
            "total_cost_usd": 0.01,
            "modelUsage": {
                "fake-model": {
                    "inputTokens": 10,
                    "outputTokens": 5,
                    "cacheReadInputTokens": 3,
                    "cacheCreationInputTokens": 2,
                }
            },
        }
    )
    print("\n".join(json.dumps(event) for event in events))


def _config(argv: list[str], key: str) -> str:
    for index, arg in enumerate(argv):
        if arg == "-c" and argv[index + 1].startswith(f"{key}="):
            return json.loads(argv[index + 1].split("=", 1)[1])
    raise SystemExit(f"missing -c {key}")


def codex(argv: list[str], prompt: str) -> None:
    resume = argv[-2] if argv[1] == "resume" else ""
    url = _config(argv, "mcp_servers.silisocs.url")
    token = os.environ[_config(argv, "mcp_servers.silisocs.bearer_token_env_var")]
    history = _load(resume) if resume else []
    session = resume or str(uuid.uuid4())
    tools, final, steps = _act(url, token, prompt, history)
    _save(session, [*history, prompt])
    _log({"cli": "codex", "argv": argv, "resume": resume, "session": session, "tools": tools})
    events: list[dict[str, Any]] = [
        {"type": "thread.started", "thread_id": session},
        {"type": "turn.started"},
    ]
    for name, arguments, result in steps:
        events.append(
            {
                "type": "item.completed",
                "item": {
                    "type": "mcp_tool_call",
                    "server": "silisocs",
                    "tool": name,
                    "arguments": arguments,
                    "status": "completed",
                    "error": None,
                    "result": result,
                },
            }
        )
    events.append({"type": "item.completed", "item": {"type": "agent_message", "text": final}})
    if os.environ.get("FAKE_CLI_FAIL") == "1":
        events.append({"type": "turn.failed", "error": {"message": "usage limit reached"}})
    else:
        events.append(
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 12, "cached_input_tokens": 4, "output_tokens": 6},
            }
        )
    print("\n".join(json.dumps(event) for event in events))


def codex_app_server() -> None:
    for line in sys.stdin:
        message = json.loads(line)
        if message.get("method") == "initialize":
            print(json.dumps({"id": message["id"], "result": {"userAgent": "fake"}}), flush=True)
        elif message.get("method") == "thread/fork":
            source = message["params"]["threadId"]
            forked = str(uuid.uuid4())
            _save(forked, _load(source))
            _log({"cli": "codex", "argv": ["app-server"], "fork_of": source, "session": forked})
            print(json.dumps({"method": "thread/started", "params": {}}), flush=True)
            print(
                json.dumps({"id": message["id"], "result": {"thread": {"id": forked}}}), flush=True
            )


if __name__ == "__main__":
    cli, args = sys.argv[1], sys.argv[2:]
    if os.environ.get("FAKE_CLI_HANG"):
        _hang(os.environ["FAKE_CLI_HANG"])
    if cli == "codex" and args[:1] == ["app-server"]:
        codex_app_server()
    else:
        (claude if cli == "claude" else codex)(args, sys.stdin.read())
        sys.stdout.flush()
        sys.exit(int(os.environ.get("FAKE_CLI_EXIT") or 0))
