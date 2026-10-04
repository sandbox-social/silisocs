"""Wire the Model Proxy into a run: start it, bind harness agents, expose usage.

The session calls :func:`setup_harness_proxy` once after models are built and agents are
constructed. If any agent is a :class:`HarnessAgent`, it starts one loopback proxy,
derives each agent's upstream from its built model (so a harness agent reuses the same
per-class model config native agents do), registers a per-agent routing token, and binds
the agent to the proxy. The returned proxy's :meth:`usage_models` are added to the run's
``models`` collection so harness token usage rolls into the unified ``llm_usage``. The
session stops the proxy in its teardown ``finally`` before writing metrics.

Runs with no harness agents get ``None`` and no proxy thread ever starts.

An out-of-process harness (a coding-agent CLI) also needs the run's MCP tool server:
:func:`setup_harness_tool_server` starts one when any agent's adapter takes a process
binding, and binds each such agent to it with its own token and workspace directory.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from silisocs.agents.harness.adapter import HarnessProcessBinding, UsageRecorder
from silisocs.agents.harness.base import HarnessAgent
from silisocs.agents.harness.cli import workspace_dirname
from silisocs.agents.harness.mcp_server import McpToolServer
from silisocs.agents.harness.proxy import HarnessModelProxy, UsageAccumulator
from silisocs.agents.harness.sandbox import ANY_HOST, LOOPBACK
from silisocs.runtime.language_models import LanguageModel

# Where each out-of-process harness agent's workspace lives, under the run's output.
HARNESS_WORKSPACES_DIR = "harness_workspaces"


def _upstream_from_model(model: Any) -> dict[str, Any]:
    """Derive proxy upstream kwargs (kind/base_url/api_key/model_label) from a model.

    Asks the model, never its class: an ``offline`` model (scripted / disabled) gets a
    deterministic scripted upstream (no-key runs and tests); a model with a
    ``chat_endpoint()`` forwards to it. Anything else raises: harnesses speak
    OpenAI-compatible HTTP, and silently scripting a real run's harness replies would
    corrupt it.
    """
    if isinstance(model, LanguageModel):
        if model.offline:
            return {"kind": "scripted", "model_label": model.model_name}
        endpoint = model.chat_endpoint()
        if endpoint is not None:
            return {
                "kind": "http",
                "base_url": endpoint.base_url,
                "api_key": endpoint.api_key,
                "model_label": endpoint.model or model.model_name,
            }
    raise TypeError(
        f"Harness agents need an OpenAI-compatible model to route through the Model "
        f"Proxy; {type(model).__name__} exposes no chat-completions endpoint. Use "
        "provider openai / openai_compatible (or scripted / disabled for dry runs), or "
        "implement LanguageModel.chat_endpoint() on a custom provider."
    )


def setup_harness_proxy(
    agents: list[Any],
    *,
    prompt_logger: Any = None,
) -> HarnessModelProxy | None:
    """Start and wire the Model Proxy for a run's harness agents (``None`` if none)."""
    harness_agents = [agent for agent in agents if isinstance(agent, HarnessAgent)]
    if not harness_agents:
        return None
    proxy = HarnessModelProxy(prompt_logger=prompt_logger)
    proxy.start()
    try:
        for agent in harness_agents:
            token = proxy.register_agent(agent.name, **_upstream_from_model(agent.model))
            agent.bind_model_proxy(proxy, token)
    except BaseException:
        proxy.stop()  # the caller never receives the proxy, so it could not stop it
        raise
    return proxy


def _usage_recorder(accumulator: UsageAccumulator) -> UsageRecorder:
    def record(prompt_tokens: int, completion_tokens: int, phase: str) -> None:
        accumulator.record_usage(prompt_tokens, completion_tokens, phase=phase)
        accumulator.record_retry(0, success=True, phase=phase)

    return record


def setup_harness_tool_server(
    agents: list[Any], *, proxy: HarnessModelProxy | None, workspace_root: str | Path
) -> McpToolServer | None:
    """Start the MCP tool server for out-of-process harness agents (``None`` if none).

    An agent qualifies when its adapter exposes ``bind_process``. Each gets a bearer
    token, a workspace at ``workspace_root/<agent>``, and a usage accumulator (created
    now, so the run summary that reads the proxy's accumulators includes it).
    """
    process_agents = [
        agent
        for agent in agents
        if isinstance(agent, HarnessAgent)
        and callable(getattr(agent.adapter, "bind_process", None))
    ]
    if not process_agents:
        return None
    if proxy is None:
        raise RuntimeError("Out-of-process harness agents need the run's Model Proxy.")
    workspaces = {
        agent.name: Path(workspace_root) / workspace_dirname(agent.name) for agent in process_agents
    }
    if len(set(workspaces.values())) != len(workspaces):
        raise ValueError(
            f"Harness agent names collide as workspace directories: {sorted(workspaces)}."
        )
    # Loopback, unless an agent's sandbox (a container off the host network) can only
    # reach the server on another interface; the per-agent bearer tokens still guard it.
    hosts = {str(getattr(agent.adapter, "server_host", LOOPBACK)) for agent in process_agents}
    server = McpToolServer(host=LOOPBACK if hosts <= {LOOPBACK} else ANY_HOST)
    server.start()
    try:
        for agent in process_agents:
            label = str(getattr(agent.adapter, "usage_label", "") or type(agent).__name__)
            agent.bind_process(
                HarnessProcessBinding(
                    url=server.url,
                    token=server.register_agent(agent.name),
                    registry=server.registry,
                    workspace=workspaces[agent.name],
                    record_usage=_usage_recorder(proxy.accumulator_for(label)),
                )
            )
    except BaseException:
        server.stop()
        raise
    return server


def harness_adapter_closers(agents: list[Any]) -> list[Callable[[], None]]:
    """The ``close()`` of every harness adapter that has one (sandbox lifecycles)."""
    return [
        closer
        for agent in agents
        if isinstance(agent, HarnessAgent)
        and callable(closer := getattr(agent.adapter, "close", None))
    ]


def harness_usage_models(proxy: HarnessModelProxy | None) -> list[Any]:
    """The usage accumulators to fold into the run's ``models`` summary collection."""
    return proxy.usage_models() if proxy is not None else []


class PromptProxyLogger:
    """Writes proxy prompt/response rows to the run's ``prompts_and_responses.jsonl``.

    The same async JSONL writer native models log through, so harness model calls and
    native model calls land in one prompt log.
    """

    def __init__(self, path: str) -> None:
        self._path = str(path)

    def log(self, row: dict[str, Any]) -> None:
        from silisocs.runtime.io import write_jsonl_item

        write_jsonl_item(dict(row), self._path)
