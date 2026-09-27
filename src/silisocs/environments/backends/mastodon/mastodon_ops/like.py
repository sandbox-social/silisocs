"""Like a post on Mastodon."""

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client


def like_check(login_user: str, toot_id: str) -> bool:
    """Return whether ``login_user`` has already liked ``toot_id``.

    Reads the status as that user (its ``favourited`` flag), which is exact for
    any post — unlike scanning the first page of who favourited it.
    """
    return bool(authed_client(login_user).status(toot_id).get("favourited"))


def like_toot(login_user: str, toot_id: str) -> None:
    """Like (favourite) ``toot_id`` as ``login_user``."""
    authed_client(login_user).status_favourite(toot_id)
