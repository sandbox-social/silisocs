"""Per-flow action filters: which catalog actions an agent's flow may execute.

``env.gm.components.resolve.params.flow_action_filters`` is a GM-owned resolve param:
the game master builds one :class:`FlowActionFilter` from it and binds it to whatever
resolve component serves the slot (built-in or custom), and hands the same check to
harness Tool Bridges, which execute during ``act`` (before resolve).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from omegaconf import DictConfig, ListConfig, OmegaConf

from silisocs.runtime.types import FINISH_TOKENS

_LOGGER = logging.getLogger(__name__)

DEFAULT_FLOW_TAG = "default"

_FINISH_TOKENS_LOWER = frozenset(token.lower() for token in FINISH_TOKENS)

FilterSpec = tuple[frozenset[str] | None, frozenset[str]]


def to_plain(value: Any) -> Any:
    """Materialize OmegaConf containers into plain Python structures."""
    if isinstance(value, (DictConfig, ListConfig)):
        return OmegaConf.to_container(value, resolve=True)
    return value


def _merge_overlapping_groups(groups: list[set[str]]) -> list[set[str]]:
    """Union-merge token groups that share any member.

    e.g. ``[{create_tweet, post}, {create_tweet}]`` -> ``[{create_tweet, post}]``.
    """
    merged: list[set[str]] = []
    for group in groups:
        current = set(group)
        overlapping = [existing for existing in merged if existing & current]
        for existing in overlapping:
            merged.remove(existing)
            current |= existing
        merged.append(current)
    return merged


def _alias_index(backend: Any) -> dict[str, frozenset[str]]:
    """Map each lowercased action token to its full synonym group.

    Folds together each backend descriptor's canonical and selectable names and the
    backend's declared ``action_aliases()`` groups (custom-mode verbs such as ``post``
    -> ``create_tweet``), union-merged so a filter written in either vocabulary matches.
    """
    groups: list[set[str]] = []
    all_actions = getattr(backend, "_all_actions", None)
    if callable(all_actions):
        for descriptor in all_actions():
            group = {
                str(name).strip().lower()
                for name in (descriptor.name, descriptor.selectable_name)
                if str(name).strip()
            }
            if group:
                groups.append(group)
    for source in ("action_aliases", "configured_action_aliases"):
        alias_fn = getattr(backend, source, None)
        if not callable(alias_fn):
            continue
        for raw_group in alias_fn():
            group = {str(name).strip().lower() for name in raw_group if str(name).strip()}
            if group:
                groups.append(group)
    index: dict[str, frozenset[str]] = {}
    for merged in _merge_overlapping_groups(groups):
        frozen = frozenset(merged)
        for token in merged:
            index[token] = frozen
    return index


class FlowActionFilter:
    """``{flow_tag: {enabled_actions, excluded_actions}}`` over a backend's vocabulary.

    Further-restricts (never widens) what an agent may execute, keyed by its flow (the
    ``default`` entry covers flows without their own). Finish tokens are always
    allowed so an open-ended turn can end. ``literal_tokens``: names outside the
    backend catalog are legitimate literal verbs (warned) instead of config typos
    (refused at build — a filter naming a nonexistent action can never match).
    """

    def __init__(
        self,
        raw: Any,
        *,
        backend: Any,
        agent_flow_tags: Mapping[str, str] | None = None,
        literal_tokens: bool = False,
    ) -> None:
        self._flow_tags = {
            str(name): str(flow) for name, flow in dict(to_plain(agent_flow_tags) or {}).items()
        }
        self._alias_index = _alias_index(backend)
        self._filters = self._build(raw, backend=backend, literal_tokens=literal_tokens)

    def flow_of(self, agent_name: str) -> str:
        return self._flow_tags.get(str(agent_name), DEFAULT_FLOW_TAG)

    def allows(self, agent_name: str, action_name: str) -> bool:
        """Return whether ``agent_name``'s flow permits ``action_name``."""
        flow = self.flow_of(agent_name)
        spec = self._filters.get(flow) or self._filters.get(DEFAULT_FLOW_TAG)
        norm = str(action_name).strip().lower()
        if spec is None or not norm or norm in _FINISH_TOKENS_LOWER:
            return True
        enabled, excluded = spec
        tokens = self._alias_index.get(norm, frozenset({norm}))
        if enabled is not None and tokens.isdisjoint(enabled):
            return False
        return not (tokens & excluded)

    def _expand(self, raw_names: Any, unknown: set[str]) -> frozenset[str] | None:
        if raw_names is None:
            return None
        raw_names = to_plain(raw_names)
        if isinstance(raw_names, str):
            raw_names = [raw_names]
        tokens: set[str] = set()
        for name in raw_names:
            norm = str(name).strip().lower()
            if not norm:
                continue
            group = self._alias_index.get(norm)
            if group is None:
                unknown.add(str(name).strip())
                tokens.add(norm)
            else:
                tokens |= group
        return frozenset(tokens)

    def _build(self, raw: Any, *, backend: Any, literal_tokens: bool) -> dict[str, FilterSpec]:
        raw = to_plain(raw)
        if not isinstance(raw, Mapping):
            raise ValueError(
                "flow_action_filters must be a mapping of "
                "flow_tag -> {enabled_actions, excluded_actions}."
            )
        unknown: set[str] = set()
        filters: dict[str, FilterSpec] = {}
        for flow, raw_spec in raw.items():
            flow_name = str(flow).strip()
            if not flow_name:
                raise ValueError("flow_action_filters contains an empty flow name.")
            spec = to_plain(raw_spec) or {}
            if not isinstance(spec, Mapping):
                raise ValueError(
                    f"flow_action_filters['{flow_name}'] must be a mapping of "
                    "{enabled_actions, excluded_actions}."
                )
            enabled = self._expand(spec.get("enabled_actions"), unknown)
            excluded = self._expand(spec.get("excluded_actions"), unknown) or frozenset()
            filters[flow_name] = (enabled, excluded)
        if unknown and not literal_tokens:
            raise ValueError(
                f"flow_action_filters reference action name(s) not declared on "
                f"backend {type(backend).__name__}: {sorted(unknown)}. "
                "A filter naming a nonexistent action can never match, so every "
                "action in that flow would be rejected for the whole run — "
                "check for typos."
            )
        if unknown:
            _LOGGER.warning(
                "flow_action_filters reference action name(s) not declared on backend %s: %s. "
                "Custom-mode verbs (e.g. 'post'/'like') are matched literally; check for typos.",
                type(backend).__name__,
                sorted(unknown),
            )
        return filters
