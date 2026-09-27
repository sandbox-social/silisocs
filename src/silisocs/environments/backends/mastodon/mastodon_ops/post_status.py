"""Post a status on Mastodon."""

from typing import Any

from silisocs.environments.backends.mastodon.mastodon_ops.login import authed_client


def post_status(
    login_user: str,
    status: str,
    visibility: str | None = None,
    sensitive: bool = False,
    spoiler_text: str | None = None,
    in_reply_to_id: int | None = None,
    media_files: list[str] | None = None,
) -> Any:
    """Post a status as ``login_user`` and return the server's status dict.

    ``media_files`` are local paths uploaded as attachments; the app layer only
    passes paths inside its configured media directory.
    """
    mastodon = authed_client(login_user)
    media_ids = [mastodon.media_post(path)["id"] for path in media_files or []] or None
    return mastodon.status_post(
        status=status,
        visibility=visibility,
        sensitive=sensitive,
        spoiler_text=spoiler_text,
        in_reply_to_id=in_reply_to_id,
        media_ids=media_ids,
    )
