"""Update a Mastodon account's bio."""

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client


def update_bio(login_user: str, bio: str) -> None:
    """Replace ``login_user``'s bio (the display name is left unchanged)."""
    authed_client(login_user).account_update_credentials(note=bio)
