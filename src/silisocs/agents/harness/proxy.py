"""The Model Proxy: one telemetry plane for harness and native model calls.

Real harnesses (Hermes, OpenClaw) talk OpenAI-compatible HTTP to a ``base_url`` we
control. :class:`HarnessModelProxy` is a loopback HTTP server that forwards each
``/v1/chat/completions`` request body to the upstream provider unchanged except for
streaming (the harness's own messages/tools/params, which terminating into our
``sample_*`` API would distort) while observing everything: the provider's ``usage``
block flows into the SAME ``llm_usage`` counters/by-phase buckets/pricing as native
agents (via a duck-typed :class:`UsageAccumulator` the run summary picks up
automatically), and every call is logged to ``prompts_and_responses.jsonl`` with agent
and phase (not episode: the proxy sits outside the engine's per-turn context).

Attribution rides a per-agent routing token (the harness-side "api_key", random and
unguessable): the token maps to an :class:`Upstream` (agent name + real endpoint/key, or
a ``scripted`` upstream for deterministic no-key tests). Real provider keys live only
here — harness configs and workspaces hold routing tokens, never real credentials.

Scope: the OpenAI chat-completions protocol. Upstream calls are always non-streaming so
the single JSON response carries ``usage``; a client that asked to stream gets that
response replayed as a server-sent-event stream.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx

_LOGGER = logging.getLogger(__name__)
_SOCKET_TIMEOUT_S = 30.0  # per client socket read/write
_MAX_BODY_BYTES = 32 * 1024 * 1024
_STOP_GRACE_S = 60.0  # how long stop() waits for in-flight calls

_USAGE_TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")
_USAGE_PHASES = ("probe", "action", "other")


def _new_usage_bucket() -> dict[str, int]:
    return dict.fromkeys((*_USAGE_TOKEN_FIELDS, "calls_with_usage", "calls_without_usage"), 0)


class UsageAccumulator:
    """A duck-typed language-model stand-in that only accounts token usage/retries.

    It exposes the same ``get_usage_counters(phase)`` / ``get_retry_counters(phase)`` /
    ``_model_name`` surface the run-level ``collect_usage_summary`` reads off native
    models, so adding an accumulator to the run's ``models`` collection folds harness
    usage into the unified ``llm_usage`` with zero changes to the summary code.
    """

    def __init__(self, model_name: str) -> None:
        self._model_name = str(model_name)
        self._lock = threading.Lock()
        self._usage_totals = _new_usage_bucket()
        self._phase_usage = {phase: _new_usage_bucket() for phase in _USAGE_PHASES}
        self._calls_total = 0
        self._failed_calls_total = 0
        self._retries_total = 0
        self._phase_counters = {
            phase: {"calls": 0, "failed": 0, "retries": 0} for phase in _USAGE_PHASES
        }

    @staticmethod
    def _norm_phase(phase: str) -> str:
        normalized = str(phase or "other").strip().lower()
        return normalized if normalized in _USAGE_PHASES else "other"

    def record_usage(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        *,
        total_tokens: int | None = None,
        phase: str = "other",
    ) -> None:
        phase = self._norm_phase(phase)
        prompt_tokens = int(prompt_tokens or 0)
        completion_tokens = int(completion_tokens or 0)
        total = int(total_tokens) if total_tokens else prompt_tokens + completion_tokens
        with self._lock:
            for bucket in (self._usage_totals, self._phase_usage[phase]):
                bucket["prompt_tokens"] += prompt_tokens
                bucket["completion_tokens"] += completion_tokens
                bucket["total_tokens"] += total
                bucket["calls_with_usage"] += 1

    def record_call_without_usage(self, *, phase: str = "other") -> None:
        phase = self._norm_phase(phase)
        with self._lock:
            for bucket in (self._usage_totals, self._phase_usage[phase]):
                bucket["calls_without_usage"] += 1

    def record_retry(self, retries: int, *, success: bool, phase: str = "other") -> None:
        phase = self._norm_phase(phase)
        with self._lock:
            self._calls_total += 1
            self._retries_total += int(retries or 0)
            counters = self._phase_counters[phase]
            counters["calls"] += 1
            counters["retries"] += int(retries or 0)
            if not success:
                self._failed_calls_total += 1
                counters["failed"] += 1

    def get_usage_counters(self, phase: str = "all") -> dict[str, int]:
        normalized = str(phase).strip().lower()
        with self._lock:
            return dict(self._phase_usage.get(normalized, self._usage_totals))

    def get_retry_counters(self, phase: str = "all") -> dict[str, int]:
        normalized = str(phase).strip().lower()
        with self._lock:
            if normalized in self._phase_counters:
                return dict(self._phase_counters[normalized])
            return {
                "calls": self._calls_total,
                "failed": self._failed_calls_total,
                "retries": self._retries_total,
            }


@dataclass
class Upstream:
    """Resolved routing target for one agent's harness model calls.

    ``kind='http'`` forwards to ``base_url`` with ``api_key``; ``kind='scripted'``
    returns ``scripted_content`` locally (deterministic, no network, no key). ``phase``
    tags the recorded usage bucket (probe/action/other); the owning ``HarnessAgent``
    switches it around harness-answered probes. ``accumulator`` receives the
    usage; agents on the same effective model share one accumulator (native-parity
    dedup).
    """

    agent_name: str
    accumulator: UsageAccumulator
    kind: str = "scripted"
    base_url: str = ""
    api_key: str = ""
    model_label: str = "harness-model"
    phase: str = "action"
    scripted_content: str = "Scripted proxy response."
    scripted_usage: tuple[int, int] = (8, 4)


class HarnessModelProxy:
    """Loopback OpenAI-compatible proxy that unifies harness model telemetry."""

    def __init__(self, *, prompt_logger: Any = None, host: str = "127.0.0.1") -> None:
        self._host = host
        self._prompt_logger = prompt_logger
        self._tokens: dict[str, Upstream] = {}
        self._accumulators: dict[str, UsageAccumulator] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()
        self._inflight = 0
        self._idle = threading.Condition()

    # ------------------------------------------------------------------ #
    # Registration
    # ------------------------------------------------------------------ #

    def accumulator_for(self, model_label: str) -> UsageAccumulator:
        """Return (creating if needed) the shared accumulator for a model label."""
        with self._lock:
            acc = self._accumulators.get(model_label)
            if acc is None:
                acc = UsageAccumulator(model_label)
                self._accumulators[model_label] = acc
            return acc

    def register_agent(
        self,
        agent_name: str,
        *,
        kind: str = "scripted",
        base_url: str = "",
        api_key: str = "",
        model_label: str = "harness-model",
        phase: str = "action",
        scripted_content: str = "Scripted proxy response.",
    ) -> str:
        """Register an agent's upstream and return its routing token (its api_key).

        The token is random: the loopback port is reachable by every local user (a
        shared HPC node), and a token is what spends the real provider key.
        """
        accumulator = self.accumulator_for(model_label)
        token = f"silisocs-harness-{secrets.token_urlsafe(32)}"
        with self._lock:
            self._tokens[token] = Upstream(
                agent_name=agent_name,
                accumulator=accumulator,
                kind=kind,
                base_url=base_url,
                api_key=api_key,
                model_label=model_label,
                phase=phase,
                scripted_content=scripted_content,
            )
        return token

    def usage_models(self) -> list[UsageAccumulator]:
        """The accumulators to add to the run's ``models`` collection for summary."""
        with self._lock:
            return list(self._accumulators.values())

    def upstream_for_token(self, token: str) -> Upstream | None:
        with self._lock:
            return self._tokens.get(str(token or "").strip())

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("HarnessModelProxy is not started.")
        address = self._server.server_address
        return f"http://{address[0]!s}:{int(address[1])}/v1"

    def start(self) -> None:
        if self._server is not None:
            return
        proxy = self

        class _Handler(_ProxyRequestHandler):
            _proxy = proxy

        # One pooled client for every forwarded call (keep-alive, no per-call TLS setup).
        self._client = httpx.Client(timeout=httpx.Timeout(180.0, connect=30.0))
        self._server = _ProxyServer((self._host, 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="harness-model-proxy", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop serving, then wait (bounded) for in-flight calls so their usage is
        recorded before the run summarizes it.
        """
        server, thread, client = self._server, self._thread, self._client
        self._server, self._thread, self._client = None, None, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)
        with self._idle:
            if not self._idle.wait_for(lambda: self._inflight == 0, timeout=_STOP_GRACE_S):
                _LOGGER.warning(
                    "Model Proxy stopped with %d call(s) still in flight; their usage is "
                    "not in llm_usage.",
                    self._inflight,
                )
        if client is not None:
            client.close()

    @contextmanager
    def _tracked(self) -> Iterator[None]:
        with self._idle:
            self._inflight += 1
        try:
            yield
        finally:
            with self._idle:
                self._inflight -= 1
                self._idle.notify_all()

    def __enter__(self) -> HarnessModelProxy:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # ------------------------------------------------------------------ #
    # Request handling (called by the HTTP handler)
    # ------------------------------------------------------------------ #

    def handle_chat_completion(
        self, upstream: Upstream, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        """Forward (or script) one chat-completion; record usage; return (status, json)."""
        if upstream.kind == "scripted":
            status, response = self._scripted_response(upstream, body)
        else:
            status, response = self._forward(upstream, body)

        self._record(upstream, body, status, response)
        return status, response

    def _scripted_response(
        self, upstream: Upstream, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        prompt_tokens, completion_tokens = upstream.scripted_usage
        response = {
            "id": "chatcmpl-scripted",
            "object": "chat.completion",
            "model": str(body.get("model") or upstream.model_label),
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": upstream.scripted_content},
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }
        return 200, response

    def _forward(self, upstream: Upstream, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if self._client is None:
            raise RuntimeError("HarnessModelProxy is not started.")
        url = upstream.base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if upstream.api_key:
            headers["Authorization"] = f"Bearer {upstream.api_key}"
        # Always non-streaming upstream so usage is in the single JSON response;
        # ``stream_options`` is only legal alongside ``stream: true``.
        forwarded = {key: value for key, value in body.items() if key != "stream_options"}
        forwarded["stream"] = False
        try:
            resp = self._client.post(url, json=forwarded, headers=headers)
        except httpx.HTTPError as exc:  # network/timeout — an OpenAI-shaped error
            return 502, _error(f"Upstream request failed: {exc}")
        try:
            payload = resp.json()
        except ValueError:
            return resp.status_code, _error(
                f"Upstream returned a non-JSON body (HTTP {resp.status_code}): {resp.text[:200]}"
            )
        if not isinstance(payload, dict):
            return resp.status_code, _error("Upstream returned JSON that is not an object.")
        return resp.status_code, payload

    def _record(
        self,
        upstream: Upstream,
        body: dict[str, Any],
        status: int,
        response: dict[str, Any],
    ) -> None:
        usage = response.get("usage") if isinstance(response, dict) else None
        success = 200 <= status < 300
        if isinstance(usage, dict):
            upstream.accumulator.record_usage(
                int(usage.get("prompt_tokens", 0) or 0),
                int(usage.get("completion_tokens", 0) or 0),
                total_tokens=int(usage.get("total_tokens", 0) or 0) or None,
                phase=upstream.phase,
            )
        else:
            upstream.accumulator.record_call_without_usage(phase=upstream.phase)
        upstream.accumulator.record_retry(0, success=success, phase=upstream.phase)
        self._log_prompt(upstream, body, response)

    def _log_prompt(
        self, upstream: Upstream, body: dict[str, Any], response: dict[str, Any]
    ) -> None:
        log = getattr(self._prompt_logger, "log", None)
        if not callable(log):
            return
        messages = body.get("messages") if isinstance(body, dict) else None
        prompt_text = ""
        if isinstance(messages, list) and messages:
            prompt_text = str((messages[-1] or {}).get("content", "") or "")
        output_text = ""
        choices = response.get("choices") if isinstance(response, dict) else None
        if isinstance(choices, list) and choices:
            output_text = str(((choices[0] or {}).get("message") or {}).get("content", "") or "")
        usage = response.get("usage") if isinstance(response, dict) else None
        row: dict[str, Any] = {
            "prompt": prompt_text,
            "output": output_text,
            "agent_name": upstream.agent_name,
            "phase": upstream.phase,
            "source": "harness_proxy",
            "model": upstream.model_label,
        }
        if isinstance(usage, dict):
            row["prompt_tokens"] = int(usage.get("prompt_tokens", 0) or 0)
            row["completion_tokens"] = int(usage.get("completion_tokens", 0) or 0)
        log(row)


def _error(message: str, kind: str = "proxy") -> dict[str, Any]:
    return {"error": {"message": message, "type": kind}}


def _sse_chunks(response: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Replay one ``chat.completion`` as the ``chat.completion.chunk`` stream a
    streaming client expects: a content/tool-call delta and a finish chunk per choice,
    then a usage chunk (as ``stream_options.include_usage`` would produce).
    """
    base = {key: response[key] for key in ("id", "created", "model") if key in response}
    base["object"] = "chat.completion.chunk"
    for choice in response.get("choices") or []:
        index = choice.get("index", 0)
        delta = {k: v for k, v in (choice.get("message") or {}).items() if v is not None}
        if "tool_calls" in delta:
            delta["tool_calls"] = [
                {"index": i, **call} for i, call in enumerate(delta["tool_calls"])
            ]
        yield {**base, "choices": [{"index": index, "delta": delta, "finish_reason": None}]}
        finish = choice.get("finish_reason")
        yield {**base, "choices": [{"index": index, "delta": {}, "finish_reason": finish}]}
    if isinstance(response.get("usage"), dict):
        yield {**base, "choices": [], "usage": response["usage"]}


class _ProxyServer(ThreadingHTTPServer):
    # Daemon request threads: shutdown never blocks on a client; ``stop`` waits for
    # in-flight calls itself, with a bound.
    daemon_threads = True


class _ProxyRequestHandler(BaseHTTPRequestHandler):
    """Minimal OpenAI-compatible request handler bound to a :class:`HarnessModelProxy`."""

    _proxy: HarnessModelProxy
    timeout = _SOCKET_TIMEOUT_S  # a stalled client cannot hold a handler thread forever

    def log_message(self, *args: Any) -> None:  # silence default stderr access log
        del args

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_sse(self, response: dict[str, Any]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()  # HTTP/1.0: closing the connection ends the stream
        for chunk in _sse_chunks(response):
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def _token(self) -> str:
        auth = self.headers.get("Authorization", "") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return auth.strip()

    def do_GET(self) -> None:
        if self.path.rstrip("/").endswith("/models"):
            self._send_json(200, {"object": "list", "data": [{"id": "harness-model"}]})
            return
        self._send_json(404, _error("Not found"))

    def do_POST(self) -> None:
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._send_json(404, _error("Not found"))
            return
        # Authenticate before reading anything, and read only a declared, bounded body.
        upstream = self._proxy.upstream_for_token(self._token())
        if upstream is None:
            self._send_json(401, _error("Unknown harness routing token.", "auth"))
            return
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self._send_json(411, _error("Content-Length is required."))
            return
        try:
            length = int(raw_length)
        except ValueError:
            length = -1
        if length < 0:
            self._send_json(400, _error("Invalid Content-Length."))
            return
        if length > _MAX_BODY_BYTES:
            self._send_json(413, _error(f"Request body exceeds {_MAX_BODY_BYTES} bytes."))
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            body = None
        if not isinstance(body, dict):
            self._send_json(400, _error("Request body must be a JSON object."))
            return
        with self._proxy._tracked():
            status, payload = self._proxy.handle_chat_completion(upstream, body)
            if body.get("stream") and status == 200:
                self._send_sse(payload)
            else:
                self._send_json(status, payload)
