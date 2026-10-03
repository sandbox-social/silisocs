"""The shipped social backends' event semantics, built from ordinary open tags.

Each social app class sets ``event_semantics = social_event_semantics(...)`` — the
same self-description seam custom backends use — so forking one and decorating a
new action extends its semantics without editing any central table.
"""

from __future__ import annotations

from silisocs.environments.backends.event_semantics import EventSemantics


def social_event_semantics(
    *,
    roots: set[str],
    replies: set[str],
    reactions: set[str],
    follows: set[str],
    negative: set[str],
    reads: set[str],
    content_ids: tuple[str, ...],
    response_ids: tuple[str, ...],
    parent_ids: tuple[str, ...],
    reaction_target_id_fields: tuple[str, ...] = (),
    reaction_target_type_fields: tuple[str, ...] = (),
) -> EventSemantics:
    """Build the shipped social capability mappings using ordinary open tags."""
    conventional = {
        "creates_content": roots | replies,
        "endorses": reactions - negative,
        "negative": negative,
        "social_graph": follows,
        "reads": reads,
    }
    roles: dict[str, frozenset[str]] = {
        "content.root": frozenset(roots),
        "content.reply": frozenset(replies),
        "interaction.reaction": frozenset(reactions),
        "network.follow": frozenset(follows),
        **{tag: frozenset(labels) for tag, labels in conventional.items()},
    }
    label_tags: dict[str, tuple[str, ...]] = {}
    for tag, action_labels in conventional.items():
        for label in action_labels:
            label_tags[label] = (tag,)
    for role, registered_labels in roles.items():
        for label in registered_labels:
            label_tags[label] = tuple(dict.fromkeys((*label_tags.get(label, ()), role)))
    return EventSemantics(
        roles=roles,
        fields={
            "content.id": content_ids,
            "content.response_id": response_ids,
            "content.parent_id": parent_ids,
            "content.text": ("post_text", "content", "text", "title"),
            "profile.text": ("new_bio",),
            "network.target_actor": ("target_user", "target_username"),
            "interaction.target_id": reaction_target_id_fields,
            "interaction.target_type": reaction_target_type_fields,
        },
        label_tags=label_tags,
    )
