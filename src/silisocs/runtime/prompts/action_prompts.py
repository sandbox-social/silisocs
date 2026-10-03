"""Action-prompt text compilation (pure text; config reading lives in construction)."""

from __future__ import annotations

from dataclasses import dataclass

ACT_NUM_MARKER = "[ActNum]"
OUTPUT_STYLE_MARKER = "[OUTPUT STYLE]"
SINGLE_STEP_PROMPT_LINE = "Only take one action in this step"
MULTI_TOOL_CALLING_PROMPT_LINE = (
    "You are allowed to output multiple tool calls to take a batch of actions "
    "(if/as appropriate). If multiple tool calls, actions will be executed "
    "in sequence of calls."
)


@dataclass(frozen=True)
class PromptAdditions:
    """PromptAdditions."""

    add_action_count_guidance: bool = True


def split_output_style_sections(action_prompt: str) -> tuple[str, str, bool]:
    """Split a prompt at the output-style marker into (head, style, found) parts."""
    raw = str(action_prompt or "")
    if OUTPUT_STYLE_MARKER not in raw:
        return raw.strip(), "", False
    head, tail = raw.split(OUTPUT_STYLE_MARKER, 1)
    return head.strip(), tail.strip(), True


def action_guidance_line(tool_calling_mode: str) -> str:
    """Return the action-count guidance line for the given tool-calling mode."""
    if str(tool_calling_mode or "none").strip().lower() == "multi":
        return MULTI_TOOL_CALLING_PROMPT_LINE
    return SINGLE_STEP_PROMPT_LINE


def compile_action_prompt(
    *,
    base_prompt: str,
    output_style: str,
    tool_calling_mode: str,
    additions: PromptAdditions,
) -> str:
    """Compile prompt fragments into one action prompt.

    Output-style guidance is always stripped when tool-calling is enabled.
    """
    tool_calling_enabled = str(tool_calling_mode or "none").strip().lower() in {"single", "multi"}
    prompt_head, inline_output_style, has_inline_marker = split_output_style_sections(base_prompt)
    sections: list[str] = [prompt_head] if prompt_head else []

    if additions.add_action_count_guidance:
        sections.append(f"{ACT_NUM_MARKER}\n{action_guidance_line(tool_calling_mode)}")

    # Output-style guidance is automatic in non-tool-calling mode.
    if not tool_calling_enabled:
        final_output_style = str(output_style or "").strip() or inline_output_style
        if final_output_style:
            sections.append(f"{OUTPUT_STYLE_MARKER}\n{final_output_style}")
        elif has_inline_marker:
            sections.append(OUTPUT_STYLE_MARKER)

    return "\n\n".join(section for section in sections if section)
