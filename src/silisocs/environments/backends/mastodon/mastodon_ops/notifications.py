"""Read (and optionally clear) a Mastodon user's notifications."""

from typing import Any

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client

# Largest page the Mastodon notifications endpoint serves.
_PAGE_SIZE = 40


def read_notifications(login_user: str, clear: bool = False, limit: int = 20) -> list[Any]:
    """Return up to ``limit`` of ``login_user``'s newest notifications.

    ``limit`` must be positive (paging is bounded by it). With ``clear`` the
    returned notifications are dismissed.
    """
    if limit <= 0:
        raise ValueError(f"limit must be positive; got {limit}")
    mastodon = authed_client(login_user)
    notifications: list[Any] = []
    max_id = None
    while len(notifications) < limit:
        batch = mastodon.notifications(
            limit=min(_PAGE_SIZE, limit - len(notifications)), max_id=max_id
        )
        if not batch:
            break
        notifications.extend(batch)
        max_id = batch[-1]["id"]
    if clear:
        for notification in notifications:
            mastodon.notifications_dismiss(notification["id"])
    return notifications
