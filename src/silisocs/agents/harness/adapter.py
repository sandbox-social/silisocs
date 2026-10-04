"""The single adapter seam every concrete harness plugs into.

:class:`HarnessAgent` (the silisocs-facing ``Agent``) owns observe-buffering, ActionSpec
dispatch, probe handling, checkpoint state, and telemetry. A :class:`HarnessAdapter`
owns exactly one responsibility: *run one harness turn* (and, optionally, one probe).
This keeps every backend/GM/engine concern on the silisocs side and every
harness-specific concern (Hermes' ``run_conversation``, OpenClaw's WebSocket turn)
behind a ~4-method contract, so a new harness is a new adapter and nothing else.
An out-of-process harness (a coding-agent CLI) also takes a
:class:`HarnessProcessBinding`: the run's MCP tool server and the agent's workspace.

The contract is a structural :class:`typing.Protocol` — there is no base class to
subclass. An adapter is any object providing ``run_turn``; ``run_turn_async``,
``run_probe``, ``snapshot``, ``restore``, ``bind_persona``, and ``bind_model_proxy`` are
optional (the base agent supplies sensible fallbacks: a thread for async, the model path
for probes, empty state; ``probe_mode: harness`` requires ``run_probe``), as is
``bind_process``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from silisocs.agents.harness.bridge import SurfaceRegistry, ToolSurface
from silisocs.agents.harness.types import HarnessTurnResult


@dataclass(frozen=True)
class HarnessTurnRequest:
    """Everything an adapter needs to run one turn, including the acting agent's Tool
    Bridge (one-shot questions -- probes, seed posts -- take the probe path instead).
    """

    agent_name: str
    prompt: str
    surface: ToolSurface
    observations: str = ""

    @property
    def message(self) -> str:
        """The turn's user message: buffered observations, then the action prompt."""
        parts = (self.observations.strip(), self.prompt.strip())
        return "\n\n".join(part for part in parts if part)


@dataclass(frozen=True)
class HarnessProbeRequest:
    """A single evaluation question routed to the harness (``probe_mode: harness``)."""

    agent_name: str
    prompt: str
    options: tuple[str, ...] = ()

    @property
    def instruction(self) -> str:
        """The probe prompt, plus the allowed answers when the question has options."""
        if not self.options:
            return self.prompt
        return f"{self.prompt}\nAnswer with exactly one of: {', '.join(self.options)}"


# Books one harness-reported usage total: (prompt_tokens, completion_tokens, phase).
UsageRecorder = Callable[[int, int, str], None]


@dataclass(frozen=True)
class HarnessProcessBinding:
    """What the runtime hands an out-of-process harness (``bind_process``).

    ``url`` and ``token`` reach the run's MCP tool server as this agent; the adapter
    binds each turn's surface in ``registry`` under the agent's name, which is where the
    server routes that token's calls. ``workspace`` is the agent's own directory under
    the run's output. ``record_usage`` books the model usage the harness reports itself
    into the run's ``llm_usage`` under the adapter's ``usage_label`` (its model calls
    never pass through the Model Proxy).
    """

    url: str
    token: str
    registry: SurfaceRegistry
    workspace: Path
    record_usage: UsageRecorder


@runtime_checkable
class HarnessAdapter(Protocol):
    """Structural contract a harness backend implements to act in silisocs."""

    def run_turn(self, request: HarnessTurnRequest) -> HarnessTurnResult:
        """Run one full harness turn, executing tools via ``request.surface``."""
        ...

    # Optional members below are declared for documentation/typing only; the base
    # agent probes for them with ``getattr`` and falls back when absent, so an adapter
    # need not provide them.

    async def run_turn_async(self, request: HarnessTurnRequest) -> HarnessTurnResult:
        """Loop-native turn for I/O-bound harnesses (e.g. OpenClaw's WebSocket wait)."""
        ...

    def run_probe(self, request: HarnessProbeRequest) -> str:
        """Answer one evaluation question with the harness (``probe_mode: harness``)."""
        ...

    def snapshot(self) -> dict[str, Any]:
        """Return checkpointable adapter state (conversation history, workspace, ...)."""
        ...

    def restore(self, state: dict[str, Any]) -> None:
        """Restore adapter state from a snapshot (never replay-restored)."""
        ...

    def bind_persona(self, persona: str) -> None:
        """Receive the agent's composed persona (e.g. as the harness's system prompt)."""
        ...

    def bind_model_proxy(self, base_url: str, api_key: str) -> None:
        """Point the harness's model client at the run's Model Proxy."""
        ...

    def bind_process(self, binding: HarnessProcessBinding) -> None:
        """Receive the run's MCP tool server and this agent's workspace (out of process)."""
        ...
