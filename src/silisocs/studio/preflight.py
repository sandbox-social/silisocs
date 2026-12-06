"""Validate composer documents and estimate a run's scale before launching it.

This is the one composer module that imports the engine at module scope: the
scale estimate is read off the REAL turn/participation policies, so it cannot
drift from scheduling behavior. That import is why Studio's warm-up thread
pre-loads the composer instead of paying for it on a page load.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

import yaml

from silisocs.simulation_engines.policies.factory import (
    build_participation_policy,
    build_turn_policy,
)
from silisocs.studio.compose import _group_file


def _policy_estimate(
    builder: Callable[[Any], Any],
    slot: Any,
    method_name: str,
    *,
    path: str,
    findings: list[dict[str, str]],
    default: float = 1.0,
) -> float:
    """Build the real runtime policy for a slot and ask it for its estimate.

    Estimate semantics live on the policy classes themselves
    (``expected_active_share`` / ``expected_actions_per_turn``), so preflight
    can never drift from scheduling behavior. A slot that fails to build is an
    error for built-ins (the run would fail at startup the same way) but only
    a warning for a custom ``class_path`` (its import may need the run
    environment); a policy without the estimate hook contributes the
    conservative default — one action by every agent.
    """
    try:
        policy = builder(slot or {})
    except Exception as exc:
        findings.append(
            {
                "severity": "warning" if (slot or {}).get("class_path") else "error",
                "path": path,
                "message": f"Could not build this policy for the estimate: {exc}",
            }
        )
        return default
    method = getattr(policy, method_name, None)
    if not callable(method):
        return default
    try:
        return float(method())
    except Exception as exc:
        # A built-in whose estimate blows up (e.g. count: "abc" — dataclasses
        # don't validate) would crash the run at its first scheduling call the
        # same way, so it is an error; only a custom class_path degrades.
        findings.append(
            {
                "severity": "warning" if (slot or {}).get("class_path") else "error",
                "path": path,
                "message": f"The policy's {method_name}() estimate failed: {exc}",
            }
        )
        return default


def _integer(value: Any, path: str, findings: list[dict[str, str]], default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        findings.append({"severity": "error", "path": path, "message": "Must be an integer"})
        return default


def _number(value: Any, path: str, findings: list[dict[str, str]], default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        findings.append({"severity": "error", "path": path, "message": "Must be numeric"})
        return default


def _section(value: Any, path: str, findings: list[dict[str, str]]) -> dict[str, Any]:
    """Read a config section as a mapping, reporting a scalar instead of crashing.

    A section typed as a scalar (``llm: gpt-4o-mini``) is the most ordinary
    YAML typo there is, and preflight exists to report shape mistakes —
    reading one as an attribute error failed the whole report.
    """
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    findings.append(
        {
            "severity": "error",
            "path": path,
            "message": f"Expected a YAML mapping, got {type(value).__name__}",
        }
    )
    return {}


def _parse_documents(
    files: dict[str, str], findings: list[dict[str, str]]
) -> dict[str, dict[str, Any]]:
    """Parse each document as a YAML mapping, reporting the ones that are not."""
    parsed: dict[str, dict[str, Any]] = {}
    for relative, text in files.items():
        try:
            value = yaml.safe_load(text) or {}
        except yaml.YAMLError as exc:
            findings.append({"severity": "error", "path": relative, "message": str(exc)})
            continue
        if not isinstance(value, dict):
            findings.append(
                {"severity": "error", "path": relative, "message": "Expected a YAML mapping"}
            )
            continue
        parsed[relative] = value
    return parsed


def _check_backend(
    backend: dict[str, Any], findings: list[dict[str, str]], *, path: str = "env.gm.backend"
) -> None:
    """Report a backend that does not resolve, or action config the runtime refuses.

    The aliases and filters go through the runtime's own setters, in the factory's
    order, on an unconstructed instance: the action surface is class-declared
    with class-default state, so nothing is built and the rules cannot drift.
    """
    from silisocs.environments.backends.factory import (  # noqa: PLC0415
        apply_action_filters,
        resolve_backend_class,
    )

    backend_type = str(backend.get("type") or "")
    try:
        backend_class = resolve_backend_class(
            backend_type, class_path=str(backend.get("class_path") or "") or None
        )
    except (ImportError, AttributeError, TypeError, ValueError) as exc:
        findings.append({"severity": "error", "path": path, "message": str(exc)})
        return
    if all(
        backend.get(key) is None
        for key in ("action_aliases", "enabled_actions", "excluded_actions")
    ):
        return
    surface = backend_class.__new__(backend_class)
    key = "action_aliases"
    try:
        surface.set_action_aliases(backend.get(key))
        key = "enabled_actions"
        apply_action_filters(surface, backend, gm_name=path, backend_type=backend_type)
    except Exception as exc:  # a malformed value (``action_aliases: 5``) is a TypeError
        # A custom class may keep its actions in constructor state; only it degrades.
        severity = "warning" if backend.get("class_path") else "error"
        findings.append({"severity": severity, "path": f"{path}.{key}", "message": str(exc)})


def _check_gm_backends(gm: dict[str, Any], findings: list[dict[str, str]]) -> None:
    """Check ``env.gm``'s one ``backend``, or each of its several ``backends``."""
    from silisocs.environments.gm.backend_set import validate_backend_name  # noqa: PLC0415

    backend = _section(gm.get("backend"), "env.gm.backend", findings)
    backends = _section(gm.get("backends"), "env.gm.backends", findings)
    # Only an explicit ``backend: null`` drops the base env group's backend.
    if backends and gm.get("backend", {}) is not None:
        findings.append(
            {
                "severity": "error",
                "path": "env.gm.backend",
                "message": "Set either backend or backends: a game master with several "
                "backends lists them all under backends (set backend: null).",
            }
        )
    if backend:
        _check_backend(backend, findings)
    if len(backends) == 1:
        findings.append(
            {
                "severity": "error",
                "path": "env.gm.backends",
                "message": "List at least two backends, or set the one under backend.",
            }
        )
    for name, entry in backends.items():
        path = f"env.gm.backends.{name}"
        try:
            validate_backend_name(name, path="env.gm.backends")
        except ValueError as exc:
            findings.append({"severity": "error", "path": "env.gm.backends", "message": str(exc)})
        if section := _section(entry, path, findings):
            _check_backend(section, findings, path=path)


