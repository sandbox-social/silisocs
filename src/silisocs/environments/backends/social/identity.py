"""Display-name -> platform-username mapping shared by the SQLite social backends."""

from __future__ import annotations

from collections.abc import Iterable


def username_for(display_name: str) -> str:
    """Return the platform username for a display name: its words, lowercased and joined."""
    return "".join(display_name.split()).lower()


def username_mapping(display_names: Iterable[str]) -> dict[str, str]:
    """Map each display name to its username, refusing two agents one account.

    Two display names that reduce to the same username (``"Ann Lee"`` and
    ``"ann lee"``) would otherwise silently share one platform user — their
    posts, likes, and follows merged — so a collision is a setup error.
    """
    mapping: dict[str, str] = {}
    owners: dict[str, str] = {}
    for display_name in display_names:
        username = username_for(display_name)
        owner = owners.setdefault(username, display_name)
        if owner != display_name:
            raise ValueError(
                f"Agents {owner!r} and {display_name!r} both map to platform username "
                f"{username!r}; give them distinguishable names."
            )
        mapping[display_name] = username
    return mapping
