"""The MCP tool server: an out-of-process harness acts through its Tool Bridge.

A harness that runs in another process (a coding-agent CLI, OpenClaw) cannot call the
runner's in-memory backends, so it consumes them as MCP tools. :class:`McpToolServer`
is a loopback MCP server (the "streamable HTTP" transport, answering every request with
one JSON body) hosted inside the runner. Each agent authenticates with its own random
bearer token, which selects the agent; every ``tools/list`` and ``tools/call`` is routed
to the :class:`ToolSurface` bound for that agent's in-flight turn (its adapter binds it
in the server's :class:`SurfaceRegistry` around the turn). Outside a turn an agent sees
no tools and every call is refused, so probes and other one-shot questions cannot act.

:class:`McpTools` is the transport-free JSON-RPC core (``initialize`` / ``tools/list`` /
``tools/call``), unit-testable in-process.
"""

from __future__ import annotations

import json
import secrets
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from silisocs.agents.harness.bridge import SurfaceRegistry

# Newest first: ``initialize`` echoes the client's version when we speak it, else the
# newest. Every version shares the tools/list and tools/call shapes served here.
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MCP_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
# The environment variable an adapter hands its bearer token to the harness in, so the
# token never appears on a command line (visible to every local user).
MCP_TOKEN_ENV = "SILISOCS_MCP_TOKEN"
MCP_SERVER_NAME = "silisocs"

_MAX_BODY_BYTES = 8 * 1024 * 1024
_SOCKET_TIMEOUT_S = 30.0


def _to_mcp_tool(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Convert one OpenAI-style tool schema to the MCP ``tools/list`` shape."""
    function = (schema or {}).get("function") or {}
    return {
        "name": str(function.get("name") or ""),
        "description": str(function.get("description") or ""),
        "inputSchema": function.get("parameters")
        or {"type": "object", "properties": {}, "required": []},
    }


class McpTools:
    """Transport-free MCP tool server routing calls to per-agent ToolSurfaces."""

    def __init__(self, registry: SurfaceRegistry, *, server_name: str = MCP_SERVER_NAME) -> None:
        self._registry = registry
        self._server_name = server_name

    def list_tools(self, agent_name: str) -> list[dict[str, Any]]:
        surface = self._registry.get(agent_name)
        if surface is None:
            return []
        return [_to_mcp_tool(schema) for schema in surface.schemas()]

    def call_tool(self, agent_name: str, name: str, arguments: Any) -> tuple[str, bool]:
        """Execute one tool; return (text_result, is_error).

        Routed through :meth:`SurfaceRegistry.execute`, so a call outside the agent's
        turn or with non-object arguments is counted as a harness tool failure.
        """
        call = self._registry.execute(agent_name, str(name), arguments)
        return (call.result, not call.ok)

    def handle_rpc(self, request: Mapping[str, Any], *, agent_name: str) -> dict[str, Any]:
        """Handle one JSON-RPC request (``initialize`` / ``tools/list`` / ``tools/call``)."""
        method = str(request.get("method") or "")
        request_id = request.get("id")
        params = request.get("params") or {}
        if not isinstance(params, Mapping):
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": "params must be an object."},
            }
        result = self._dispatch(method, params, agent_name=agent_name)
        if result is None:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _dispatch(
        self, method: str, params: Mapping[str, Any], *, agent_name: str
    ) -> dict[str, Any] | None:
        if method == "initialize":
            requested = str(params.get("protocolVersion") or "")
            version = (
                requested if requested in SUPPORTED_PROTOCOL_VERSIONS else MCP_PROTOCOL_VERSION
            )
            return {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": self._server_name, "version": "1"},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self.list_tools(agent_name)}
        if method == "tools/call":
            text, is_error = self.call_tool(
                agent_name, str(params.get("name") or ""), params.get("arguments")
            )
            return {"content": [{"type": "text", "text": text}], "isError": is_error}
        return None


class McpToolServer:
    """Loopback MCP server (streamable HTTP) for the run's out-of-process harnesses.

    The runtime starts one per run when an agent's adapter takes a process binding, and
    stops it at teardown. ``registry`` is the one :class:`SurfaceRegistry` the adapters
    bind their turns in; :meth:`register_agent` returns the agent's bearer token.
    """

    def __init__(self, *, host: str = "127.0.0.1", registry: SurfaceRegistry | None = None):
        self._host = host
        self.registry = registry or SurfaceRegistry()
        self._tools = McpTools(self.registry)
        self._tokens: dict[str, str] = {}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def register_agent(self, agent_name: str) -> str:
        """Return a fresh random bearer token that acts as ``agent_name``."""
        token = f"silisocs-mcp-{secrets.token_urlsafe(32)}"
        with self._lock:
            self._tokens[token] = str(agent_name)
        return token

    def agent_for_token(self, token: str) -> str | None:
        with self._lock:
            return self._tokens.get(str(token or "").strip())

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("McpToolServer is not started.")
        host, port = self._server.server_address[:2]
        # Bound on every interface (a container sandbox): host-side clients use loopback.
        if str(host) in ("0.0.0.0", "", "::"):
            host = "127.0.0.1"
        return f"http://{host!s}:{int(port)}/mcp"

    def start(self) -> None:
        if self._server is not None:
            return
        server = self

        class _Handler(_McpRequestHandler):
            _server_ref = server

        self._server = _McpHttpServer((self._host, 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="harness-mcp-server", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        server, thread = self._server, self._thread
        self._server, self._thread = None, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)

    def __enter__(self) -> McpToolServer:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def handle_messages(self, agent_name: str, payload: Any) -> Any:
        """Answer one POSTed JSON-RPC message or batch; ``None`` when nothing needs a reply.

        Notifications and client responses (messages without both ``method`` and
        ``id``) are accepted silently, as the transport requires.
        """
        messages = payload if isinstance(payload, list) else [payload]
        replies = [
            self._tools.handle_rpc(message, agent_name=agent_name)
            for message in messages
            if isinstance(message, Mapping) and "method" in message and "id" in message
        ]
        if not replies:
            return None
        return replies if isinstance(payload, list) else replies[0]


class _McpHttpServer(ThreadingHTTPServer):
    daemon_threads = True


class _McpRequestHandler(BaseHTTPRequestHandler):
    _server_ref: McpToolServer
    timeout = _SOCKET_TIMEOUT_S

    def log_message(self, *args: Any) -> None:  # silence the default stderr access log
        del args

    def _send(self, status: int, payload: Any = None) -> None:
        data = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _error(self, status: int, message: str) -> None:
        self._send(
            status, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": message}}
        )

    def do_GET(self) -> None:
        # No server-initiated stream: the transport lets a server refuse it with 405.
        self.send_response(405)
        self.send_header("Allow", "POST")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:
        if self.path.split("?", 1)[0].rstrip("/") != "/mcp":
            self._error(404, "Not found.")
            return
        auth = self.headers.get("Authorization", "") or ""
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        agent_name = self._server_ref.agent_for_token(token)
        if agent_name is None:
            self._error(401, "Unknown silisocs MCP token.")
            return
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        if not 0 <= length <= _MAX_BODY_BYTES:
            self._error(
                413 if length > _MAX_BODY_BYTES else 411, "A bounded Content-Length is required."
            )
            return
        try:
            payload = json.loads(self.rfile.read(length) or b"null")
        except json.JSONDecodeError:
            self._send(
                400,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error."},
                },
            )
            return
        reply = self._server_ref.handle_messages(agent_name, payload)
        if reply is None:
            self._send(202)
        else:
            self._send(200, reply)
