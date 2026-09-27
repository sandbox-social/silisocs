"""Unblock a user on Mastodon."""

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client
from silisocs.environments.backends.mastodon.mastodon_utils import find_account_id


def unblock_user(login_user: str, target_user: str) -> None:
    """Make ``login_user`` unblock ``target_user`` (exact account match)."""
    mastodon = authed_client(login_user)
    mastodon.account_unblock(find_account_id(mastodon, target_user))
