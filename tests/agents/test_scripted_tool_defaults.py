"""Scripted callers (FixedAgent, scripted model, fake harness) ask the offered tools.

No backend's tool or parameter names are hard-coded: default arguments come from the
schemas the GM offered, and the text format comes from the GM's stamped action format.
"""

from __future__ import annotations

from typing import Any

import pytest

from silisocs.agents.fixed import FixedAgent
from silisocs.environments.backends.base import BackendApp, app_action
from silisocs.environments.gm.components.action_prompt import DefaultActionPromptComponent
from silisocs.environments.gm.components.base import ActionPromptComponent
from silisocs.environments.gm.game_master import ComponentGameMaster
from silisocs.runtime.language_models.base import InvalidResponseError
from silisocs.runtime.language_models.scripted import ScriptedLanguageModel
from silisocs.runtime.language_models.tool_schemas import fill_required_args, find_tool_schema
from silisocs.runtime.types import ACTION_FORMAT_KEY, ActionFormat, ActionSpec, OutputType


def _tool(name: str, **params: str) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "parameters": {
                "type": "object",
                "properties": {key: {"type": t} for key, t in params.items()},
                "required": list(params),
            },
        },
    }


TOOLS = [
    _tool("attach", item_id="integer", note="string"),
    _tool("announce", headline="string"),
    _tool("FINISHED"),
]


def _tool_spec(tools: list[dict[str, Any]] = TOOLS) -> ActionSpec:
    return ActionSpec(
        prompt="act",
        output_type=OutputType.TOOL_CALLS,
        extra_args={"tools": tools, "tool_mode": "single"},
    )


def test_fill_required_args_text_for_strings_target_for_ids() -> None:
    schema = find_tool_schema(TOOLS, "attach")
    assert schema is not None
    assert fill_required_args(schema, text="hi", target="7") == {"item_id": "7", "note": "hi"}
    # Missing values are omitted, never invented.
    assert fill_required_args(schema, text="hi") == {"note": "hi"}
    assert find_tool_schema(TOOLS, "finished") is TOOLS[2]  # case-insensitive fallback


def test_fixed_agent_fills_offered_schema_and_emits_verb_verbatim() -> None:
    agent = FixedAgent(
        name="A",
        fixed_action_plan={
            0: [
                {"action_type": "attach", "target_id": "3", "content": "note"},
                {"action_type": "announce", "tool_kwargs": {"headline": "exact"}},
                {"action_type": "finished"},
            ]
        },
    )
    calls = [agent.act(_tool_spec()).tool_calls[0] for _ in range(3)]
    assert [(c.name, dict(c.arguments)) for c in calls] == [
        ("attach", {"item_id": "3", "note": "note"}),
        ("announce", {"headline": "exact"}),
        ("FINISHED", {}),
    ]


def test_fixed_agent_reads_the_stamped_format_not_the_prompt() -> None:
    plan = {0: [{"action_type": "announce", "tool_kwargs": {"headline": "h"}}]}
    stamped = ActionSpec(
        prompt="ACTION TYPE: anything",  # prompt text is never sniffed
        output_type=OutputType.TEXT,
        extra_args={ACTION_FORMAT_KEY: ActionFormat.GENERIC_ACTION},
    )
    text = FixedAgent(name="A", fixed_action_plan=plan).act(stamped).text
    assert text.startswith("ACTION: announce\nheadline: h")

    # Unstamped means parsed_action, whose text format has no field for `headline`:
    # it raises instead of running `announce` with an empty CONTENT.
    unstamped = ActionSpec(prompt="Respond with EXACTLY ONE action\nACTION:")
    with pytest.raises(ValueError, match="parsed_action text format cannot carry"):
        FixedAgent(name="A", fixed_action_plan=plan).act(unstamped)
    carried = {0: [{"action_type": "announce", "content": "h"}]}
    text = FixedAgent(name="A", fixed_action_plan=carried).act(unstamped).text
    assert text.startswith("ACTION TYPE: announce")


def test_fixed_agent_plan_entries_must_name_an_action() -> None:
    with pytest.raises(ValueError, match="action_type"):
        FixedAgent(name="A", fixed_action_plan={0: [{"content": "no verb"}]})


