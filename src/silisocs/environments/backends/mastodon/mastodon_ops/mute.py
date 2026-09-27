"""Mute a Mastodon account."""

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client
from silisocs.environments.backends.mastodon.mastodon_utils import find_account_id


def mute_account(
    login_user: str, mute_user: str, notifications: bool = False, duration: int | None = None
) -> None:
    """Mute ``mute_user`` for ``login_user``.

    ``notifications`` keeps notifications from the muted account; ``duration`` is
    in seconds (``None`` or ``0`` mutes indefinitely).
    """
    mastodon = authed_client(login_user)
    mastodon.account_mute(
        find_account_id(mastodon, mute_user), notifications=notifications, duration=duration or None
    )