def _check_llm_key(llm: dict[str, Any], findings: list[dict[str, str]]) -> None:
    """Warn when the provider's API key is neither configured nor in the environment."""
    provider = str(llm.get("provider") or "")
    if not provider or llm.get("disabled") or llm.get("api_key"):
        return
    from silisocs.runtime.language_models.catalog import (  # noqa: PLC0415
        provider_api_key_env,
    )

    key_env = provider_api_key_env(provider)
    if key_env and not os.environ.get(key_env):
        findings.append(
            {
                "severity": "warning",
                "path": "sim.llm.provider",
                "message": f"{key_env} is not set in the Studio process",
            }
        )


def _run_size(world: dict[str, Any], findings: list[dict[str, str]]) -> tuple[int, int]:
    """Read ``world.num_agents``/``world.num_steps``, reporting any that is not positive."""
    agents = _integer(world.get("num_agents", 0), "world.num_agents", findings)
    steps = _integer(world.get("num_steps", 0), "world.num_steps", findings)
    if agents <= 0:
        findings.append(
            {"severity": "error", "path": "world.num_agents", "message": "Must be positive"}
        )
    if steps <= 0:
        findings.append(
            {"severity": "error", "path": "world.num_steps", "message": "Must be positive"}
        )
    return agents, steps


def _scale_estimate(
    agents: int,
    steps: int,
    sim: dict[str, Any],
    llm: dict[str, Any],
    findings: list[dict[str, str]],
) -> dict[str, Any]:
    """Estimate calls, tokens, and cost from the real turn/participation policies."""
    engine = _section(sim.get("engine"), "sim.engine", findings)
    actions_per_turn = _policy_estimate(
        build_turn_policy,
        _section(engine.get("turn_policy"), "sim.engine.turn_policy", findings),
        "expected_actions_per_turn",
        path="sim.engine.turn_policy",
        findings=findings,
    )
    active_fraction = _policy_estimate(
        build_participation_policy,
        _section(engine.get("participation"), "sim.engine.participation", findings),
        "expected_active_share",
        path="sim.engine.participation",
        findings=findings,
    )
    active_fraction = min(1.0, max(0.0, active_fraction))
    calls = round(agents * steps * active_fraction * actions_per_turn)
    estimate_cfg = _section(sim.get("preflight"), "sim.preflight", findings)
    prompt_tokens = _integer(
        estimate_cfg.get("prompt_tokens_per_call", 1200),
        "sim.preflight.prompt_tokens_per_call",
        findings,
        1200,
    )
    completion_tokens = _integer(
        estimate_cfg.get("completion_tokens_per_call", 180),
        "sim.preflight.completion_tokens_per_call",
        findings,
        180,
    )
    pricing = _section(llm.get("pricing"), "sim.llm.pricing", findings)
    input_price = _number(
        pricing.get("input_per_1m", 0), "sim.llm.pricing.input_per_1m", findings, 0.0
    )
    output_price = _number(
        pricing.get("output_per_1m", 0), "sim.llm.pricing.output_per_1m", findings, 0.0
    )
    estimated_cost = (
        calls * prompt_tokens / 1_000_000 * input_price
        + calls * completion_tokens / 1_000_000 * output_price
    )
    return {
        "agent_steps": round(agents * steps * active_fraction),
        "actions": calls,
        "llm_calls": calls,
        "prompt_tokens": calls * prompt_tokens,
        "completion_tokens": calls * completion_tokens,
        "cost_usd": round(estimated_cost, 4) if pricing else None,
    }


def preflight_payload(files: dict[str, str]) -> dict[str, Any]:
    """Validate composer documents and estimate scale without executing a run."""
    findings: list[dict[str, str]] = []
    parsed = _parse_documents(files, findings)

    # Scenarios may ship world/<name>.yaml (resource_market, virtual_space) instead
    # of the default variant, so resolve the actual group files rather than assume
    # the default names — otherwise num_agents/num_steps read 0 and backend checks
    # are skipped for those scenarios.
    names = list(files)
    world = parsed.get(_group_file("world", names) or "world/default.yaml", {})
    sim = parsed.get(_group_file("sim", names) or "sim.yaml", {})
    env = parsed.get(_group_file("env", names) or "env.yaml", {})

    agents, steps = _run_size(world, findings)
    _check_gm_backends(_section(env.get("gm"), "env.gm", findings), findings)
    llm = _section(sim.get("llm"), "sim.llm", findings)
    _check_llm_key(llm, findings)
    estimate = _scale_estimate(agents, steps, sim, llm, findings)
    return {
        "ok": not any(item["severity"] == "error" for item in findings),
        "findings": findings,
        "estimate": estimate,
    }
