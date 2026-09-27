"""OpenClaw (out-of-process, Node/TypeScript) as a silisocs harness.

OpenClaw can't be imported into Python, so a run drives it out-of-process: one gateway
process hosts all agents, our :mod:`mcp_server` exposes the backend as MCP tools, and the
adapter drives one turn over the gateway's WebSocket JSON-RPC API (``agent`` +
``agent.wait``). The adapter is async-native — ``run_turn_async`` awaits the WS turn —
which is loop-native under the asyncio executor (thousands of in-flight waits are cheap);
``run_turn`` is the required sync floor.

The WebSocket transport is an injectable seam (``agent_call``): the turn LOGIC (bind the
surface into the shared :class:`SurfaceRegistry` so MCP calls route back to it, dispatch,
collect results, snapshot the workspace) is unit-tested with a fake transport that
simulates OpenClaw calling MCP tools.

NOT YET BUILT: the live path — the gateway process lifecycle, the WebSocket client, and
an MCP transport reachable from the gateway. :class:`OpenClawAgent` therefore refuses to
build, so a run fails at construction instead of at its first turn.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any, ClassVar

from silisocs.agents.harness.adapter import HarnessProbeRequest, HarnessTurnRequest
from silisocs.agents.harness.base import HarnessAgent
from silisocs.agents.harness.bridge import SurfaceRegistry
from silisocs.agents.harness.types import HarnessTurnResult, extract_text, extract_usage

# An async transport: given the turn message, drive one OpenClaw WS turn and return its
# terminal snapshot (text or a dict carrying "output"/"usage").
AgentCall = Callable[[str], Coroutine[Any, Any, Any]]

# Keys an OpenClaw WS turn result may carry its closing message under.
_OPENCLAW_TEXT_KEYS = ("output", "text", "final", "content")

_NO_TRANSPORT = (
    "OpenClawAdapter has no transport; inject agent_call (or bind_gateway). The live "
    "OpenClaw gateway is not implemented yet — see docs/harness_agents.md."
)


class OpenClawAdapter:
    """Drive one OpenClaw agent turn over a WS transport, routing tools via MCP."""

    def __init__(
        self,
        *,
        name: str,
        persona: str = "",
        model_name: str = "gpt-4o-mini",
        registry: SurfaceRegistry | None = None,
        agent_call: AgentCall | None = None,
        workspace_dir: str | Path | None = None,
    ) -> None:
        self._name = str(name)
        self._persona = str(persona or "")
        self._model_name = str(model_name)
        self._registry = registry
        self._agent_call = agent_call
        self._workspace_dir = Path(workspace_dir) if workspace_dir else None
        self._base_url = ""
        self._api_key = ""

    # ---- runtime injection (post-construction; see docs) ------------------ #

    def bind_model_proxy(self, base_url: str, api_key: str) -> None:
        self._base_url = str(base_url)
        self._api_key = str(api_key)

    def bind_gateway(self, registry: SurfaceRegistry, agent_call: AgentCall) -> None:
        """Attach the run's shared MCP surface registry and WS transport."""
        self._registry = registry
        self._agent_call = agent_call

    # ---- turns ------------------------------------------------------------ #

    @staticmethod
    def _compose(request: HarnessTurnRequest) -> str:
        parts = [request.observations.strip(), request.prompt.strip()]
        return "\n\n".join(part for part in parts if part)

    async def run_turn_async(self, request: HarnessTurnRequest) -> HarnessTurnResult:
        if self._agent_call is None:
            raise RuntimeError(_NO_TRANSPORT)
        if self._registry is not None:
            self._registry.bind(self._name, request.surface)
        try:
            result = await self._agent_call(self._compose(request))
        finally:
            if self._registry is not None:
                self._registry.clear(self._name)
        return HarnessTurnResult(
            final_text=extract_text(result, _OPENCLAW_TEXT_KEYS),
            usage=extract_usage(result),
            finished=True,
            raw=result,
        )

    def run_turn(self, request: HarnessTurnRequest) -> HarnessTurnResult:
        # The sync floor runs on a worker thread (no loop there); the asyncio executor
        # awaits run_turn_async directly.
        return asyncio.run(self.run_turn_async(request))

    def run_probe(self, request: HarnessProbeRequest) -> str:
        if self._agent_call is None:
            raise RuntimeError(_NO_TRANSPORT)
        instruction = request.prompt
        if request.options:
            instruction += "\nAnswer with exactly one of: " + ", ".join(request.options)
        result = asyncio.run(self._agent_call(instruction))
        return extract_text(result, _OPENCLAW_TEXT_KEYS)

    # ---- checkpoint (bounded workspace snapshot) -------------------------- #

    def snapshot(self) -> dict[str, Any]:
        if self._workspace_dir is None or not self._workspace_dir.is_dir():
            return {}
        files: dict[str, str] = {}
        for path in sorted(self._workspace_dir.glob("*.md")):
            files[path.name] = path.read_text(encoding="utf-8")
        return {"workspace": files}

    def restore(self, state: dict[str, Any]) -> None:
        files = state.get("workspace")
        if not isinstance(files, dict) or self._workspace_dir is None:
            return
        # Only what snapshot() writes: plain top-level ``*.md`` names, so a checkpoint
        # can never place a file outside the workspace (``../x.md``, ``/etc/x.md``).
        bad = sorted(n for n in map(str, files) if Path(n).name != n or not n.endswith(".md"))
        if bad:
            raise ValueError(f"OpenClaw workspace snapshot has invalid file names: {bad}")
        self._workspace_dir.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (self._workspace_dir / str(name)).write_text(str(content), encoding="utf-8")


class OpenClawAgent(HarnessAgent):
    """Reserved class path for an out-of-process OpenClaw agent — not buildable yet.

    ``silisocs.agents.harness.openclaw.OpenClawAgent`` resolves, but constructing it
    raises: without the live gateway/transport every turn would fail, so a run is
    refused at build rather than at its first turn. ``unavailable_reason`` also keeps
    it out of Studio's class catalogs.
    """

    unavailable_reason: ClassVar[str] = (
        "the OpenClaw gateway process, its WebSocket client, and an MCP transport "
        "reachable from it are not implemented (only the transport-free turn logic in "
        "OpenClawAdapter is)"
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise NotImplementedError(
            f"OpenClawAgent cannot run yet: {self.unavailable_reason}. Use HermesAgent or "
            "FakeHarnessAgent; see docs/harness_agents.md."
        )
