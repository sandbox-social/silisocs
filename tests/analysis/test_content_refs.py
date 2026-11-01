"""Namespaced content refs: reddit-style post/comment ids never collide.

One primitive (``evaluations.content_refs``) resolves which content an event created
or engaged, from declared event-semantics fields only. The content feed, the
interaction network and the exposure join all read it, so the same id means the same
content everywhere.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from silisocs.analysis.inputs import content_index, event_frame
from silisocs.analysis.panels.content import ContentFeedPanel
from silisocs.analysis.panels.network import InteractionNetworkPanel
from silisocs.environments.backends.social.semantics import social_event_semantics
from silisocs.evaluations.content_refs import created_ref, engaged_refs, resolve_ref, root_ref
from silisocs.evaluations.exposure import exposure_action_join
from silisocs.evaluations.run_artifact import load_run
from silisocs.evaluations.vocabulary import event_semantics_for

# Separate post/comment id spaces, declared the way reddit_like declares them.
FORUM = social_event_semantics(
    roots={"post"},
    replies={"comment"},
    reactions={"upvote"},
    follows=set(),
    negative=set(),
    reads=set(),
    content_ids=("post_id",),
    response_ids=("comment_id",),
    parent_ids=("parent_id", "post_id"),
    reaction_target_id_fields=("target_id",),
    reaction_target_type_fields=("target_type",),
)


def _portable(semantics: Any) -> dict[str, Any]:
    return {
        "roles": {role: sorted(labels) for role, labels in semantics.roles.items()},
        "fields": {name: list(paths) for name, paths in semantics.fields.items()},
        "labels": {label: list(tags) for label, tags in semantics.label_tags.items()},
    }


def test_post_and_comment_with_the_same_id_are_different_content() -> None:
    post = created_ref(FORUM, "forum", "post", {"post_id": "3"})
    comment = created_ref(FORUM, "forum", "comment", {"comment_id": "3", "post_id": "1"})
    assert post == ("forum", "root", "3")
    assert comment == ("forum", "reply", "3")
    # A top-level comment's parent comes from a content.id path: unambiguously the post.
    top = engaged_refs(FORUM, "forum", "comment", {"comment_id": "4", "post_id": "3"})
    assert top == (post,)
    # ``parent_id`` is declared under neither id field: reply first, resolved by existence.
    nested = engaged_refs(
        FORUM, "forum", "comment", {"comment_id": "5", "post_id": "1", "parent_id": "3"}
    )
    assert nested == (comment, post)
    assert resolve_ref(nested, {post, comment}) == comment
    assert resolve_ref(nested, {post}) == post
    vote = engaged_refs(FORUM, "forum", "upvote", {"target_id": "3", "target_type": "comment"})
    assert vote == (comment,)


def test_shared_id_space_uses_one_namespace() -> None:
    micro = event_semantics_for("twitter_like")
    assert root_ref(micro, "twitter_like", 7) == ("twitter_like", "content", "7")
    reply = created_ref(micro, "twitter_like", "reply", {"post_id": "8", "reply_to_id": "7"})
    assert reply == ("twitter_like", "content", "8")


def _forum_run(tmp_path: Path) -> Any:
    rows = [
        {"label": "post", "source_user": "ann", "episode": 0, "data": {"post_id": "1"}},
        {"label": "post", "source_user": "cat", "episode": 0, "data": {"post_id": "3"}},
        {
            "label": "comment",
            "source_user": "bob",
            "episode": 1,
            "data": {"comment_id": "3", "post_id": "1", "content": "bob on ann"},
        },
        # Replies to COMMENT 3 (bob), not to post 3 (cat).
        {
            "label": "comment",
            "source_user": "dan",
            "episode": 2,
            "data": {"comment_id": "4", "post_id": "1", "parent_id": "3", "content": "dan"},
        },
    ]
    rows = [{**row, "backend_type": "forum", "gm_name": "gm"} for row in rows]
    exposures = [
        {
            "backend_type": "forum",
            "gm_name": "gm",
            "agent": "dan",
            "episode": 0,
            "posts": [{"id": 1}, {"id": 3}],
        }
    ]
    (tmp_path / "action_events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (tmp_path / "exposure_events.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in exposures)
    )
    manifest = {
        "status": "success",
        "game_masters": [
            {"name": "gm", "backend_type": "forum", "event_semantics": _portable(FORUM)}
        ],
        "artifacts": {
            "action_events": ["action_events.jsonl"],
            "exposure_events": ["exposure_events.jsonl"],
        },
    }
    (tmp_path / "run_manifest.json").write_text(json.dumps(manifest))
    return load_run(tmp_path)


def test_content_index_threads_replies_under_the_right_parent(tmp_path: Path) -> None:
    index = content_index(event_frame(_forum_run(tmp_path)))
    assert index.owner[("gm", "root", "3")] == "cat"
    assert index.owner[("gm", "reply", "3")] == "bob"
    assert [e.actor for e in index.replies[("gm", "reply", "3")]] == ["dan"]
    assert ("gm", "root", "3") not in index.replies


def _twin_run(tmp_path: Path) -> Any:
    """One game master, two backends of one type: each numbers its own posts from 1."""
    rows = [
        {
            "label": "post",
            "source_user": "ann",
            "episode": 0,
            "data": {"post_id": "1"},
            "backend": "north",
        },
        {
            "label": "post",
            "source_user": "cat",
            "episode": 0,
            "data": {"post_id": "1"},
            "backend": "south",
        },
        {
            "label": "comment",
            "source_user": "dan",
            "episode": 1,
            "data": {"comment_id": "1", "post_id": "1", "content": "dan on cat"},
            "backend": "south",
        },
    ]
    rows = [{**row, "backend_type": "forum", "gm_name": "town"} for row in rows]
    exposures = [
        {
            "backend_type": "forum",
            "gm_name": "town",
            "backend": "north",
            "agent": "dan",
            "episode": 0,
            "posts": [{"id": 1}],
        }
    ]
    (tmp_path / "action_events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (tmp_path / "exposure_events.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in exposures)
    )
    records = [
        {"name": f"town.{name}", "backend_type": "forum", "event_semantics": _portable(FORUM)}
        for name in ("north", "south")
    ]
    manifest = {
        "status": "success",
        "game_masters": records,
        "artifacts": {
            "action_events": ["action_events.jsonl"],
            "exposure_events": ["exposure_events.jsonl"],
        },
    }
    (tmp_path / "run_manifest.json").write_text(json.dumps(manifest))
    return load_run(tmp_path)


def test_two_backends_of_one_type_keep_their_own_ids(tmp_path: Path) -> None:
    artifact = _twin_run(tmp_path)
    index = content_index(event_frame(artifact))
    assert index.owner[("town.north", "root", "1")] == "ann"
    assert index.owner[("town.south", "root", "1")] == "cat"
    assert [e.actor for e in index.replies[("town.south", "root", "1")]] == ["dan"]
    assert ("town.north", "root", "1") not in index.replies
    # dan was shown north's post 1 and answered south's post 1: not engagement.
    summary = exposure_action_join(artifact)["dan"]
    assert summary["engagement_rate"] == 0


def test_feed_and_network_agree_on_colliding_ids(tmp_path: Path) -> None:
    artifact = _forum_run(tmp_path)
    feed = str(ContentFeedPanel().build(artifact, {}))
    ann_thread, cat_thread = feed.split('<article class="feed-post">')[1:3]
    assert "dan" in ann_thread
    assert "dan" not in cat_thread

    raw = str(InteractionNetworkPanel().build(artifact, {}))
    payload = json.loads(html.unescape(raw.split('data-cy-graph="')[1].split('"', maxsplit=1)[0]))
    edges = {
        (e["data"]["source"], e["data"]["target"])
        for e in payload["elements"]
        if "source" in e["data"]
    }
    assert edges == {("bob", "ann"), ("dan", "bob")}


def test_exposure_join_does_not_confuse_comment_and_post_ids(tmp_path: Path) -> None:
    # dan saw posts 1 and 3, then replied to COMMENT 3: engagement with post 3 would
    # be a collision. The top-level thread (post 1) is not what dan answered either.
    summary = exposure_action_join(_forum_run(tmp_path))["dan"]
    assert summary["exposed_post_ids"] == ["1", "3"]
    assert summary["engaged_post_ids"] == []
