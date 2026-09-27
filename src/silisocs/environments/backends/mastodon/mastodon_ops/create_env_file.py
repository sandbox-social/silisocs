"""Create a Mastodon app (if needed) and record its credentials in a ``.env`` file.

The file holds the client secret (and, typically, user passwords), so it is
created owner-read/write only (0600) and the values are never logged.

Usage:
    python create_env_file.py --domain <domain> --email_prefix <prefix> \
        [--env_file .env] [--app_name <name>] [--scopes read write follow] [--overwrite]
"""

import argparse
import os
from pathlib import Path

from silisocs.environments.backends.mastodon.logging_config import logger
from silisocs.environments.backends.mastodon.mastodon_ops.create_app import create_app
from silisocs.environments.backends.mastodon.mastodon_ops.env_utils import load_env

_CREDENTIAL_KEYS = ("MASTODON_CLIENT_ID", "MASTODON_CLIENT_SECRET")


def _write_private(env_path: Path, lines: list[str]) -> None:
    """Write ``lines`` to ``env_path`` readable and writable by the owner only."""
    fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as env_file:
        env_file.writelines(lines)
    os.chmod(env_path, 0o600)  # also tighten a pre-existing, looser file


def update_env_file(
    env_path: Path,
    values: dict[str, str],
    overwrite: bool,
) -> None:
    """Set ``values`` in the env file, keeping existing keys unless ``overwrite``."""
    lines = env_path.read_text().splitlines(keepends=True) if env_path.exists() else []
    present = {line.split("=", 1)[0] for line in lines if "=" in line}
    kept = [line for line in lines if not (overwrite and line.split("=", 1)[0] in values)]
    added = [f"{key}={value}\n" for key, value in values.items() if overwrite or key not in present]
    _write_private(env_path, kept + added)
    logger.info("Updated %s (keys: %s)", env_path, ", ".join(sorted(values)))


def create_app_and_env_if_not_exists(
    app_name: str,
    api_base_url: str,
    scopes: list[str],
    overwrite: bool,
    email_prefix: str,
    env_path: Path,
) -> tuple[str, str]:
    """Return the app credentials, creating the app and env entries when missing."""
    load_env()
    client_id = os.getenv("MASTODON_CLIENT_ID")
    client_secret = os.getenv("MASTODON_CLIENT_SECRET")
    if client_id and client_secret and not overwrite:
        logger.info("Mastodon app credentials already configured; skipping app creation.")
        return client_id, client_secret

    client_id, client_secret = create_app(app_name, api_base_url, scopes)
    update_env_file(
        env_path,
        {
            "API_BASE_URL": api_base_url,
            "EMAIL_PREFIX": email_prefix,
            _CREDENTIAL_KEYS[0]: client_id,
            _CREDENTIAL_KEYS[1]: client_secret,
        },
        overwrite,
    )
    return client_id, client_secret


def main() -> None:
    """Parse command line arguments and create the app credentials and env file."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--domain", required=True, help="The domain of the Mastodon instance.")
    parser.add_argument(
        "--email_prefix",
        required=True,
        help="Local part of the account emails (<prefix>+<user>@gmail.com).",
    )
    parser.add_argument("--env_file", default=".env", help="The env file to create or update.")
    parser.add_argument("--app_name", default="SilisocsMastodonApp", help="The app name.")
    parser.add_argument(
        "--scopes", nargs="+", default=["read", "write", "follow"], help="The app scopes."
    )
    parser.add_argument(
        "--overwrite", action="store_true", help="Overwrite existing values in the env file."
    )
    args = parser.parse_args()
    create_app_and_env_if_not_exists(
        args.app_name,
        f"https://{args.domain}",
        args.scopes,
        args.overwrite,
        args.email_prefix,
        Path(args.env_file),
    )


if __name__ == "__main__":
    main()
