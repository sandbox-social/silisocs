"""Read the display name and bio of a user on Mastodon."""

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client
from silisocs.environments.backends.mastodon.mastodon_utils import find_account_id


def read_bio(login_user: str, target_user: str) -> tuple[str, str]:
    """Return ``target_user``'s ``(display_name, bio)``, each "Not provided" when empty."""
    mastodon = authed_client(login_user)
    info = mastodon.account(find_account_id(mastodon, target_user))
    return info.get("display_name") or "Not provided", info.get("note") or "Not provided"
