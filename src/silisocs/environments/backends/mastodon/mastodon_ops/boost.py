"""Boost (reblog) a post on Mastodon."""

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client


def boost_check(login_user: str, toot_id: str) -> bool:
    """Return whether ``login_user`` has already boosted ``toot_id``.

    Reads the status as that user (its ``reblogged`` flag), which is exact for
    any post — unlike scanning the first page of who reblogged it.
    """
    return bool(authed_client(login_user).status(toot_id).get("reblogged"))


def boost_toot(login_user: str, toot_id: str) -> None:
    """Boost (reblog) ``toot_id`` as ``login_user``."""
    authed_client(login_user).status_reblog(toot_id)
