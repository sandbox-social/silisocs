"""Follow a user on Mastodon."""

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client
from silisocs.environments.backends.mastodon.mastodon_utils import find_account_id


def follow(login_user: str, follow_user: str) -> None:
    """Make ``login_user`` follow ``follow_user`` (exact account match)."""
    mastodon = authed_client(login_user)
    mastodon.account_follow(find_account_id(mastodon, follow_user))
