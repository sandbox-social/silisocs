"""Namespaced content references: the content an action created or engaged with.

Ids come only from a backend's declared event-semantics fields (``content.id``,
``content.response_id``, ``content.parent_id``, ``interaction.target_id`` /
``interaction.target_type``), never from payload key names. A reference is
``(backend_type, namespace, id)``:

- A backend whose roots and replies share one id space (some ``content.id`` path
  is also a ``content.response_id`` path) uses the single namespace ``content``.
- Otherwise roots and replies are separate namespaces (``root`` / ``reply``), so
  post 3 and comment 3 of the same backend never collide. A reply's parent is a
  root when its id came from a ``content.id`` path and a reply when it came from a
  ``content.response_id`` path; from any other path it is ambiguous, so both are
  candidates (reply first) and :func:`resolve_ref` picks the one that exists. A
  typed reaction target is a reply when its ``interaction.target_type`` is a label
  the backend declares under ``content.reply``.

Analysis (``analysis.inputs.content_index``) and the exposure join share this
primitive, so every consumer resolves the same id to the same content.
"""

from __future__ import annotations

from collections.abc import Container, Mapping, Sequence
from typing import Any

from silisocs.evaluations.vocabulary import EventSemantics

ContentRef = tuple[str, str, str]  # (backend_type, namespace, id)

ROOT = "root"
REPLY = "reply"
SHARED = "content"


def _read(data: Mapping[str, Any], path: str) -> Any:
    value: Any = data
    for part in path.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return None if value == "" else value


def _field_source(
    semantics: EventSemantics, data: Mapping[str, Any], name: str
) -> tuple[str, Any] | None:
    """``(path, value)`` of the first populated path for a semantic field."""
    for path in semantics.fields.get(name, ()):
        value = _read(data, path)
        if value is not None:
            return path, value
    return None


def _namespace(semantics: EventSemantics, kind: str) -> str:
    shared = set(semantics.fields.get("content.id", ())) & set(
        semantics.fields.get("content.response_id", ())
    )
    return SHARED if shared else kind


def _ref(semantics: EventSemantics, backend_type: str, kind: str, ident: Any) -> ContentRef:
    return (backend_type, _namespace(semantics, kind), str(ident))


def root_ref(semantics: EventSemantics, backend_type: str, ident: Any) -> ContentRef:
    """The reference for a root content id (e.g. an item shown in a feed)."""
    return _ref(semantics, backend_type, ROOT, ident)


def created_ref(
    semantics: EventSemantics, backend_type: str, label: str, data: Mapping[str, Any]
) -> ContentRef | None:
    """The content a ``content.root`` / ``content.reply`` event created, if it logged an id."""
    tags = semantics.tags_of(label)
    if "content.root" in tags:
        kind, field_name = ROOT, "content.id"
    elif "content.reply" in tags:
        kind, field_name = REPLY, "content.response_id"
    else:
        return None
    source = _field_source(semantics, data, field_name)
    return None if source is None else _ref(semantics, backend_type, kind, source[1])


def engaged_refs(
    semantics: EventSemantics, backend_type: str, label: str, data: Mapping[str, Any]
) -> tuple[ContentRef, ...]:
    """Candidate refs for the content a reply answers or a reaction targets, best first.

    Empty when the event engages no content; two candidates only for a reply whose
    parent id came from a path the backend declares under neither id field.
    """
    tags = semantics.tags_of(label)
    if "content.reply" in tags:
        source = _field_source(semantics, data, "content.parent_id")
        if source is None:
            return ()
        path, ident = source
        if path in semantics.fields.get("content.id", ()):
            kinds: tuple[str, ...] = (ROOT,)
        elif path in semantics.fields.get("content.response_id", ()):
            kinds = (REPLY,)
        else:
            kinds = (REPLY, ROOT)
        return tuple(dict.fromkeys(_ref(semantics, backend_type, kind, ident) for kind in kinds))
    if "interaction.reaction" in tags:
        target_type = semantics.value(data, "interaction.target_type")
        if target_type is not None:
            ident = semantics.value(data, "interaction.target_id")
            kind = REPLY if str(target_type) in semantics.labels("content.reply") else ROOT
            return () if ident is None else (_ref(semantics, backend_type, kind, ident),)
        ident = semantics.value(data, "content.id")
        return () if ident is None else (_ref(semantics, backend_type, ROOT, ident),)
    return ()


def resolve_ref(
    candidates: Sequence[ContentRef], known: Container[ContentRef]
) -> ContentRef | None:
    """The first candidate that is ``known`` content, else the first candidate (or None)."""
    return next((ref for ref in candidates if ref in known), candidates[0] if candidates else None)
