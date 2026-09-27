"""Evaluation-only value helpers: event-field coercion and flat metric keys.

Answer reading (choices, yes/no, numbers) is shared by every layer and lives in
:mod:`silisocs.runtime.text`.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

from silisocs.runtime.types import SYSTEM_ACTOR


def safe_int(value: Any, default: int = 0) -> int:
    """Coerce an event field (an episode or index) to int, or ``default``."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def is_agent_event(row: Mapping[str, Any]) -> bool:
    """Whether an event row records something an agent did.

    An agent event names its actor in ``source_user``; a row with no actor, or
    stamped with the runtime's :data:`~silisocs.runtime.types.SYSTEM_ACTOR` (seed
    posts, scheduled backend updates, initialization), is world bookkeeping and
    never counts as agent activity.
    """
    source = str(row.get("source_user") or "").strip()
    return bool(source) and source != SYSTEM_ACTOR


def metric_slug(text: str) -> str:
    """Lowercase, underscore-separated identifier for a flat metric key."""
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", str(text).strip().lower()).strip("_")
    return slug or "unknown"


def metric_slugs(values: Iterable[str]) -> dict[str, str]:
    """Collision-free :func:`metric_slug` for each distinct value.

    Values whose slugs collide ("C++" and "C", "-1" and "+1") each get a short
    stable hash of the raw value appended, so no metric silently overwrites another.
    """
    distinct = list(dict.fromkeys(str(value) for value in values))
    slugs = {value: metric_slug(value) for value in distinct}
    taken = list(slugs.values())
    return {
        value: slug
        if taken.count(slug) == 1
        else f"{slug}_{hashlib.sha256(value.encode()).hexdigest()[:6]}"
        for value, slug in slugs.items()
    }
