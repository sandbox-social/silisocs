"""How a backend's actions are offered and invoked: the catalog (with config aliases
and allow/deny filters), argument checking and coercion, dispatch under the state
lock, and the tool schemas / generic prompt derived from the catalog.

``ActionSurface`` is mixed into :class:`~silisocs.environments.backends.base.BackendApp`.
A backend author declares actions with ``@app_action`` and never overrides any of
this; ``action_aliases()`` is the one optional hook.
"""

from __future__ import annotations

import dataclasses
import threading
import typing
from collections.abc import Collection, Mapping, Sequence
from types import MappingProxyType
from typing import Any, Literal

import termcolor

from silisocs.environments.backends.actions import (
    ActionArgumentError,
    ActionDescriptor,
    ActionResult,
    _argument_problem,
    _class_action_descriptors,
    _param_to_json_schema,
    _parse_argument_text,
    _record_argument_parse_failure,
    is_action_rejection,
    record_unexpected_action_error,
)
from silisocs.environments.backends.event_log import _ACTION_LOG_SCOPES
from silisocs.environments.backends.event_semantics import resolve_event_semantics
from silisocs.exceptions import BackendError
from silisocs.runtime.types import FINISH_TOKENS, RUNTIME_AGENT_PARAM, SYSTEM_ACTOR

COLOR_TYPE = (
    Literal[
        "black",
        "grey",
        "red",
        "green",
        "yellow",
        "blue",
        "magenta",
        "cyan",
        "light_grey",
        "dark_grey",
        "light_red",
        "light_green",
        "light_yellow",
        "light_blue",
        "light_magenta",
        "light_cyan",
        "white",
    ]
    | None
)


# The closing block of a generic action prompt: the one format every generic agent writes.
GENERIC_OUTPUT_STYLE = (
    "[OUTPUT STYLE]",
    "Respond with EXACTLY ONE action using this format:",
    "ACTION: <action_name>",
    "<param_name>: <value>",
    "<param_name>: <value>",
)