class _BareActionPrompt(ActionPromptComponent):
    """A custom action-prompt component that knows nothing about action formats."""

    def __init__(self, *, backend: Any = None, context: Any = None) -> None:
        super().__init__()
        del backend, context

    def action_prompt(self, agent_name: str) -> ActionSpec:
        return ActionSpec(prompt=f"Act, {agent_name}.", output_type=OutputType.TEXT)


class _Board(BackendApp):
    def name(self) -> str:
        return "board"

    def description(self) -> str:
        return "A board."

    @app_action
    def announce(self, agent_name: str, headline: str) -> str:
        """Announce a headline."""
        return f"{agent_name}: {headline}"


def test_a_custom_action_prompt_component_inherits_the_gms_format_stamp() -> None:
    gm = ComponentGameMaster(
        name="gm",
        backend=_Board(),
        backend_type="board",
        components={
            "initialize": {"built_in": "none"},
            "next_acting": {"built_in": "all_agents"},
            "update": {"built_in": "none"},
            "resolve": {"built_in": "generic_action"},
            "action_prompt": {"class_path": f"{__name__}._BareActionPrompt"},
        },
    )
    spec = gm.action_prompt("A")
    assert spec.extra_args[ACTION_FORMAT_KEY] == ActionFormat.GENERIC_ACTION
    plan = {0: [{"action_type": "announce", "tool_kwargs": {"headline": "big news"}}]}
    output = FixedAgent(name="A", fixed_action_plan=plan).act(spec)
    assert output.text.startswith("ACTION: announce\nheadline: big news")
    assert gm.resolve_action("A", output) == "A: big news"
    assert not hasattr(DefaultActionPromptComponent, "bind_action_format")


def test_scripted_model_answers_with_the_first_fillable_offered_tool() -> None:
    model = ScriptedLanguageModel(text_response="dry")
    # ``attach`` needs an id the model cannot invent, so ``announce`` is the first fillable.
    [call] = model.sample_tool_calls("act", TOOLS)
    assert (call.name, dict(call.arguments)) == ("announce", {"headline": "dry"})
    assert ScriptedLanguageModel().sample_text("anything") == "Scripted dry-run response."


def test_scripted_model_refuses_tools_it_cannot_fill() -> None:
    with pytest.raises(InvalidResponseError, match="needs an id, a target or a non-string"):
        ScriptedLanguageModel().sample_tool_calls("act", [_tool("pay", amount="integer")])


def test_scripted_model_skips_reference_params_and_prefers_a_tool_taking_text() -> None:
    """Mastodon-shaped catalog (alphabetical): string ids/targets are not free text."""
    tools = [
        _tool("block_user", target_user="string"),
        _tool("boost_toot", toot_id="string"),
        _tool("delete_posts"),
        _tool("post_toot", status="string"),
    ]
    [call] = ScriptedLanguageModel(text_response="dry").sample_tool_calls("act", tools)
    assert (call.name, dict(call.arguments)) == ("post_toot", {"status": "dry"})
    # Only no-argument tools left: the first of them.
    [call] = ScriptedLanguageModel().sample_tool_calls("act", tools[:3])
    assert call.name == "delete_posts"


def test_fill_required_args_gives_reference_named_strings_the_target() -> None:
    like = _tool("like_toot", toot_id="string")
    follow = _tool("follow_user", target_user="string")
    post = _tool("post", id="string", body="string")
    assert fill_required_args(like, text="hi", target="12") == {"toot_id": "12"}
    assert fill_required_args(follow, text="hi", target="bob") == {"target_user": "bob"}
    assert fill_required_args(post, text="hi", target="3") == {"id": "3", "body": "hi"}
    assert fill_required_args(like, text="hi") == {}  # never the text as an id


def test_scripted_model_configured_tool_calls_still_win() -> None:
    model = ScriptedLanguageModel(tool_calls=[{"name": "attach", "arguments": {"item_id": 1}}])
    [call] = model.sample_tool_calls("act", TOOLS)
    assert call.name == "attach"
