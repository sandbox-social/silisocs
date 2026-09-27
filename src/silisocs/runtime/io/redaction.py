"""Credential redaction for persisted run artifacts.

Every artifact a run writes (effective config, Hydra's config snapshot,
checkpoints) is meant to be shareable, and nothing reads model credentials back
out of one, so credential values are masked before they reach disk.
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "**redacted**"

# Config keys whose value is a credential (compared case-insensitively):
# ``api_key`` is the documented config field; the others are the header names a
# credential travels under inside ``extra_kwargs`` (e.g. ``default_headers``).
_SECRET_KEYS = frozenset({"api_key", "authorization", "x-api-key"})
# A Hydra override assigning one of those keys, e.g. ``sim.llm.api_key=sk-...``, alone
# or inside Hydra's comma-joined ``override_dirname``.
_SECRET_OVERRIDE = re.compile(
    r"((?:^|[,\s])[~+]*(?:[\w-]+\.)*(?:api_key|authorization|x-api-key))=[^,\s]*", re.IGNORECASE
)
# The password in URL userinfo, e.g. ``https://user:password@host``.
_URL_PASSWORD = re.compile(r"(://[^/\s:@]+:)[^/\s@]+@")


def redact_secrets(node: Any) -> Any:
    """Return a copy of a plain container with every credential value masked."""
    if isinstance(node, dict):
        return {
            key: REDACTED if str(key).lower() in _SECRET_KEYS and value else redact_secrets(value)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [redact_secrets(item) for item in node]
    if isinstance(node, str):
        return _URL_PASSWORD.sub(rf"\1{REDACTED}@", _SECRET_OVERRIDE.sub(rf"\1={REDACTED}", node))
    return node
