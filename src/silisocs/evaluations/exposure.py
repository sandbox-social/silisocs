"""Exposure→action analysis: join what agents SAW against what they DID.

Reads the paired ``exposure_events.jsonl`` (post ids + source shown to each
agent per turn) and ``action_events.jsonl`` (what each agent did) for a run and
computes, per agent, how much of what they were shown they engaged with — the
scientific object for recommender / platform-design studies.

This is the minimal join; cross-run contrasts and confidence intervals belong in
a study-level analysis layer, not here.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from silisocs.evaluations.action_events import (
    resolve_action_event_files,
    resolve_exposure_event_files,
)
from silisocs.evaluations.normalize import safe_int
from silisocs.evaluations.run_artifact import iter_jsonl as _iter_jsonl

# Keys under an action event's ``data`` that may reference a post the agent
# engaged with. Includes reply/quote parents (the actually-engaged post) as well
# as the direct target; the acting agent's own newly-created post id is also here,
# which the time-ordered join below excludes (it was created before it was shown).
_TARGET_ID_KEYS = ("reply_to_id", "quote_of_id", "target_id", "post_id", "tweet_id", "id")


def _action_target_ids(event: dict[str, Any]) -> set[str]:
    """Post ids (as strings) an action may have engaged with.

    Ids are compared as strings because backends log post ids as strings
    (``str(post_id)``) while exposure events carry them as JSON numbers.
    """
    data = event.get("data")
    if not isinstance(data, dict):
        return set()
    return {str(data[key]) for key in _TARGET_ID_KEYS if data.get(key) is not None}


def exposure_action_join(run_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Per-agent exposure→action summary for a run directory.

    Returns ``{agent: {exposures, exposed_post_ids, engaged_post_ids,
    engagement_rate}}`` where ``exposures`` counts exposure events, the id sets
    are sorted unique post ids, and ``engagement_rate`` is
    ``|engaged ∩ exposed| / |exposed|`` (0 when nothing was shown), counting an
    action only at or after the episode its post was first shown to the agent.
    """
    # Compare post ids as strings throughout: exposure events log ids as JSON
    # numbers, backends log action target ids as strings.
    # agent -> post id -> first episode it was shown to that agent.
    first_seen: dict[str, dict[str, int]] = defaultdict(dict)
    exposure_counts: dict[str, int] = defaultdict(int)
    for event in _iter_jsonl(resolve_exposure_event_files(run_dir)):
        agent = str(event.get("agent") or "")
        if not agent:
            continue
        exposure_counts[agent] += 1
        episode = safe_int(event.get("episode"))
        for post in event.get("posts") or []:
            if isinstance(post, dict) and post.get("id") is not None:
                seen = first_seen[agent]
                seen[str(post["id"])] = min(seen.get(str(post["id"]), episode), episode)

    # Engagement counts only at or after the post was shown: an action before any
    # exposure — including the actor's own post, whose new id is also in `data`
    # and may reach their feed later — is not engagement WITH what they were shown.
    engaged_ids: dict[str, set[str]] = defaultdict(set)
    for event in _iter_jsonl(resolve_action_event_files(run_dir)):
        agent = str(event.get("source_user") or "")
        seen = first_seen.get(agent, {})
        episode = safe_int(event.get("episode"))
        engaged_ids[agent] |= {
            post_id
            for post_id in _action_target_ids(event)
            if post_id in seen and seen[post_id] <= episode
        }

    summary: dict[str, dict[str, Any]] = {}
    for agent in set(exposure_counts) | set(first_seen):
        exposed_ids = set(first_seen.get(agent, {}))
        engaged = engaged_ids.get(agent, set())
        summary[agent] = {
            "exposures": exposure_counts.get(agent, 0),
            "exposed_post_ids": sorted(exposed_ids, key=str),
            "engaged_post_ids": sorted(engaged, key=str),
            "engagement_rate": (len(engaged) / len(exposed_ids)) if exposed_ids else 0.0,
        }
    return summary
