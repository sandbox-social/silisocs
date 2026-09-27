"""Studio's control-plane boundary: a token for everyone, a Host allowlist, Origin checks.

No request is trusted for where it comes from: on a shared machine every other
user is "localhost" too, and a DNS-rebinding page is "same origin".
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from silisocs.studio.app import create_app
from tests.studio._client import studio_client

PREFLIGHT = {"files": {"world/default.yaml": "num_agents: 1\nnum_steps: 1\n"}}


def _app(tmp_path, **kwargs):
    return create_app(tmp_path, state_dir=tmp_path / "state", repo_root=tmp_path, **kwargs)


def test_localhost_needs_the_token_for_reads_and_writes(tmp_path):
    anonymous = TestClient(_app(tmp_path), base_url="http://127.0.0.1")

    assert anonymous.get("/runs").status_code == 401
    assert anonymous.get("/api/runs").status_code == 401
    assert anonymous.post("/api/preflight", json=PREFLIGHT).status_code == 401
    wrong = anonymous.get("/api/runs", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401


def test_a_token_is_generated_when_none_is_configured(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIO_AUTH_TOKEN", raising=False)
    first, second = _app(tmp_path / "a"), _app(tmp_path / "b")

    assert len(first.state.studio.auth_token) >= 32
    assert first.state.studio.auth_token != second.state.studio.auth_token
    assert studio_client(first).get("/api/runs").status_code == 200


def test_configured_token_and_the_tokenized_url_open_a_session(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_AUTH_TOKEN", "secret")
    browser = TestClient(_app(tmp_path), base_url="http://localhost")

    opened = browser.get("/runs", params={"token": "secret", "q": "x"})
    # The token is traded for an httponly cookie and stripped from the URL via
    # redirect, so the secret never lands in history or copied links.
    assert opened.status_code == 200
    assert "token" not in str(opened.url) and "q=x" in str(opened.url)
    assert browser.cookies.get("studio_token") == "secret"
    # The cookie now authorizes reads and writes alike.
    assert browser.get("/runs").status_code == 200
    assert browser.post("/api/preflight", json=PREFLIGHT).status_code == 200


def test_unknown_host_names_are_refused_even_with_the_token(tmp_path):
    """DNS rebinding: a hostile page points its own name at 127.0.0.1."""
    app = _app(tmp_path, allowed_hosts=["lab.example.org"])
    client = studio_client(app)

    rebound = client.post(
        "/api/preflight",
        json=PREFLIGHT,
        headers={"host": "attacker.example:8765", "origin": "http://attacker.example:8765"},
    )
    assert rebound.status_code == 400
    assert client.get("/api/runs", headers={"host": "lab.example.org:8765"}).status_code == 200
    assert client.get("/api/runs", headers={"host": "[::1]:8765"}).status_code == 200


def test_cross_origin_requests_are_rejected(tmp_path):
    client = studio_client(_app(tmp_path))

    for origin in ("http://evil.example", "http://127.0.0.1:3000", "null"):
        hostile = client.post("/api/preflight", json=PREFLIGHT, headers={"origin": origin})
        assert hostile.status_code == 403, origin
    same = client.post("/api/preflight", json=PREFLIGHT, headers={"origin": "http://127.0.0.1"})
    assert same.status_code == 200


def test_malformed_json_bodies_are_422_not_500(tmp_path):
    client = studio_client(_app(tmp_path), raise_server_exceptions=False)
    headers = {"content-type": "application/json"}

    for body in (b"{bad", b"[1]"):
        assert client.post("/api/launch", content=body, headers=headers).status_code == 422
        assert client.post("/api/preflight", content=body, headers=headers).status_code == 422
