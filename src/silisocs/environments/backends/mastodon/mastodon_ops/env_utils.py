"""Utility module for handling and checking environment variables."""

import os

from dotenv import find_dotenv, load_dotenv

from silisocs.environments.backends.mastodon.logging_config import logger

_EXPECTED_VARS = ("API_BASE_URL", "EMAIL_PREFIX", "MASTODON_CLIENT_ID", "MASTODON_CLIENT_SECRET")


def load_env() -> bool:
    """Load environment variables from .env file."""
    return load_dotenv(find_dotenv())


def get_env_variable(var_name: str) -> str:
    """Return an environment variable's value, raising ``ValueError`` when it is unset."""
    value = os.getenv(var_name)
    if value is None:
        raise ValueError(f"Environment variable {var_name} is not set.")
    return value


def check_env() -> None:
    """Report which expected environment variables are set (never their values)."""
    if load_env():
        logger.info("Loaded .env file from: %s", find_dotenv())
    else:
        logger.warning(".env file not found or empty.")
    password_vars = sorted(var for var in os.environ if var.endswith("_PASSWORD"))
    for var in (*_EXPECTED_VARS, *password_vars):
        if os.getenv(var):
            logger.info("%s: set", var)
        else:
            logger.warning("%s: not set", var)


if __name__ == "__main__":
    check_env()
else:
    # Load environment variables once, when the ops are first imported.
    load_env()
