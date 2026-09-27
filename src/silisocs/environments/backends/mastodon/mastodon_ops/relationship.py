"""Read the relationship between two Mastodon accounts."""

from typing import Any

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client
from silisocs.environments.backends.mastodon.mastodon_utils import find_account_id


def relationship(login_user: str, target_user: str) -> dict[str, Any]:
    """Return ``login_user``'s relationship to ``target_user``.

    The dict carries Mastodon's relationship flags (``following``, ``blocking``,
    ``muting``, ...), so callers can tell a real change from a no-op.
    """
    mastodon = authed_client(login_user)
    [rel] = mastodon.account_relationships(find_account_id(mastodon, target_user))
    return dict(rel)
