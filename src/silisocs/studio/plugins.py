"""Studio page entry-point discovery."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from silisocs.runtime.plugins import load_entry_points

ENTRY_POINT_GROUP = "silisocs.studio_pages"


@dataclass(frozen=True)
class StudioPage:
    name: str
    label: str
    href: str
    router: Any


def load_studio_pages() -> list[StudioPage]:
    """Every installed Studio page, by label; a broken one warns and is skipped."""
    pages: list[StudioPage] = []

    def add(candidate: Any) -> None:
        page = (
            candidate()
            if callable(candidate) and not isinstance(candidate, StudioPage)
            else candidate
        )
        if not isinstance(page, StudioPage):
            raise TypeError("a Studio page entry point must return StudioPage")
        pages.append(page)

    load_entry_points(ENTRY_POINT_GROUP, add)
    return sorted(pages, key=lambda page: page.label)
