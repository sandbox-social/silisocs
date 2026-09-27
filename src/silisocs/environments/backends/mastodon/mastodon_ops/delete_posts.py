"""Delete posts from a Mastodon account."""

from silisocs.environments.backends.mastodon.errors import PartialDeletionError
from silisocs.environments.backends.mastodon.logging_config import logger
from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client


def delete_posts(
    login_user: str,
    post_ids: list[int] | None = None,
    recent_count: int | None = None,
    delete_all: bool = False,
) -> list[int]:
    """Delete ``login_user``'s posts and return the ids actually deleted.

    Selects ``post_ids``, else the ``recent_count`` newest posts, else (with
    ``delete_all``) every post, paging through the whole account. Raises
    :class:`PartialDeletionError` when some deletions failed after others
    succeeded (deletions are irreversible, so the caller must know which).
    """
    mastodon = authed_client(login_user)
    if delete_all:
        statuses = mastodon.fetch_remaining(mastodon.account_statuses(mastodon.me()))
        post_ids = [status["id"] for status in statuses]
    elif recent_count:
        statuses = mastodon.account_statuses(mastodon.me(), limit=recent_count)
        post_ids = [status["id"] for status in statuses]

    deleted: list[int] = []
    failed: list[int] = []
    for post_id in post_ids or []:
        try:
            mastodon.status_delete(post_id)
            deleted.append(post_id)
        except Exception as e:
            logger.warning("Failed to delete post %s: %s", post_id, e)
            failed.append(post_id)
    if failed:
        raise PartialDeletionError(deleted, failed)
    return deleted
