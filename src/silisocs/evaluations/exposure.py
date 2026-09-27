"""Exposure→action analysis: join what agents SAW against what they DID.

Reads a run's paired exposure events (content ids shown to each agent per turn)
and action events (what each agent did) through its ``RunArtifact`` and
computes, per agent, how much of what they were shown they engaged with — the
scientific object for recommender / platform-design studies.

This is the minimal join; cross-run contrasts and confidence intervals belong in
a study-level analysis layer, not here.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from silisocs.evaluations.content_refs import (
    ContentRef,
    created_ref,
    engaged_refs,
    resolve_ref,
    root_ref,
)
from silisocs.evaluations.normalize import safe_int
from silisocs.evaluations.run_artifact import RunArtifact, load_run
from silisocs.evaluations.vocabulary import (
    EventSemantics,
    event_semantics_for,
    parse_event_semantics,
)


def _semantics_resolver(artifact: RunArtifact) -> Callable[[str], EventSemantics]:
    """backend_type -> its event semantics: the live declaration, else the run manifest."""
    cache: dict[str, EventSemantics] = {}

    def resolve(backend_type: str) -> EventSemantics:
        if backend_type not in cache:
            semantics = event_semantics_for(backend_type) if backend_type else EventSemantics()
            if not (semantics.roles or semantics.fields or semantics.label_tags):
                recorded = [
                    gm.get("event_semantics")
                    for gm in artifact.game_masters
                    if isinstance(gm, dict) and gm.get("backend_type") == backend_type
                ]
                semantics = parse_event_semantics(recorded[0]) if recorded else semantics
            cache[backend_type] = semantics
        return cache[backend_type]

    return resolve


_Resolver = Callable[[str], EventSemantics]


def _first_seen(
    artifact: RunArtifact, semantics_for: _Resolver
) -> tuple[dict[str, dict[ContentRef, int]], dict[str, int]]:
    """Agent -> shown root ref -> first episode shown, and agent -> exposure count."""
    first_seen: dict[str, dict[ContentRef, int]] = defaultdict(dict)
    exposure_counts: dict[str, int] = defaultdict(int)
    for event in artifact.iter_exposures():
        agent = str(event.get("agent") or "")
        if not agent:
            continue
        exposure_counts[agent] += 1
        episode = safe_int(event.get("episode"))
        backend_type = str(event.get("backend_type") or "")
        semantics = semantics_for(backend_type)
        seen = first_seen[agent]
        for post in event.get("posts") or []:
            if isinstance(post, dict) and post.get("id") is not None:
                ref = root_ref(semantics, backend_type, post["id"])
                seen[ref] = min(seen.get(ref, episode), episode)
    return first_seen, exposure_counts


def _action_refs(
    artifact: RunArtifact, semantics_for: _Resolver
) -> list[tuple[str, int, set[ContentRef]]]:
    """Per action ``(agent, episode, refs)``: the content it created and engaged with.

    The created ref is kept because some roots are engagement too (a quote logs the
    quoted post as its id); the actor's own new content is excluded by the time
    filter in :func:`exposure_action_join` (it existed before it was shown).
    """
    parsed: list[tuple[str, int, ContentRef | None, tuple[ContentRef, ...]]] = []
    for event in artifact.iter_actions():
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        backend_type = str(event.get("backend_type") or "")
        label = str(event.get("label") or "")
        semantics = semantics_for(backend_type)
        parsed.append(
            (
                str(event.get("source_user") or ""),
                safe_int(event.get("episode")),
                created_ref(semantics, backend_type, label, data),
                engaged_refs(semantics, backend_type, label, data),
            )
        )
    known = {created for _, _, created, _ in parsed if created is not None}
    return [
        (agent, episode, {ref for ref in (created, resolve_ref(engaged, known)) if ref})
        for agent, episode, created, engaged in parsed
    ]


def exposure_action_join(run: RunArtifact | str | Path) -> dict[str, dict[str, Any]]:
    """Per-agent exposure→action summary for a run (an artifact or its directory).

    Returns ``{agent: {exposures, exposed_post_ids, engaged_post_ids,
    engagement_rate}}`` where ``exposures`` counts exposure events, the id sets
    are sorted unique shown ids, and ``engagement_rate`` is
    ``|engaged ∩ exposed| / |exposed|`` (0 when nothing was shown), counting an
    action only at or after the episode its content was first shown to the agent.
    Ids are matched as namespaced content refs built from each backend's declared
    event semantics, so a reply to comment 3 never counts as engaging post 3.
    """
    artifact = run if isinstance(run, RunArtifact) else load_run(run)
    semantics_for = _semantics_resolver(artifact)
    first_seen, exposure_counts = _first_seen(artifact, semantics_for)

    # Engagement counts only at or after the content was shown: an action before
    # any exposure (including the actor's own post, which may reach their feed
    # later) is not engagement WITH what they were shown.
    engaged: dict[str, set[ContentRef]] = defaultdict(set)
    for agent, episode, refs in _action_refs(artifact, semantics_for):
        seen = first_seen.get(agent, {})
        engaged[agent] |= {ref for ref in refs if ref in seen and seen[ref] <= episode}

    summary: dict[str, dict[str, Any]] = {}
    for agent in set(exposure_counts) | set(first_seen):
        exposed = set(first_seen.get(agent, {}))
        hits = engaged.get(agent, set())
        summary[agent] = {
            "exposures": exposure_counts.get(agent, 0),
            "exposed_post_ids": sorted({ref[2] for ref in exposed}),
            "engaged_post_ids": sorted({ref[2] for ref in hits}),
            "engagement_rate": (len(hits) / len(exposed)) if exposed else 0.0,
        }
    return summary
