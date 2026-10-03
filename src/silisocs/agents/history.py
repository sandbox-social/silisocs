"""Observation history primitives native and harness agents share."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any


def history_size(value: Any, default: int) -> int:
    """Resolve a configured history length to a usable window size.

    An omitted key or an explicit YAML ``null`` means "unset" and takes
    ``default`` — ``int(None)`` would otherwise raise during construction. An
    explicit number is honoured and clamped to at least 1, so a configured ``0``
    never silently reverts to the default (what an ``or default`` fallback did).
    """
    if value is None:
        return default
    return max(1, int(value))


def text_items(value: Any) -> list[str]:
    """Normalize a memory/observation payload to a list of non-empty stripped strings.

    ``None`` is empty, a string is one item, a sequence is one item per non-blank
    element, and any other scalar is its ``str``.
    """
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, Sequence):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


class ObservationWindow:
    """The most recent ``size`` observations, oldest first.

    ``add`` ignores blank text; an observation pushed out of the window is handed to
    ``on_evict`` (NativeAgent records it to memory; harness agents simply drop it).
    Restoring (:meth:`restore`) trims to the window without evicting.
    """

    def __init__(self, size: int, *, on_evict: Callable[[str], None] | None = None) -> None:
        self.size = size
        self._items: list[str] = []
        self._on_evict = on_evict

    def add(self, observation: Any) -> None:
        text = str(observation or "").strip()
        if not text:
            return
        self._items.append(text)
        while len(self._items) > self.size:
            evicted = self._items.pop(0)
            if self._on_evict is not None:
                self._on_evict(evicted)

    @property
    def items(self) -> list[str]:
        """A copy of the buffered observations, oldest first."""
        return list(self._items)

    @property
    def latest(self) -> str | None:
        return self._items[-1] if self._items else None

    def text(self, last: int | None = None) -> str:
        """The buffered observations (optionally only the ``last`` few), one per line."""
        items = self._items if last is None else self._items[-last:]
        return "\n".join(items)

    def drain(self) -> str:
        """Return :meth:`text` and empty the window (without evicting)."""
        text = self.text()
        self._items = []
        return text

    def restore(self, items: Any) -> None:
        self._items = text_items(items)[-self.size :]

    def __len__(self) -> int:
        return len(self._items)
