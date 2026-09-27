"""Provides login functionality for a Mastodon user account."""

import argparse
import os
from pathlib import Path

from mastodon import Mastodon

from silisocs.environments.backends.mastodon.logging_config import logger
from silisocs.environments.backends.mastodon.mastodon_ops.env_utils import get_env_variable
from silisocs.environments.backends.mastodon.mastodon_ops.get_client import get_client

# OAuth access tokens are reusable for the life of a run, but every backend action
# previously triggered a fresh password log_in() round-trip. Cache the token per
# username so repeated actions skip re-authentication.
_TOKEN_CACHE: dict[str, str] = {}


def clear_token_cache() -> None:
    """Drop all cached access tokens (e.g. between runs or after a credential change)."""
    _TOKEN_CACHE.clear()


def credentials_dir() -> Path:
    """Directory for saved user credentials (``MASTODON_CREDENTIALS_DIR``, else ~/.config).

    Never the working directory, where a credential file could be committed.
    """
    configured = os.getenv("MASTODON_CREDENTIALS_DIR")
    path = Path(configured) if configured else Path.home() / ".config" / "silisocs" / "mastodon"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def login(username: str, save_to_file: bool = False) -> str:
    """Log in as ``username`` and return an access token (cached per user).

    Raises when the login fails — an action must not continue unauthenticated.
    With ``save_to_file`` the credentials are also written to ``credentials_dir()``.
    """
    if not save_to_file:
        cached = _TOKEN_CACHE.get(username)
        if cached:
            return cached

    email_prefix = get_env_variable("EMAIL_PREFIX")
    password = get_env_variable(f"{username.upper()}_PASSWORD")
    email = f"{email_prefix}+{username}@gmail.com"
    to_file = str(credentials_dir() / f"{username}_usercred.secret") if save_to_file else None

    access_token = get_client().log_in(
        email, password, to_file=to_file, scopes=["read", "write", "follow"]
    )
    if not access_token:
        raise RuntimeError(f"Mastodon login for {username} returned no access token.")
    if to_file:
        os.chmod(to_file, 0o600)
        logger.info("Logged in as %s; credentials saved to %s", username, to_file)
    _TOKEN_CACHE[username] = access_token
    return access_token


def authed_client(username: str) -> Mastodon:
    """Return a client acting as ``username`` (the shared first step of every op)."""
    client = get_client()
    client.access_token = login(username)
    return client


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Log in to Mastodon with the given username.")
    parser.add_argument(
        "--username", type=str, default="user001", help="The username to log in with."
    )
    parser.add_argument(
        "--save_to_file", action="store_true", help="Whether to save the credentials to a file."
    )

    args = parser.parse_args()
    login(args.username, save_to_file=args.save_to_file)
    logger.info("Logged in as %s.", args.username)
