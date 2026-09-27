"""Credential redaction for persisted run artifacts.

Every artifact a run writes (effective config, Hydra's multirun snapshot,
checkpoints) is meant to be shareable, and nothing reads model credentials back
out of one, so credential values are masked before they reach disk.
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "**redacted**"

# A credential-named key, compared case-insensitively after splitting camelCase:
# ``api_key``/``apiKey``/``api-key``, ``key``, ``token``, ``secret``, ``password``,
# ``authorization`` — alone or as the last ``_``/``-`` word (``access_token``,
# ``OPENAI_API_KEY``, ``x-api-key``). Anchored at the end, so ``max_tokens``,
# ``token_budget`` or ``key_field`` are not secrets.
_SECRET_KEY = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|key|token|secret|password|passwd|authorization)$", re.IGNORECASE
)
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
# A Hydra override ``path=value``, alone or as an item of the comma-joined
# ``override_dirname``: the value runs to the next ``,path=`` item or the end, and
# quoted chunks are taken whole (so ``api_key="sk,11"`` or a header value with a
# space is masked entirely).
_OVERRIDE = re.compile(
    r"""(?:^|(?<=,))([~+]*(?:[\w-]+\.)*([\w-]+))=((?:"[^"]*"|'[^']*'|.)*?)(?=,[~+]*[\w.-]+=|$)"""
)
# URL userinfo (``https://user:password@host`` or ``https://TOKEN@host``) and query
# parameters (``?api_key=...&key=...``).
_URL_USERINFO = re.compile(r"(://)([^/\s@]+)@")
_QUERY_PARAM = re.compile(r"(?<=[?&])([^=&\s#]+)=([^&\s#]*)")


def is_secret_key(key: Any) -> bool:
    """Whether a config key (or header / env / query-param name) names a credential."""
    return bool(_SECRET_KEY.search(_CAMEL_BOUNDARY.sub("_", str(key))))


def redact_secrets(node: Any) -> Any:
    """Return a copy of a plain container with every credential value masked."""
    if isinstance(node, dict):
        return {
            key: REDACTED
            if is_secret_key(key) and value and not isinstance(value, (dict, list))
            else redact_secrets(value)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [redact_secrets(item) for item in node]
    if isinstance(node, str):
        return _redact_text(node)
    return node


def _redact_text(text: str) -> str:
    text = _OVERRIDE.sub(
        lambda m: f"{m[1]}={REDACTED}" if is_secret_key(m[2]) and m[3] else m[0], text
    )
    text = _URL_USERINFO.sub(
        lambda m: (
            f"{m[1]}{m[2].partition(':')[0]}:{REDACTED}@" if ":" in m[2] else f"{m[1]}{REDACTED}@"
        ),
        text,
    )
    return _QUERY_PARAM.sub(
        lambda m: f"{m[1]}={REDACTED}" if is_secret_key(m[1]) and m[2] else m[0], text
    )
