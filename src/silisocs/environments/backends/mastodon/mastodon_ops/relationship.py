"""Relationships between Mastodon accounts: read one, or follow/block/mute and undo.

Each operation logs in as ``login_user`` and acts on ``target_user`` (exact account
match).
"""

from typing import Any

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client
from silisocs.environments.backends.mastodon.mastodon_utils import find_account_id


def relationship(login_user: str, target_user: str) -> dict[str, Any]:
    """Return ``login_user``'s relationship to ``target_user``.

    The dict carries Mastodon's relationship flags (``following``, ``blocking``,
    ``muting``, ...), so callers can tell a real change from a no-op.
    """
    mastodon = authed_client(login_user)
    [rel] = mastodon.account_relationships(find_account_id(mastodon, target_user))
    return dict(rel)


def _act(login_user: str, target_user: str, method: str, **kwargs: Any) -> None:
    mastodon = authed_client(login_user)
    getattr(mastodon, method)(find_account_id(mastodon, target_user), **kwargs)


def follow(login_user: str, follow_user: str) -> None:
    """Make ``login_user`` follow ``follow_user``."""
    _act(login_user, follow_user, "account_follow")


def unfollow(login_user: str, unfollow_user: str) -> None:
    """Make ``login_user`` stop following ``unfollow_user``."""
    _act(login_user, unfollow_user, "account_unfollow")


def block_user(login_user: str, target_user: str) -> None:
    """Make ``login_user`` block ``target_user``."""
    _act(login_user, target_user, "account_block")


def unblock_user(login_user: str, target_user: str) -> None:
    """Make ``login_user`` unblock ``target_user``."""
    _act(login_user, target_user, "account_unblock")


def mute_account(
    login_user: str, mute_user: str, notifications: bool = False, duration: int | None = None
) -> None:
    """Mute ``mute_user`` for ``login_user``.

    ``notifications`` keeps notifications from the muted account; ``duration`` is
    in seconds (``None`` or ``0`` mutes indefinitely).
    """
    _act(
        login_user,
        mute_user,
        "account_mute",
        notifications=notifications,
        duration=duration or None,
    )


def unmute_account(login_user: str, unmute_user: str) -> None:
    """Unmute ``unmute_user`` for ``login_user``."""
    _act(login_user, unmute_user, "account_unmute")
