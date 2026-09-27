"""A deterministic, dependency-free harness adapter.

:class:`FakeHarnessAdapter` runs a scripted mini agentic loop (read the feed, then
post) through the Tool Bridge, mirroring the ``TutorialBehavior`` scripted agent. It
exists for two reasons: (1) it makes the entire harness integration testable with no
external process or API key — the contract tests use it as the reference harness, so
its behavior IS the public spec; (2) users can select it as a ``dry_run`` harness to
validate a scenario's wiring before paying for a real harness.

Behavior is fully determined by construction params, so runs are replay-stable:
``script`` (an explicit ``[{name, arguments}, ...]`` tool sequence) takes precedence;
otherwise the adapter auto-detects a "post" action from the surface and fills its
required string parameters with ``post_content``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from silisocs.agents.harness.adapter import HarnessProbeRequest, HarnessTurnRequest
from silisocs.agents.harness.base import HarnessAgent
from silisocs.agents.harness.bridge import ToolSurface
from silisocs.agents.harness.types import HarnessTurnResult
from silisocs.runtime.language_models import LanguageModel
from silisocs.runtime.language_models.tool_schemas import (
    find_tool_schema,
    first_text_call,
    required_parameters,
    tool_schema_name,
)


class FakeHarnessAdapter:
    """Scripted, deterministic harness adapter used by tests and dry runs."""

    def __init__(
        self,
        *,
        script: Sequence[Mapping[str, Any]] | None = None,
        post_content: str = "Hello from a scripted harness agent.",
        read_first: bool = True,
        final_text: str = "",
    ) -> None:
        self._script = [dict(item) for item in (script or [])]
        self._post_content = str(post_content)
        self._read_first = bool(read_first)
        self._final_text = str(final_text or "")
        self._turns = 0

    # ------------------------------------------------------------------ #
    # Adapter contract
    # ------------------------------------------------------------------ #

    def run_turn(self, request: HarnessTurnRequest) -> HarnessTurnResult:
        self._turns += 1
        for name, arguments in self._planned_calls(request.surface):
            request.surface.execute(name, arguments)
        final = self._final_text or f"{request.agent_name} completed a scripted harness turn."
        return HarnessTurnResult(final_text=final, finished=True)

    def run_probe(self, request: HarnessProbeRequest) -> str:
        if request.options:
            return str(request.options[0])
        return "Scripted harness probe answer."

    def snapshot(self) -> dict[str, Any]:
        return {"turns": self._turns}

    def restore(self, state: dict[str, Any]) -> None:
        self._turns = int(state.get("turns", 0) or 0)

    # ------------------------------------------------------------------ #
    # Call planning
    # ------------------------------------------------------------------ #

    def _planned_calls(self, surface: ToolSurface) -> list[tuple[str, dict[str, Any]]]:
        if self._script:
            return [(str(item["name"]), dict(item.get("arguments", {}))) for item in self._script]

        schemas = surface.schemas()
        calls: list[tuple[str, dict[str, Any]]] = []
        if self._read_first:
            # The first read the backend DECLARES whose required args are all
            # runtime-injected, so the dry run never fabricates arguments.
            read = next(
                (
                    name
                    for name in surface.read_actions()
                    if not required_parameters(self._schema(schemas, name))
                ),
                None,
            )
            if read is not None:
                calls.append((read, {}))
        writes = [
            s for s in schemas if tool_schema_name(s or {}) not in set(surface.read_actions())
        ]
        post = first_text_call(writes, text=self._post_content)
        if post is not None:
            calls.append(post)
        return calls

    @staticmethod
    def _schema(schemas: list[dict[str, Any]], action: str) -> Mapping[str, Any]:
        return find_tool_schema(schemas, action) or {}


class FakeHarnessAgent(HarnessAgent):
    """Reference concrete harness agent, wired to :class:`FakeHarnessAdapter`.

    Referenceable via ``persona_pipeline.classes.<class>.class_path``:
    ``silisocs.agents.harness.fake.FakeHarnessAgent``. Serves as a dependency-free
    ``dry_run`` harness and as the subject of the harness contract tests.
    """

    def __init__(
        self,
        model: LanguageModel,
        *,
        name: str,
        script: Sequence[Mapping[str, Any]] | None = None,
        post_content: str = "Hello from a scripted harness agent.",
        read_first: bool = True,
        final_text: str = "",
        **harness: Any,
    ) -> None:
        # ``**harness`` = HarnessAgent's own params (persona fields, probe_mode,
        # observation_history), published in this signature by HarnessAgent.
        adapter = FakeHarnessAdapter(
            script=script,
            post_content=post_content,
            read_first=read_first,
            final_text=final_text,
        )
        super().__init__(model, name=name, adapter=adapter, **harness)
