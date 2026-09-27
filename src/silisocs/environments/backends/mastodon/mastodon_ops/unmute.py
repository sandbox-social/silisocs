"""Unmute a Mastodon account."""

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client
from silisocs.environments.backends.mastodon.mastodon_utils import find_account_id


def unmute_account(login_user: str, unmute_user: str) -> None:
    """Unmute ``unmute_user`` for ``login_user`` (exact account match)."""
    mastodon = authed_client(login_user)
    mastodon.account_unmute(find_account_id(mastodon, unmute_user))
