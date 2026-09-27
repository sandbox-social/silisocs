"""Unfollow a user on Mastodon."""

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client
from silisocs.environments.backends.mastodon.mastodon_utils import find_account_id


def unfollow(login_user: str, unfollow_user: str) -> None:
    """Make ``login_user`` stop following ``unfollow_user`` (exact account match)."""
    mastodon = authed_client(login_user)
    mastodon.account_unfollow(find_account_id(mastodon, unfollow_user))
