"""Platform accounts for the SQLite social backends (twitter_like, reddit_like)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from silisocs.environments.backends.social.identity import username_for, username_mapping


class PlatformAccountsMixin:
    """Create platform users for display names: every agent at setup, others on demand.

    ``ensure_account`` is the optional hook the ``inject_post`` intervention
    calls for an author no agent has (a news outlet); any backend may provide
    its own instead.
    """

    if TYPE_CHECKING:
        _user_mapping: dict[str, str]
        _platform: Any

        def _log_action_event(self, source_user: str, label: str, data: dict[str, Any]) -> None: ...

    def ensure_account(self, display_name: str, bio: str = "") -> None:
        """Create a platform user for ``display_name`` unless it already has one.

        A new name whose username another display name already owns (``"alice"``
        beside agent ``"Alice"``) is refused: posting as it would silently act
        from that other account.
        """
        if display_name in self._user_mapping:
            return
        username = username_for(display_name)
        owner = next((name for name, user in self._user_mapping.items() if user == username), None)
        if owner is not None:
            raise ValueError(
                f"{display_name!r} maps to platform username {username!r}, which already "
                f"belongs to {owner!r}; use a distinguishable name."
            )
        self._create_accounts([display_name], {display_name: bio})

    def _create_accounts(self, display_names: Sequence[str], bios: Mapping[str, str]) -> None:
        """Register platform users in ONE bulk transaction, then log each one.

        N serialized create round-trips would otherwise dominate setup.
        """
        self._user_mapping.update(username_mapping(display_names))
        self._platform.create_users(
            [(self._user_mapping[name], str(bios.get(name, ""))) for name in display_names]
        )
        for name in display_names:
            self._log_action_event(name, "init_create_user", {"username": self._user_mapping[name]})
