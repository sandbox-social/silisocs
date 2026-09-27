"""Provides utility functions for Mastodon client."""

from mastodon import Mastodon

from silisocs.environments.backends.mastodon.mastodon_ops.env_utils import get_env_variable

# Seconds before an HTTP call to the server gives up (Mastodon.py's default is 300).
REQUEST_TIMEOUT_SECONDS = 30


def get_client() -> Mastodon:
    """Return a Mastodon client configured from environment variables.

    ``ratelimit_method="throw"``: a rate-limited call raises (and the action
    fails, counted) instead of sleeping inside an agent's turn until the limit
    window resets.
    """
    return Mastodon(
        client_id=get_env_variable("MASTODON_CLIENT_ID"),
        client_secret=get_env_variable("MASTODON_CLIENT_SECRET"),
        api_base_url=get_env_variable("API_BASE_URL"),
        request_timeout=REQUEST_TIMEOUT_SECONDS,
        ratelimit_method="throw",
    )
