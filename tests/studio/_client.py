"""A Studio test client that talks to Studio the way an authorized browser does."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient


def studio_client(app: Any, **kwargs: Any) -> TestClient:
    """Address Studio by a local host name, carrying its control-plane token."""
    headers = {
        "Authorization": f"Bearer {app.state.studio.auth_token}",
        **kwargs.pop("headers", {}),
    }
    return TestClient(app, base_url="http://127.0.0.1", headers=headers, **kwargs)