class ActionSurface:
    """The action catalog, filters, aliases, invocation and schemas of a backend."""

    _log_color: COLOR_TYPE = "blue"
    # Config-applied state; class defaults so no subclass constructor has to set
    # them. Each setter assigns a new value, never mutates these shared defaults.
    _enabled_actions: Collection[str] | None = None
    _excluded_actions: Collection[str] = frozenset()
    # Canonical method name -> agent-facing names (the first is displayed).
    _action_aliases: Mapping[str, list[str]] = MappingProxyType({})

    if typing.TYPE_CHECKING:

        def description(self) -> str: ...

        def _log_action_event(self, source_user: str, label: str, data: dict[str, Any]) -> None: ...

        def _require_recorder(self) -> Any: ...

    @property
    def state_lock(self) -> threading.RLock:
        """Reentrant lock the framework holds around every action and generic ``observe()``.

        Created lazily so no subclass constructor has to change; backend authors
        never need to take it themselves.
        """
        lock = self.__dict__.get("_state_lock")
        if lock is None:
            lock = self.__dict__.setdefault("_state_lock", threading.RLock())
        return lock

    def _print(
        self,
        entry: str,
        emoji: str = "",
        color: COLOR_TYPE = None,
    ) -> None:
        formatted_entry = f"{emoji} {entry}" if emoji else entry
        print(termcolor.colored(formatted_entry, color or self._log_color))

    def actions(self) -> Sequence[ActionDescriptor]:
        """Return this app's callable actions."""
        actions = self._all_actions()
        if self._enabled_actions is not None:
            actions = [
                action
                for action in actions
                if self._action_matches_filter(action, self._enabled_actions)
            ]
        if self._excluded_actions:
            actions = [
                action
                for action in actions
                if not self._action_matches_filter(action, self._excluded_actions)
            ]
        return actions

    @classmethod
    def declared_action_catalog(cls) -> list[dict[str, Any]]:
        """Describe class-declared actions without constructing a backend.

        The read-only introspection seam for config editors and documentation
        generators: no instance exists, so config aliases and filters are absent.
        """
        return [
            _catalog_row(action) for action in _class_action_descriptors(typing.cast(type, cls))
        ]

    def _raw_actions(self) -> list[ActionDescriptor]:
        """Return all declared backend actions with their built-in names."""
        return list(_class_action_descriptors(typing.cast(type, type(self))))

    def _all_actions(self) -> list[ActionDescriptor]:
        """Return declared actions with config aliases applied (before filtering).

        When ``set_action_aliases`` has been configured, an action's displayed
        ``selectable_name`` is replaced by its first configured agent-facing name,
        so prompts/catalogs present the simplified vocabulary. The canonical
        method name and every configured alias still resolve (see
        ``configured_action_aliases`` and the resolve alias index).
        """
        actions = self._raw_actions()
        if not self._action_aliases:
            return actions
        applied: list[ActionDescriptor] = []
        for action in actions:
            names = self._action_aliases.get(action.name)
            applied.append(
                dataclasses.replace(action, selectable_name=names[0])
                if names and names[0] != action.selectable_name
                else action
            )
        return applied

    def set_action_aliases(self, aliases: Mapping[str, Any] | None) -> None:
        """Configure agent-facing names for backend actions (config-driven rename).

        ``aliases`` maps an existing action (referenced by its canonical method
        name or current selectable name) to either a single new agent-facing name
        (rename) or a list of names (the first is shown to agents; all are
        accepted by the parser). This lets scenario authors simplify the agent
        action vocabulary in YAML without editing backend code. Unknown actions,
        empty names, or names that collide with another action fail loudly.
        """
        if not aliases:
            self._action_aliases = {}
            return
        token_to_canonical: dict[str, str] = {}
        for action in self._raw_actions():
            for token in (action.name, action.selectable_name):
                normalized = str(token).strip().lower()
                if normalized:
                    token_to_canonical[normalized] = action.name
        resolved: dict[str, list[str]] = {}
        new_name_owner: dict[str, str] = {}
        for key, value in dict(aliases).items():
            canonical = token_to_canonical.get(str(key).strip().lower())
            if canonical is None:
                known = sorted({action.name for action in self._raw_actions()})
                raise ValueError(
                    f"action_aliases references unknown action {key!r}. Known actions: {known}."
                )
            names = [value] if isinstance(value, str) else list(value)
            names = [str(name).strip() for name in names if str(name).strip()]
            if not names:
                raise ValueError(f"action_aliases for {key!r} must provide at least one name.")
            self._validate_alias_names(names, canonical, token_to_canonical, new_name_owner)
            resolved[canonical] = names
        self._action_aliases = resolved

    @staticmethod
    def _validate_alias_names(
        names: list[str],
        canonical: str,
        token_to_canonical: dict[str, str],
        new_name_owner: dict[str, str],
    ) -> None:
        """Reject alias names that collide with another action; record ownership."""
        for name in names:
            low = name.lower()
            if token_to_canonical.get(low, canonical) != canonical:
                raise ValueError(f"action_aliases name {name!r} collides with another action.")
            if new_name_owner.get(low, canonical) != canonical:
                raise ValueError(f"action_aliases name {name!r} is assigned to multiple actions.")
            new_name_owner[low] = canonical

    def configured_action_aliases(self) -> list[set[str]]:
        """Return config-defined alias groups for the resolve/alias index.

        Each group unions an action's canonical name, its built-in selectable
        name, and every configured agent-facing alias, so the parser accepts any
        of them regardless of which one the prompt displays. Empty when no
        aliases are configured.
        """
        if not self._action_aliases:
            return []
        raw_by_name = {action.name: action for action in self._raw_actions()}
        groups: list[set[str]] = []
        for canonical, names in self._action_aliases.items():
            group = {canonical, *names}
            descriptor = raw_by_name.get(canonical)
            if descriptor is not None:
                group.add(descriptor.selectable_name)
            groups.append(group)
        return groups

    @staticmethod
    def _action_matches_filter(action: ActionDescriptor, names: Collection[str]) -> bool:
        return action.name in names or action.selectable_name in names

    def action_aliases(self) -> list[set[str]]:
        """Return groups of synonymous action tokens for per-flow filtering.

        Each group lists tokens that name the same logical action across the
        vocabularies an agent may emit — e.g. the custom-mode domain verb
        (``post``) and the canonical backend method (``create_tweet``). Per-flow
        action filters union these groups so a filter written in either
        vocabulary matches regardless of which synonym the agent uses. Backends
        with no synonyms (the default) return an empty list.
        """
        return []

    def read_actions(self) -> frozenset[str]:
        """Actions this backend declares as reads (its event semantics' ``reads`` role).

        A read changes no state; generic callers (a scripted harness, a dry run) ask
        this instead of guessing from action names.
        """
        return frozenset(resolve_event_semantics("", type(self)).roles.get("reads", ()))

    def action_catalog(self) -> list[dict[str, Any]]:
        """Describe the actions this configured backend offers (aliases and filters applied)."""
        return [_catalog_row(action) for action in self.actions()]

    def set_action_filters(
        self,
        *,
        enabled_actions: Collection[str] | None,
        excluded_actions: Collection[str] | None = None,
    ) -> None:
        """Configure backend action allow/deny lists.

        Action names may be canonical backend method names or selectable aliases.
        Unknown names and contradictory allow/deny filters fail loudly.
        """
        enabled = self._normalize_action_filter(enabled_actions)
        excluded = self._normalize_action_filter(excluded_actions) or set()

        self._validate_action_filter(enabled, "enabled")
        self._validate_action_filter(excluded, "excluded")

        if enabled is not None and excluded:
            conflicts = [
                action.selectable_name
                for action in self._all_actions()
                if self._action_matches_filter(action, enabled)
                and self._action_matches_filter(action, excluded)
            ]
            if conflicts:
                raise ValueError(
                    "Actions cannot be both enabled and excluded: " + ", ".join(sorted(conflicts))
                )

        self._enabled_actions = enabled
        self._excluded_actions = excluded

    @staticmethod
    def _normalize_action_filter(actions: Collection[str] | None) -> set[str] | None:
        if actions is None:
            return None
        return {str(name).strip() for name in actions if str(name).strip()}

    def _validate_action_filter(self, actions: set[str] | None, label: str) -> None:
        if actions is None:
            return
        all_action_names = {action.name for action in self._all_actions()} | {
            action.selectable_name for action in self._all_actions()
        }
        unknown = sorted(name for name in actions if name not in all_action_names)
        if unknown:
            available = ", ".join(sorted(all_action_names))
            raise ValueError(
                f"Unknown {label} action(s): "
                + ", ".join(unknown)
                + f". Available actions: {available}"
            )

    def _handle_action_invocation_error(
        self, action_name: str, exc: Exception, *, record_unexpected: bool
    ) -> str:
        """Format, print, and (optionally) record an action invocation error."""
        if record_unexpected:
            record_unexpected_action_error(action_name, exc)
        message = f"Error invoking action {action_name}: {exc}"
        self._print(message, color="red")
        return message

    def _coerce_arguments(
        self, action: ActionDescriptor, supplied: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Parse text values to their declared types; omitted optionals keep their defaults.

        An omitted, null, or empty optional argument is simply not passed, so the
        action method's own default applies. A text value that does not parse as
        its declared type is passed through raw and counted (the action still runs).
        """
        processed: dict[str, Any] = {}
        for param in action.parameters:
            value = supplied.get(param.name)
            if value is None or (value == "" and not param.required):
                continue
            if isinstance(value, str):
                try:
                    value = param.value_from_text(value)
                except Exception as exc:
                    _record_argument_parse_failure(action.name, param.name, value, exc)
            processed[param.name] = value
        return processed

    def _invoke(self, action: ActionDescriptor, processed: Mapping[str, Any]) -> tuple[bool, str]:
        """Dispatch a validated call; a rejection (see ``is_action_rejection``) is uncommitted.

        A backend no game master owns cannot act: that raises, never a soft refusal.
        """
        self._require_recorder()
        try:
            committed, message = self._dispatch_action(action, processed)
            return committed, message or ""
        except Exception as exc:
            return False, self._handle_action_invocation_error(
                action.name, exc, record_unexpected=not is_action_rejection(exc)
            )

    def _action_lookup(self) -> dict[str, ActionDescriptor]:
        lookup: dict[str, ActionDescriptor] = {}
        for action in self.actions():
            # Canonical name, displayed selectable name, and any extra configured
            # agent-facing aliases all dispatch to the same action.
            keys = {action.name, action.selectable_name}
            keys.update(self._action_aliases.get(action.name, ()))
            for key in keys:
                existing = lookup.get(key)
                if existing is not None and existing.name != action.name:
                    raise BackendError(
                        f"Action name collision in {type(self).__name__}: "
                        f"'{key}' maps to both '{existing.name}' and '{action.name}'. "
                        "Action names and selectable_names must be unique per backend."
                    )
                lookup[key] = action
        return lookup

    def canonical_action_name(self, action_name: str) -> str | None:
        """Return the canonical method name for any agent-facing action token.

        Resolves a displayed selectable name or configured alias back to the
        backend method name (used to normalize custom-mode action tokens before
        dispatch). Returns None when the token names no known action.
        """
        descriptor = self._action_lookup().get(str(action_name))
        return descriptor.name if descriptor is not None else None

    def invoke_action_by_name(self, action_name: str, args_text: str) -> str:
        """Invoke an action from generic-mode text (``param: value`` lines).

        The text twin of :meth:`invoke_action_detailed`: a malformed call (unknown
        action, missing or unexpected argument) raises ``ActionArgumentError`` or
        returns the unknown-action message, so the resolver can tell the agent.
        """
        action_map = self._action_lookup()
        if action_name not in action_map:
            available = ", ".join(sorted(action_map.keys()))
            return f"Unknown action '{action_name}'. Available actions: {available}"
        action = action_map[action_name]
        args = _parse_argument_text(args_text)
        self._print(f"Invoking action {action.name} with arguments {args}", color="yellow")
        problem = _argument_problem(action, args)
        if problem:
            raise ActionArgumentError(problem)
        return self._invoke(action, self._coerce_arguments(action, args))[1]

    def invoke_action_with_kwargs(self, action_name: str, args: dict[str, Any]) -> str:
        """The result-string view of :meth:`invoke_action_detailed`."""
        return self.invoke_action_detailed(action_name, args)[1]

    def invoke_action_detailed(self, action_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        """Invoke an action, returning ``(committed, result_string)``.

        ``ActionResult(committed=False)`` lets a backend report a rejected or
        idempotent call without raising; so does raising ``ValueError``. Plain
        return values are committed successes. Validation failures and raised
        exceptions return ``(False, message)``; only unexpected exception types
        count as ``backend_action_errors``.
        """
        action_map = self._action_lookup()
        if action_name not in action_map:
            available = ", ".join(sorted(action_map.keys()))
            return False, f"Unknown action '{action_name}'. Available actions: {available}"
        action = action_map[action_name]
        payload = dict(args or {})
        problem = _argument_problem(action, payload)
        if problem:
            return False, problem
        return self._invoke(action, self._coerce_arguments(action, payload))

    def _dispatch_action(
        self,
        descriptor: ActionDescriptor,
        processed: Mapping[str, Any],
    ) -> tuple[bool, str | None]:
        """Call one validated action and record a committed result exactly once.

        Runs under the backend state lock, so every action (native resolve, harness
        tool call, replay) and every framework ``observe()`` see consistent state.
        """
        # The auto-logged row is written under the same lock hold as the action, so
        # the log's order is the order state actually changed.
        with self.state_lock:
            scope = [False]
            # The scope stays open while this action's own automatic row is written,
            # so that row marks this action (not an enclosing one) as logged.
            token = _ACTION_LOG_SCOPES.set((*_ACTION_LOG_SCOPES.get(), (id(self), scope)))
            try:
                raw = getattr(self, descriptor.name)(**processed)
                committed: bool
                message: str | None
                extra: Mapping[str, Any] | None
                if isinstance(raw, ActionResult):
                    committed, message, extra = raw.committed, raw.message, raw.data
                else:
                    committed, message, extra = True, None if raw is None else str(raw), None

                if committed and descriptor.log and not scope[0]:
                    data = {
                        key: value
                        for key, value in processed.items()
                        if key != RUNTIME_AGENT_PARAM and value is not None
                    }
                    data.update(dict(extra or {}))
                    if "message" not in data:
                        data["message"] = message
                    source_user = str(processed.get(RUNTIME_AGENT_PARAM) or SYSTEM_ACTOR)
                    self._log_action_event(source_user, descriptor.log_as, data)
            finally:
                _ACTION_LOG_SCOPES.reset(token)
            return committed, message

    def action_accepts_param(self, action_name: str, parameter_name: str) -> bool:
        """Return whether an action accepts the named parameter.

        Used to decide whether to inject the runtime-owned actor argument
        (``agent_name``) into a call: the backend owns its action metadata, so both the
        resolve components and the harness Tool Bridge ask it rather than re-deriving.
        Accepts any name the action dispatches under, configured aliases included.
        """
        action = self._action_lookup().get(action_name)
        return action is not None and any(
            param.name == parameter_name for param in action.parameters
        )

    def generate_generic_action_prompt(self) -> str:
        """Build a call-to-action prompt auto-generated from @app_action methods.

        Used when action_mode='generic'.  The LLM must respond in the format::

            ACTION: <action_name>
            <param>: <value>
            <param>: <value>
        """
        description = str(self.description() or "").strip()
        lines = [description] if description else []
        lines += ["", "Available actions:", *self.generic_action_lines(), "", *GENERIC_OUTPUT_STYLE]
        return "\n".join(lines)

    def generic_action_lines(self, *, prefix: str = "", include_finish: bool = True) -> list[str]:
        """The generic prompt's entry for each action, its name prefixed by ``prefix``.

        A game master of several backends lists each backend's actions under its own
        ``<backend>__`` prefix and the shared FINISHED control action once.
        """
        lines: list[str] = []
        for action in self.actions():
            if not include_finish and action.selectable_name.upper() in FINISH_TOKENS:
                continue
            params_desc = ", ".join(
                f"{p.name} ({'required' if p.required else 'optional'}, {p.kind})"
                for p in action.agent_visible_parameters
            )
            lines.append(f"  {prefix}{action.selectable_name}({params_desc})")
            lines.append(f"    {action.description.strip()}")
        return lines

    def generate_tool_schemas(self) -> list[dict]:
        """Return OpenAI-compatible tool schemas for all @app_action methods.

        Used when resolve mode is 'tool_calling'.
        """
        schemas = []
        for action in self.actions():
            properties: dict[str, Any] = {}
            required: list[str] = []
            for param in action.agent_visible_parameters:
                prop = _param_to_json_schema(param)
                if param.description:
                    prop = dict(prop, description=param.description)
                properties[param.name] = prop
                if param.required:
                    required.append(param.name)
            schemas.append(
                {
                    "type": "function",
                    "function": {
                        "name": action.selectable_name,
                        "description": action.description.strip(),
                        "parameters": {
                            "type": "object",
                            "properties": properties,
                            "required": required,
                        },
                    },
                }
            )
        return schemas


def _catalog_row(action: ActionDescriptor) -> dict[str, Any]:
    """One action's catalog entry: names, description, agent-visible parameters, log/tags."""
    return {
        "name": action.name,
        "selectable_name": action.selectable_name,
        "description": action.description.strip(),
        "parameters": [
            {
                "name": parameter.name,
                "required": parameter.required,
                "kind": str(parameter.kind),
                "description": parameter.description,
            }
            for parameter in action.agent_visible_parameters
        ],
        "log": action.log,
        "log_as": action.log_as,
        "tags": list(action.tags),
        "fields": {name: list(paths) for name, paths in action.fields.items()},
    }
