# mypy: disable-error-code="arg-type, union-attr, index"
"""Regression tests for harness agents: Tool Bridge commit accounting and flow
filtering, one-shot routing (probes / seed posts never run a harness turn), strict probe
answer parsing, bounded observation buffers, and Model Proxy hardening.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from silisocs.agents.harness.base import HarnessAgent
from silisocs.agents.harness.bridge import HARNESS_TOOL_FAILURES_COUNTER, ToolSurface
from silisocs.agents.harness.fake import FakeHarnessAgent
from silisocs.agents.harness.proxy import HarnessModelProxy
from silisocs.agents.harness.runtime import setup_harness_proxy
from silisocs.environments.backends.twitter_like.app import TwitterLikeApp
from silisocs.environments.gm.game_master import ComponentGameMaster
from silisocs.runtime.language_models import ScriptedLanguageModel
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from silisocs.runtime.types import ActionSpec, OutputType
from tests._game_master import bridge_over, game_master_over, recorded


@pytest.fixture
def twitter(tmp_path: Any) -> Any:
    app = recorded(TwitterLikeApp(db_path=str(tmp_path / "tw.db")))
    app.setup_social_state(agent_names=["Alice", "Bob"], following_graph={})
    yield app
    app.shutdown()


@pytest.fixture(autouse=True)
def _reset_metrics() -> Any:
    SimMetricsCollector.reset()
    yield
    SimMetricsCollector.reset()


def _turn_spec(surface: ToolSurface) -> ActionSpec:
    return ActionSpec(
        prompt="Act.", output_type=OutputType.TEXT, extra_args={"tool_surface": surface}
    )


# --------------------------------------------------------------------------- #
# Tool Bridge
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("name", "arguments", "error"),
    [
        ("no_such_action", {}, "unknown-action"),
        ("create_tweet", {}, "bad-arguments"),  # missing required argument
        ("create_tweet", {"status": "x", "bogus": 1}, "bad-arguments"),  # unexpected one
    ],
)
def test_malformed_calls_are_refused_and_counted(
    twitter: Any, name: str, arguments: dict, error: str
) -> None:
    surface = bridge_over(twitter, "Alice")
    call = surface.execute(name, arguments)
    assert (call.ok, call.error) == (False, error)
    assert SimMetricsCollector.get().counter(HARNESS_TOOL_FAILURES_COUNTER) == 1


def test_declined_well_formed_call_is_not_a_failure(twitter: Any) -> None:
    # A no-op the backend declines (here: no such post) is recorded, not counted: a
    # healthy harness run must not be flagged degraded for it.
    surface = bridge_over(twitter, "Alice")
    call = surface.execute("like_tweet", {"post_id": "99999"})
    assert (call.ok, call.error) == (False, "not-committed")
    assert SimMetricsCollector.get().counter(HARNESS_TOOL_FAILURES_COUNTER) == 0


def test_turn_payload_counts_only_committed_calls(twitter: Any) -> None:
    agent = FakeHarnessAgent(
        ScriptedLanguageModel(),
        name="Alice",
        script=[
            {"name": "create_tweet", "arguments": {"status": "ok"}},
            {"name": "no_such_action", "arguments": {}},
        ],
    )
    out = agent.act(_turn_spec(bridge_over(twitter, "Alice")))
    turn = out.structured["harness_turn"]
    assert (turn["tool_calls"], turn["failures"]) == (2, 1)


def test_flow_filter_hides_and_refuses_actions(twitter: Any) -> None:
    gm = game_master_over(twitter)
    surface = ToolSurface(
        backend=twitter,
        agent_name="Alice",
        dispatch=lambda name, arguments: gm.execute_tool_call("Alice", name, arguments),
        action_allowed=lambda agent, action: action != "like_tweet",
    )
    assert "like_tweet" not in surface.tool_names()
    assert "create_tweet" in surface.tool_names()
    call = surface.execute("like_tweet", {"post_id": "1"})
    assert (call.ok, call.error) == (False, "flow-filtered")


def test_game_master_binds_the_resolve_filter_into_the_surface(twitter: Any) -> None:
    agent = FakeHarnessAgent(ScriptedLanguageModel(), name="Alice")
    gm = ComponentGameMaster(
        name="g",
        backend=twitter,
        backend_type="twitter_like",
        agents=[agent],
        components={
            "initialize": {"built_in": "none"},
            "resolve": {
                "built_in": "tool_calling",
                "params": {
                    "flow_action_filters": {"default": {"enabled_actions": ["create_tweet"]}}
                },
            },
        },
    )
    surface = gm.action_prompt("Alice").extra_args["tool_surface"]
    # FINISHED is never filtered, so a restricted flow can always end its turn.
    assert surface.tool_names() == ["create_tweet", "FINISHED"]


# --------------------------------------------------------------------------- #
# One-shot routing and probe parsing
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("tag", ["probe", "seed_post", "routing"])
def test_one_shot_text_never_runs_a_harness_turn(tag: str) -> None:
    agent = FakeHarnessAgent(ScriptedLanguageModel(text_response="model answer"), name="A")
    agent.observe("timeline: Bob posted X")
    out = agent.act(ActionSpec(prompt="What do you think?", output_type=OutputType.TEXT, tag=tag))
    assert out.text == "model answer"
    assert agent.adapter.snapshot()["turns"] == 0
    assert agent.get_state()["observations"] == ["timeline: Bob posted X"]  # not drained


def test_any_spec_without_a_tool_bridge_is_one_shot() -> None:
    # e.g. a custom router or probe with its own tag: answered, never a turn.
    agent = FakeHarnessAgent(ScriptedLanguageModel(text_response="answer"), name="A")
    out = agent.act(ActionSpec(prompt="Pick a lane.", output_type=OutputType.TEXT, tag="custom"))
    assert out.text == "answer"
    assert agent.adapter.snapshot()["turns"] == 0


def _harness_probe(answer: str) -> HarnessAgent:
    class _Adapter:
        def run_turn(self, request: Any) -> str:
            return ""

        def run_probe(self, request: Any) -> str:
            return answer

    return HarnessAgent(ScriptedLanguageModel(), name="A", adapter=_Adapter(), probe_mode="harness")


def test_choice_probe_matches_whole_words() -> None:
    spec = ActionSpec(prompt="q", output_type=OutputType.CHOICE, options=("Agree", "Disagree"))
    assert _harness_probe("I strongly disagree.").act(spec).choice == "Disagree"
    assert _harness_probe("agree").act(spec).choice == "Agree"


@pytest.mark.parametrize(
    ("output_type", "options", "answer"),
    [
        (OutputType.CHOICE, ("Agree", "Disagree"), "no idea"),
        (OutputType.CHOICE, ("Agree", "Disagree"), "I agree, I disagree"),
        (OutputType.FLOAT, (), "no idea at all"),
        (OutputType.STRUCTURED, (), "[1, 2]"),
    ],
)
def test_unparseable_probe_answers_raise(output_type: Any, options: tuple, answer: str) -> None:
    spec = ActionSpec(prompt="q", output_type=output_type, options=options)
    with pytest.raises(ValueError):
        _harness_probe(answer).act(spec)


def test_observation_buffer_is_bounded() -> None:
    agent = FakeHarnessAgent(ScriptedLanguageModel(), name="A", observation_history=3)
    for idx in range(10):
        agent.observe(f"obs {idx}")
    assert agent.get_state()["observations"] == ["obs 7", "obs 8", "obs 9"]


class _FailOnceAdapter:
    """Raises on its first turn, then records every request it serves."""

    def __init__(self) -> None:
        self.failures_left = 1
        self.requests: list[Any] = []

    def run_turn(self, request: Any) -> str:
        if self.failures_left:
            self.failures_left -= 1
            raise RuntimeError("harness crashed mid-turn")
        self.requests.append(request)
        return "done"


def test_a_failed_turn_keeps_its_observations_for_the_next_one(twitter: Any) -> None:
    adapter = _FailOnceAdapter()
    agent = HarnessAgent(ScriptedLanguageModel(), name="Alice", adapter=adapter)
    agent.observe("Bob posted X")
    agent.observe("Carol replied Y")
    with pytest.raises(RuntimeError, match="crashed"):
        agent.act(_turn_spec(bridge_over(twitter, "Alice")))
    # The turn consumed nothing: both observations are still buffered, in order...
    assert agent.get_state()["observations"] == ["Bob posted X", "Carol replied Y"]
    # ...and an observation arriving before the retry lands after them.
    agent.observe("Dan liked Z")
    out = agent.act(_turn_spec(bridge_over(twitter, "Alice")))
    assert out.text == "done"
    (request,) = adapter.requests
    assert request.observations == "Bob posted X\nCarol replied Y\nDan liked Z"
    assert agent.get_state()["observations"] == []  # the successful turn drained them


def test_a_failed_async_turn_keeps_its_observations_too(twitter: Any) -> None:
    adapter = _FailOnceAdapter()
    agent = HarnessAgent(ScriptedLanguageModel(), name="Alice", adapter=adapter)
    agent.observe("Bob posted X")
    agent.observe("Carol replied Y")
    spec = _turn_spec(bridge_over(twitter, "Alice"))
    with pytest.raises(RuntimeError, match="crashed"):
        asyncio.run(agent.act_async(spec))
    assert agent.get_state()["observations"] == ["Bob posted X", "Carol replied Y"]
    out = asyncio.run(agent.act_async(spec))
    assert out.text == "done"
    (request,) = adapter.requests
    assert request.observations == "Bob posted X\nCarol replied Y"


# --------------------------------------------------------------------------- #
# Model Proxy
# --------------------------------------------------------------------------- #


class _CaptureUpstream:
    """A local OpenAI-shaped upstream that records the bodies it receives."""

    def __init__(self, reply: bytes | None = None) -> None:
        self.bodies: list[dict[str, Any]] = []
        outer = self
        payload = (
            reply
            or json.dumps(
                {
                    "id": "c1",
                    "object": "chat.completion",
                    "model": "m",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "hi there"},
                        }
                    ],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                }
            ).encode()
        )

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                del args

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                outer.bodies.append(json.loads(self.rfile.read(length)))
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _post(proxy: HarnessModelProxy, token: str, **body: Any) -> httpx.Response:
    return httpx.post(
        proxy.base_url + "/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": "m", "messages": [{"role": "user", "content": "hello"}], **body},
        timeout=10.0,
    )


def test_routing_tokens_are_unguessable() -> None:
    with HarnessModelProxy() as proxy:
        token = proxy.register_agent("Alice")
        assert "Alice" not in token
        assert len(token) > 40
        assert _post(proxy, "silisocs-harness-1-Alice").status_code == 401
        assert _post(proxy, token).status_code == 200


def test_streaming_request_gets_sse_and_upstream_never_streams() -> None:
    upstream = _CaptureUpstream()
    try:
        with HarnessModelProxy() as proxy:
            token = proxy.register_agent("Alice", kind="http", base_url=upstream.base_url)
            resp = _post(proxy, token, stream=True, stream_options={"include_usage": True})
        assert resp.headers["content-type"] == "text/event-stream"
        events = [line[6:] for line in resp.text.splitlines() if line.startswith("data: ")]
        assert events[-1] == "[DONE]"
        chunks = [json.loads(event) for event in events[:-1]]
        text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
        assert text == "hi there"
        assert chunks[-1]["usage"]["total_tokens"] == 5
        forwarded = upstream.bodies[0]
        assert forwarded["stream"] is False
        assert "stream_options" not in forwarded
    finally:
        upstream.close()


def _raw_request(proxy: HarnessModelProxy, headers: str, body: bytes = b"") -> socket.socket:
    port = int(proxy.base_url.split(":")[2].split("/")[0])
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    sock.sendall(f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n{headers}\r\n".encode() + body)
    return sock


def test_a_stalled_client_cannot_block_stop() -> None:
    proxy = HarnessModelProxy()
    proxy.start()
    token = proxy.register_agent("Alice")
    # Declares 100 bytes, sends 1, and never finishes.
    sock = _raw_request(proxy, f"Authorization: Bearer {token}\r\nContent-Length: 100\r\n", b"{")
    try:
        time.sleep(0.2)
        started = time.monotonic()
        proxy.stop()
        assert time.monotonic() - started < 5
    finally:
        sock.close()


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ("", "411"),  # no Content-Length
        ("Content-Length: -5\r\n", "400"),
        (f"Content-Length: {64 * 1024 * 1024}\r\n", "413"),
    ],
)
def test_undeclared_or_oversized_bodies_are_refused_unread(headers: str, status: str) -> None:
    with HarnessModelProxy() as proxy:
        token = proxy.register_agent("Alice")
        sock = _raw_request(proxy, f"Authorization: Bearer {token}\r\n{headers}")
        try:
            assert sock.recv(64).split()[1].decode() == status
        finally:
            sock.close()


def test_unknown_token_is_refused_before_the_body_is_read() -> None:
    with HarnessModelProxy() as proxy:
        sock = _raw_request(proxy, "Authorization: Bearer nope\r\nContent-Length: 100\r\n")
        try:
            assert sock.recv(64).split()[1] == b"401"  # answered without the 100 bytes
        finally:
            sock.close()


def test_non_object_body_is_a_400() -> None:
    with HarnessModelProxy() as proxy:
        token = proxy.register_agent("Alice")
        resp = httpx.post(
            proxy.base_url + "/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            content=b"[1, 2]",
            timeout=10.0,
        )
        assert resp.status_code == 400


def test_non_json_upstream_reply_is_reported() -> None:
    upstream = _CaptureUpstream(reply=b"<html>bad gateway</html>")
    try:
        with HarnessModelProxy() as proxy:
            token = proxy.register_agent("Alice", kind="http", base_url=upstream.base_url)
            resp = _post(proxy, token)
        assert "non-JSON" in resp.json()["error"]["message"]
    finally:
        upstream.close()


def test_unsupported_model_fails_setup_and_stops_the_proxy(monkeypatch: Any) -> None:
    stopped: list[bool] = []
    original_stop = HarnessModelProxy.stop

    def _stop(self: HarnessModelProxy) -> None:
        stopped.append(True)
        original_stop(self)

    monkeypatch.setattr(HarnessModelProxy, "stop", _stop)
    with pytest.raises(TypeError, match="OpenAI-compatible"):
        setup_harness_proxy([FakeHarnessAgent(object(), name="Alice")])
    assert stopped == [True]


def test_harness_probe_usage_is_booked_as_probe(twitter: Any) -> None:
    class _ProxyCallingAdapter:
        def bind_model_proxy(self, base_url: str, token: str) -> None:
            self.base_url, self.token = base_url, token

        def _call(self) -> str:
            resp = httpx.post(
                self.base_url + "/chat/completions",
                headers={"Authorization": f"Bearer {self.token}"},
                json={"model": "m", "messages": [{"role": "user", "content": "q"}]},
                timeout=10.0,
            )
            return str(resp.json()["choices"][0]["message"]["content"])

        def run_turn(self, request: Any) -> str:
            return self._call()

        def run_probe(self, request: Any) -> str:
            return self._call()

    agent = HarnessAgent(
        ScriptedLanguageModel(), name="Alice", adapter=_ProxyCallingAdapter(), probe_mode="harness"
    )
    proxy = setup_harness_proxy([agent])
    assert proxy is not None
    try:
        agent.act(ActionSpec(prompt="How do you feel?", output_type=OutputType.TEXT, tag="probe"))
        agent.act(_turn_spec(bridge_over(twitter, "Alice")))
    finally:
        proxy.stop()
    accumulator = proxy.usage_models()[0]
    assert accumulator.get_usage_counters("probe")["calls_with_usage"] == 1
    assert accumulator.get_usage_counters("action")["calls_with_usage"] == 1
