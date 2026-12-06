"""Fixed-action native agent with sequence support.

A lightweight agent type that does not call an LLM. It executes
predetermined actions with support for:

- Action sequences keyed by episode
- Episode-ordered plan execution with cursors
- Optional JSON/YAML plan-file loading

This agent is useful for deterministic tests and scripted scenarios.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, ClassVar

import yaml

from silisocs.agents.base_agent import Agent
from silisocs.runtime.language_models import LanguageModel, NoLanguageModel
from silisocs.runtime.language_models.tool_schemas import fill_required_args, find_tool_schema
from silisocs.runtime.types import (
    ACTION_FORMAT_KEY,
    TOOLS_KEY,
    ActionFormat,
    ActionOutput,
    OutputType,
    ToolCall,
)


def _parse_episode_number(observation: str) -> int | None:
    # Only a line-leading episode marker (the observe component's "EPISODE: N"
    # header) is authoritative; post IDs, scores, or a post that merely mentions
    # "episode 5" must not change deterministic episode progression.
    """Parse the explicit episode number from an observation string, or None."""
    match = re.search(
        r"^\s*episode\b\s*[:#-]?\s*(\d+)\b", observation or "", re.IGNORECASE | re.MULTILINE
    )
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _episode_index(raw: Any, *, where: str) -> int:
    """Coerce a plan entry's ``episode`` to an int, raising on anything else.

    Defaulting a malformed value to 0 silently reschedules the action to the
    very first step, which is indistinguishable from an intentional step-0
    action in the logs.
    """
    if raw is None:
        return 0
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError(f"{where} has a non-numeric `episode`: {raw!r}.")
    try:
        episode = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{where} has a non-numeric `episode`: {raw!r}.") from exc
    if episode < 0:
        raise ValueError(f"{where} has a negative `episode`: {episode}.")
    return episode


#: Plan-item args the ``parsed_action`` text format carries (every other key raises).
PARSED_ACTION_ARG_KEYS: frozenset[str] = frozenset({"content", "target_id", "reasoning"})


def plan_from_action_list(
    actions: Any, *, where: str = "fixed_action.actions"
) -> dict[int, list[dict[str, Any]]]:
    """Group a fixed-action list (a rendered ``fixed_action.actions``) into an episode plan.

    An ``{action, args}`` entry becomes a plan item whose ``tool_kwargs`` are its
    ``args`` (minus ``episode``) verbatim; ``content``/``target_id``/``reasoning``
    args also fill the parsed text format, which raises at format time on any other
    arg key (it has no field to carry it). An entry already carrying ``action_type`` is
    a plan item as-is. Every rejection raises rather than dropping the entry: a
    plan that silently loses an action produces a run that looks fine and does the
    wrong thing.
    """
    if actions is None:
        return {}
    if not isinstance(actions, list):
        raise ValueError(f"{where} must be a list of action entries; got {type(actions).__name__}.")

    plan: dict[int, list[dict[str, Any]]] = {}
    for index, item in enumerate(actions):
        entry = f"{where}[{index}]"
        if not isinstance(item, Mapping):
            raise ValueError(f"{entry} must be a mapping; got {type(item).__name__}.")
        if "action_type" in item:
            episode = _episode_index(item.get("episode"), where=entry)
            plan.setdefault(episode, []).append(dict(item))
            continue

        action_name = str(item.get("action", "")).strip()
        if not action_name:
            raise ValueError(
                f"{entry} declares neither `action` nor `action_type`; every "
                "fixed-action entry must name the backend action to invoke."
            )
        args = item.get("args") or {}
        if not isinstance(args, Mapping):
            raise ValueError(f"{entry}.args must be a mapping; got {type(args).__name__}.")
        episode = _episode_index(item.get("episode", args.get("episode")), where=entry)
        plan.setdefault(episode, []).append(
            {
                "action_type": action_name,
                "target_id": str(args.get("target_id", "") or ""),
                "content": str(args.get("content", "") or ""),
                "reasoning": str(args.get("reasoning", "Fixed action set item.") or ""),
                "tool_kwargs": {
                    str(key): value for key, value in args.items() if str(key) != "episode"
                },
            }
        )
    return plan


class FixedAgent(Agent):
    """Runtime agent implementing observe/act with deterministic action sequences.

    Uses an episode-keyed dict action plan format (``action_type`` is the backend's
    own action name, emitted verbatim; ``content``/``target_id`` fill the action's
    text and id arguments, or ``tool_kwargs`` gives a tool call's arguments exactly)::

        fixed_action_plan:
          1:  # Episode 1
            - action_type: <backend action>
              content: "First message"
            - action_type: FINISHED
          2:  # Episode 2
            - action_type: <backend action>
              tool_kwargs: {<param>: <value>}

    The persona pipeline passes a class's rendered ``fixed_action`` block instead
    (``{actions: [{action, args}], on_exhaustion}``); the agent turns it into the
    same plan (:func:`plan_from_action_list`), and ``on_exhaustion: finish`` emits
    FINISHED once each episode's actions run out. Subclasses inherit this handling.

    The output shape follows ``action_output_mode``; ``auto`` (default) writes the
    format the acting GM stamped into ``ActionSpec.extra_args[ACTION_FORMAT_KEY]``
    (tool calls for a tool-call spec; the ``parsed_action`` block when unstamped).

    It declares ``wants_episode_observation``, so every game master observes it with
    the bare ``EPISODE: <n>`` line its plan is keyed by, and ``reads_action_prompt =
    False``: its plan, not the prompt text, names its actions.
    """

    wants_episode_observation: ClassVar[bool] = True
    reads_action_prompt: ClassVar[bool] = False

    def __init__(
        self,
        *,
        model: LanguageModel | None = None,
        name: str = "FixedAgent",
        seed_post: str = "",
        fixed_action_plan: Mapping[Any, Any] | None = None,
        fixed_action_plan_file: str = "",
        fixed_action: Mapping[str, Any] | None = None,
        action_output_mode: str = "auto",
        advance_without_episode_observation: bool = True,
        advance_episode_on_non_episode_observation: bool = False,
        emit_finished_on_episode_end: bool = False,
        finished_action_name: str = "FINISHED",
        initial_episode: int = 0,
        action_aliases: Mapping[str, Any] | None = None,
    ) -> None:
        """Initialize the fixed agent with its scripted action plan and options."""
        super().__init__(model or NoLanguageModel())
        self._agent_name = str(name or "FixedAgent")
        self.seed_post = str(seed_post or "")
        self._current_episode = int(initial_episode or 0)
        self._episode_cursors: dict[int, int] = {}
        self._episodes_finished_emitted: set[int] = set()
        # Sticky: once any observation carried an episode marker, the run drives
        # episodes explicitly, so marker-less resolve feedback must not let the
        # plan auto-advance into the next episode mid-step.
        self._episode_markers_seen = False

        self._action_output_mode = str(action_output_mode or "auto").strip()
        self._advance_without_episode_observation = bool(advance_without_episode_observation)
        self._advance_episode_on_non_episode_observation = bool(
            advance_episode_on_non_episode_observation
        )
        self._emit_finished_on_episode_end = bool(emit_finished_on_episode_end) or (
            str((fixed_action or {}).get("on_exhaustion", "")).strip().lower()
            in {"finish", "finished"}
        )
        self._finished_action_name = str(finished_action_name or "FINISHED").strip() or "FINISHED"

        # Optional mapping for output-mode-specific action names. Without one, plan
        # verbs are emitted verbatim: the backend canonicalises its own verbs/aliases.
        aliases = action_aliases or {}
        self._action_aliases: dict[str, dict[str, str]] = {str(fmt): {} for fmt in ActionFormat}
        if isinstance(aliases, Mapping):
            for mode_key in self._action_aliases:
                raw_mode_aliases = aliases.get(mode_key, {})
                if isinstance(raw_mode_aliases, Mapping):
                    self._action_aliases[mode_key] = {
                        str(k).strip().upper(): str(v).strip()
                        for k, v in raw_mode_aliases.items()
                        if str(k).strip() and str(v).strip()
                    }

        plan_file = str(fixed_action_plan_file or "").strip()
        sources = [
            label
            for label, given in (
                ("fixed_action_plan", fixed_action_plan not in (None, {})),
                ("fixed_action_plan_file", bool(plan_file)),
                ("fixed_action", fixed_action is not None),
            )
            if given
        ]
        if len(sources) > 1:
            raise ValueError(
                f"Provide only one of {' / '.join(sources)} for fixed entities "
                "(fixed_action_plan, fixed_action_plan_file, or a fixed_action block)."
            )
        plan: Any = fixed_action_plan
        if plan_file:
            plan = self._load_action_plan_from_file(plan_file)
        elif fixed_action is not None:
            plan = plan_from_action_list(
                fixed_action.get("actions", []), where="fixed_action.actions"
            )
        if plan is None:
            plan = {}
        self._actions_by_episode = self._normalize_action_plan(plan)
        self._episode_order = sorted(self._actions_by_episode.keys())

    @property
    def name(self) -> str:
        """Return the agent's display name."""
        return self._agent_name

    def observe(self, observation: str) -> None:
        """Update the current episode from the observation's episode marker."""
        parsed = _parse_episode_number(observation)
        if parsed is None:
            if self._advance_episode_on_non_episode_observation:
                self._current_episode += 1
        else:
            self._episode_markers_seen = True
            self._current_episode = parsed

    def _load_action_plan_from_file(self, plan_file: str) -> Any:
        """Load fixed_action_plan from a JSON or YAML file."""
        path = Path(plan_file)
        if not path.exists():
            raise ValueError(f"fixed_action_plan_file does not exist: {plan_file}")

        suffix = path.suffix.lower()
        try:
            if suffix == ".json":
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            if suffix in {".yaml", ".yml"}:
                with open(path, encoding="utf-8") as f:
                    return yaml.safe_load(f)
        except Exception as exc:
            raise ValueError(f"Failed to load fixed_action_plan_file '{plan_file}': {exc}") from exc

        raise ValueError(
            f"fixed_action_plan_file must be a .json, .yaml, or .yml file: {plan_file}"
        )

    def _normalize_action_plan(self, plan: Any) -> dict[int, list[dict[str, Any]]]:
        """Validate and normalize fixed_action_plan to dict[episode, actions]."""
        actions_by_episode: dict[int, list[dict[str, Any]]] = {}

        if not isinstance(plan, Mapping):
            raise ValueError(
                "fixed_action_plan must be an episode-keyed dict, e.g. {0: [{action_type: ...}]}"
            )

        for ep, actions in plan.items():
            try:
                episode_int = int(ep)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid episode key in fixed_action_plan: {ep!r}") from exc

            if not isinstance(actions, list):
                raise ValueError(f"fixed_action_plan[{ep!r}] must be a list of action dicts")

            normalized_actions = [dict(a) for a in actions if isinstance(a, Mapping)]
            if len(normalized_actions) != len(actions):
                raise ValueError(f"fixed_action_plan[{ep!r}] contains non-dict action entries")
            if any(not str(a.get("action_type") or "").strip() for a in normalized_actions):
                raise ValueError(
                    f"fixed_action_plan[{ep!r}] has an entry without an `action_type`; every "
                    "entry must name the backend action to take."
                )

            if normalized_actions:
                actions_by_episode[episode_int] = normalized_actions

        return actions_by_episode

    def _next_known_episode(self, current_episode: int) -> int | None:
        """Return the smallest configured episode after the current one, or None."""
        if not self._episode_order:
            return None
        for episode in self._episode_order:
            if episode > current_episode:
                return episode
        return None

    def _finished_action_item(self, reason: str = "Finished action episode") -> dict[str, Any]:
        """Build a FINISHED action item carrying the given reason."""
        return {
            "action_type": self._finished_action_name,
            "target_id": "",
            "content": "",
            "reasoning": reason,
        }

    def _next_action_item(self) -> dict[str, Any]:
        """Get the next action to execute, advancing episodes deterministically."""
        if not self._actions_by_episode:
            return self._finished_action_item("No configured fixed actions.")

        # If current episode has no configured actions, try advancing deterministically.
        if self._current_episode not in self._actions_by_episode:
            next_episode = self._next_known_episode(self._current_episode)
            if next_episode is None:
                return self._finished_action_item("Finished action episode")
            self._current_episode = next_episode

        episode_items = self._actions_by_episode.get(self._current_episode, [])
        idx = self._episode_cursors.get(self._current_episode, 0)
        if idx < len(episode_items):
            self._episode_cursors[self._current_episode] = idx + 1
            return dict(episode_items[idx])

        # Episode exhausted: optionally emit FINISHED once for this episode.
        if (
            self._emit_finished_on_episode_end
            and self._current_episode not in self._episodes_finished_emitted
        ):
            self._episodes_finished_emitted.add(self._current_episode)
            return self._finished_action_item(f"Finished action episode {self._current_episode}")

        # Move to next episode when observations do not provide explicit episode IDs.
        can_auto_advance = (
            self._advance_without_episode_observation and not self._episode_markers_seen
        )
        if can_auto_advance:
            next_episode = self._next_known_episode(self._current_episode)
            if next_episode is not None:
                self._current_episode = next_episode
                return self._next_action_item()

        # Plans are terminal: do not cycle back to earlier episodes.
        return self._finished_action_item("Finished action episode")

    def _effective_action_output_mode(self, action_spec: Any) -> str:
        """The configured output mode, else the format the acting GM stamped on the spec."""
        mode = str(self._action_output_mode or "auto").strip().lower()
        if mode and mode != "auto":
            return mode
        if getattr(action_spec, "output_type", None) == OutputType.TOOL_CALLS:
            return ActionFormat.TOOL_CALLING
        extra_args = getattr(action_spec, "extra_args", None) or {}
        return str(extra_args.get(ACTION_FORMAT_KEY) or ActionFormat.PARSED_ACTION)

    def _mode_adjusted_action_name(self, action_name: str, mode: str) -> str:
        """Map an action name to its configured mode-specific alias, else keep it verbatim."""
        raw = str(action_name).strip()
        if raw.upper() == self._finished_action_name.upper():
            return self._finished_action_name
        return self._action_aliases.get(mode, {}).get(raw.upper(), raw)

    def _tool_call_arguments(
        self,
        action_name: str,
        action_spec: Any,
        item: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Tool-call arguments: the plan's ``tool_kwargs``, else filled from the offered schema.

        Without explicit ``tool_kwargs`` the named tool's required parameters are
        filled from the plan's ``content`` (free-text parameters) and ``target_id``
        (id/target parameters and other typed ones; see ``fill_required_args``). The finished action takes no arguments.
        """
        if action_name.upper() == self._finished_action_name.upper():
            return {}
        tool_kwargs = item.get("tool_kwargs")
        if isinstance(tool_kwargs, Mapping) and tool_kwargs:
            return {str(key): value for key, value in tool_kwargs.items() if str(key).strip()}
        tools = (getattr(action_spec, "extra_args", None) or {}).get(TOOLS_KEY) or []
        schema = find_tool_schema(tools, action_name)
        if schema is None:
            return {}  # not offered: resolve reports the unknown tool
        return fill_required_args(
            schema,
            text=str(item.get("content", "") or ""),
            target=str(item.get("target_id", "") or ""),
        )

    @staticmethod
    def _reject_uncarried_args(action_name: str, item: Mapping[str, Any]) -> None:
        """Raise when a plan item's args hold keys the parsed text format cannot carry.

        The ``parsed_action`` text format reads only :data:`PARSED_ACTION_ARG_KEYS`;
        any other arg would otherwise vanish and the action would run with an empty
        field instead of the scripted value.
        """
        tool_kwargs = item.get("tool_kwargs")
        if not isinstance(tool_kwargs, Mapping):
            return
        dropped = sorted(str(key) for key in tool_kwargs if str(key) not in PARSED_ACTION_ARG_KEYS)
        if dropped:
            raise ValueError(
                f"Fixed action {action_name!r} has args {dropped} that the parsed_action "
                f"text format cannot carry: it reads only {sorted(PARSED_ACTION_ARG_KEYS)}. "
                "Rename the args to those fields (e.g. the action's text as `content`, "
                "the id it acts on as `target_id`), or run this agent under a "
                "tool-calling or generic action format, which passes args verbatim."
            )

    def _format_action(
        self, *, mode: str, action_name: str, action_spec: Any, item: Mapping[str, Any]
    ) -> ActionOutput:
        """Format a plan item into the output payload for the given mode."""
        target_id = str(item.get("target_id", "") or "")
        content = str(item.get("content", "") or "")
        reasoning = str(item.get("reasoning", "Fixed action agent response.") or "")
        if mode == ActionFormat.TOOL_CALLING:
            payload = self._tool_call_arguments(action_name, action_spec, item)
            return ActionOutput.from_tool_calls([ToolCall(action_name, payload)])

        if mode == ActionFormat.GENERIC_ACTION:
            # Every "<param>: <value>" line is an action argument, so no reasoning line:
            # an action without a ``reasoning`` parameter would reject the call.
            lines = [f"ACTION: {action_name}"]
            tool_kwargs = item.get("tool_kwargs")
            if isinstance(tool_kwargs, Mapping) and tool_kwargs:
                lines.extend(f"{key}: {value}" for key, value in tool_kwargs.items())
            else:
                lines.extend(
                    f"{key}: {value}"
                    for key, value in (("target_id", target_id), ("content", content))
                    if value
                )
            return ActionOutput.from_text("\n".join(lines))

        self._reject_uncarried_args(action_name, item)
        return ActionOutput.from_text(
            f"ACTION TYPE: {action_name}\n"
            f"TARGET ID: {target_id}\n"
            f"CONTENT: {content}\n"
            f"REASONING: {reasoning}"
        )

    def act(self, action_spec: Any) -> ActionOutput:
        """Produce the next scripted action formatted for the active output mode."""
        if getattr(action_spec, "tag", None) == "seed_post":
            # A scripted agent never improvises a seed post: it offers its configured
            # ``seed_post`` (empty = none) without consuming a plan item.
            return ActionOutput.from_text(self.seed_post)
        item = self._next_action_item()
        mode = self._effective_action_output_mode(action_spec)
        raw_action_type = str(item["action_type"]).strip()
        action_name = self._mode_adjusted_action_name(raw_action_type, mode)
        return self._format_action(
            mode=mode, action_name=action_name, action_spec=action_spec, item=item
        )

    async def act_async(self, action_spec: Any) -> ActionOutput:
        """Run the scripted (pure-computation, non-blocking) ``act`` directly on
        the event loop — no helper-thread hop needed.
        """
        return self.act(action_spec)

    def get_state(self) -> dict[str, Any]:
        """Return serializable state for checkpointing."""
        return {
            "current_episode": self._current_episode,
            "episode_cursors": dict(self._episode_cursors),
            "episodes_finished_emitted": sorted(self._episodes_finished_emitted),
            "episode_markers_seen": self._episode_markers_seen,
        }

    def set_state(self, state: dict[str, Any]) -> None:
        """Restore state from checkpoint."""
        if state:
            self._current_episode = state.get("current_episode", self._current_episode)
            # Episode keys are ints, but a JSON checkpoint round-trip stringifies
            # mapping keys; coerce back so lookups by the int episode index hit.
            self._episode_cursors = {
                int(k): int(v) for k, v in dict(state.get("episode_cursors", {})).items()
            }
            emitted = state.get("episodes_finished_emitted", [])
            self._episodes_finished_emitted = {
                int(v) for v in emitted if isinstance(v, int) or str(v).isdigit()
            }
            # ``last_observation_had_episode``: the pre-sticky key in older checkpoints.
            self._episode_markers_seen = bool(
                state.get("episode_markers_seen", state.get("last_observation_had_episode"))
            )
