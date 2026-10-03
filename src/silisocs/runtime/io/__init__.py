"""Runtime IO helpers."""

from importlib import import_module
from typing import Any

# The JSONL writers import omegaconf (via json_safe) at module scope; importing them
# eagerly here would drag omegaconf into every consumer of a light helper such as
# `redact_secrets` (notably the Studio bind path). PEP 562 keeps the re-exports
# working while deferring each submodule to first use.
_EXPORTS = {
    "open_atomic": "atomic",
    "write_json_atomic": "atomic",
    "write_text_atomic": "atomic",
    "EventLogger": "jsonl",
    "append_jsonl_line": "jsonl",
    "close_jsonl_writers": "jsonl",
    "flush_jsonl_writers": "jsonl",
    "iter_jsonl": "jsonl_read",
    "rewrite_jsonl": "jsonl",
    "write_jsonl_item": "jsonl",
    "redact_secrets": "redaction",
    "StdoutToLogger": "stdout",
    "configure_logging": "stdout",
}

__all__ = [
    "EventLogger",
    "StdoutToLogger",
    "append_jsonl_line",
    "close_jsonl_writers",
    "configure_logging",
    "flush_jsonl_writers",
    "iter_jsonl",
    "open_atomic",
    "redact_secrets",
    "rewrite_jsonl",
    "write_json_atomic",
    "write_jsonl_item",
    "write_text_atomic",
]


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        return getattr(import_module(f"{__name__}.{_EXPORTS[name]}"), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
