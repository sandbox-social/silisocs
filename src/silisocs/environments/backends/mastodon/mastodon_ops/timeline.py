"""Retrieve timelines from Mastodon.

Statuses are returned as the server sends them; media attachments keep their
URLs (nothing is downloaded, so a slow media host cannot stall an agent turn).
"""

from typing import Any

from silisocs.environments.backends.mastodon.mastodon_ops.get_client import get_client
from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client
from silisocs.environments.backends.mastodon.mastodon_utils import find_account_id


def get_public_timeline(limit: int | None = 10) -> list[Any]:
    """Return the server's public timeline (``limit=None`` for the server default page)."""
    return list(get_client().timeline_public(limit=limit))


def get_own_timeline(login_user: str, limit: int | None = 10) -> list[Any]:
    """Return ``login_user``'s home timeline."""
    return list(authed_client(login_user).timeline_home(limit=limit))


def get_user_timeline(login_user: str, target_user: str, limit: int | None = None) -> list[Any]:
    """Return ``target_user``'s statuses as seen by ``login_user`` (exact account match)."""
    mastodon = authed_client(login_user)
    return list(mastodon.account_statuses(find_account_id(mastodon, target_user), limit=limit))
