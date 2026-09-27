"""Reset Mastodon accounts: delete posts, drop likes/boosts/follows, clear the profile.

Usage:
    python reset_users.py user0001 user0002 [--parallel]
"""

import argparse
from concurrent.futures import ThreadPoolExecutor

from silisocs.environments.backends.mastodon.logging_config import logger
from silisocs.environments.backends.mastodon.mastodon_ops.delete_posts import delete_posts
from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client
from silisocs.environments.backends.mastodon.mastodon_ops.timeline import get_public_timeline
from silisocs.environments.backends.mastodon.mastodon_utils import get_users_from_env

# Reset passes before giving up on a server that still shows posts.
_MAX_RESET_PASSES = 3


def clear_mastodon_server(num_agents: int) -> None:
    """Reset exactly the run's ``num_agents`` accounts until the public timeline is empty.

    Raises ``RuntimeError`` when posts remain after ``_MAX_RESET_PASSES`` passes
    (e.g. posts by accounts outside the run) rather than looping forever.
    """
    users = get_users_from_env()[:num_agents]
    for _ in range(_MAX_RESET_PASSES):
        reset_users(users, parallel=True)
        if not get_public_timeline(limit=1):
            return
    raise RuntimeError(
        f"Mastodon server still has public posts after {_MAX_RESET_PASSES} reset passes; "
        "posts by accounts outside this run cannot be cleared by it."
    )


def reset_user(login_user: str) -> None:
    """Reset one account; raises on failure."""
    mastodon = authed_client(login_user)
    delete_posts(login_user=login_user, delete_all=True)
    for favourite in mastodon.fetch_remaining(mastodon.favourites()):
        mastodon.status_unfavourite(favourite["id"])
    me = mastodon.me()
    for status in mastodon.fetch_remaining(mastodon.account_statuses(me["id"])):
        if status.get("reblog"):
            mastodon.status_unreblog(status["reblog"]["id"])
    for followed in mastodon.fetch_remaining(mastodon.account_following(me["id"])):
        mastodon.account_unfollow(followed["id"])
    mastodon.account_update_credentials(display_name="", note="")
    logger.info("Reset Mastodon account %s", login_user)


def reset_users(login_users: list[str], parallel: bool = False) -> None:
    """Reset several accounts; the first failure propagates."""
    if parallel:
        with ThreadPoolExecutor() as executor:
            list(executor.map(reset_user, login_users))
    else:
        for user in login_users:
            reset_user(user)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("login_users", nargs="+", help="The account(s) to reset.")
    parser.add_argument("--parallel", action="store_true", help="Reset accounts in parallel.")
    args = parser.parse_args()
    reset_users(args.login_users, parallel=args.parallel)
