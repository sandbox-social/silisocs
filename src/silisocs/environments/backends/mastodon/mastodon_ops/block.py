"""Block a user on Mastodon."""

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client
from silisocs.environments.backends.mastodon.mastodon_utils import find_account_id


def block_user(login_user: str, target_user: str) -> None:
    """Make ``login_user`` block ``target_user`` (exact account match)."""
    mastodon = authed_client(login_user)
    mastodon.account_block(find_account_id(mastodon, target_user))
