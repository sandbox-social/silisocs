"""Native action-prompt components for game masters."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from silisocs.environments.gm.components.base import ActionPromptComponent
from silisocs.runtime.types import (
    ACTION_FORMAT_KEY,
    TOOL_MODE_KEY,
    TOOLS_KEY,
    ActionFormat,
    ActionSpec,
    OutputType,
    flow_of,
)


def format_action_prompt(prompt: str, agent_name: str) -> str:
    """Substitute ``{name}`` in a prompt template with the acting agent's name."""
    escaped = str(prompt or "").replace("{", "{{").replace("}", "}}")
    escaped = escaped.replace("{{name}}", "{name}")
    try:
        return escaped.format(name=agent_name)
    except (KeyError, ValueError):
        return escaped.replace("{{", "{").replace("}}", "}")


class DefaultActionPromptComponent(ActionPromptComponent):
    """Build typed action specs from a prompt template and backend tool schemas.

    A TEXT prompt, or a TOOL_CALLS spec carrying the backend's tool schemas when
    tool-calling is enabled. Harness agents need nothing here: the game master binds
    their per-turn Tool Bridge onto whatever spec the action-prompt component returns.
    """

    def __init__(  # noqa: PLR0913 - one config-backed component slot
        self,
        *,
        backend: Any | None = None,
        context: Any | None = None,
        action_prompt_template: str = "",
        action_prompt: str | None = None,
        output_style: str | None = None,
        compile_prompt: Callable[[str, str], str] | None = None,
        agent_prompt_templates: Mapping[str, str] | None = None,
        flow_prompt_templates: Mapping[str, str] | None = None,
        enable_tool_calling: bool = False,
        tool_calling_mode: str = "single",
    ) -> None:
        super().__init__()
        self._backend = backend
        if action_prompt and compile_prompt is not None:
            # This slot's own text, with the additions the game master's template
            # has (for the primary slot the two are the same text).
            action_prompt_template = compile_prompt(str(action_prompt), str(output_style or ""))
        elif not action_prompt_template and action_prompt:
            action_prompt_template = str(action_prompt)
            if output_style:
                action_prompt_template = f"{action_prompt_template}\n\n{output_style}"
        self._action_prompt_template = str(action_prompt_template or "")
        self._agent_prompt_templates = {
            str(name): str(prompt) for name, prompt in dict(agent_prompt_templates or {}).items()
        }
        self._flow_prompt_templates = {
            str(flow): str(prompt) for flow, prompt in dict(flow_prompt_templates or {}).items()
        }
        self._agent_flow_tags = dict(getattr(context, "agent_flow_tags", {}) or {})
        self._enable_tool_calling = bool(enable_tool_calling)
        self._tool_calling_mode = str(tool_calling_mode or "single").strip()

    def _prompt_template(self, agent_name: str) -> str:
        if agent_name in self._agent_prompt_templates:
            return self._agent_prompt_templates[agent_name]
        flow = flow_of(self._agent_flow_tags, agent_name)
        return self._flow_prompt_templates.get(flow, self._action_prompt_template)

    def action_prompt(self, agent_name: str) -> ActionSpec:
        """Return one agent's action spec."""
        extra_args: dict[str, Any] = {}
        if (
            self._enable_tool_calling
            and self._backend is not None
            and hasattr(self._backend, "generate_tool_schemas")
        ):
            tool_schemas = list(self._backend.generate_tool_schemas() or [])
            if tool_schemas:
                extra_args[TOOLS_KEY] = tool_schemas
                extra_args[TOOL_MODE_KEY] = self._tool_calling_mode
                extra_args[ACTION_FORMAT_KEY] = ActionFormat.TOOL_CALLING
        return ActionSpec(
            prompt=format_action_prompt(self._prompt_template(agent_name), agent_name),
            output_type=OutputType.TOOL_CALLS if extra_args.get(TOOLS_KEY) else OutputType.TEXT,
            extra_args=extra_args,
        )
