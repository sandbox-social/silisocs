"""Direct runtime object construction helpers."""

from __future__ import annotations

import importlib
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from silisocs.agents.base_agent import Agent
from silisocs.runtime.class_loading import (
    instantiate_with_supported_kwargs,
    load_attr,
    supported_kwargs,
)
from silisocs.runtime.construction.agent_builders.params import LENIENT_PARAMS_KEY
from silisocs.runtime.construction.specs import RuntimeRole, RuntimeSpec
from silisocs.runtime.language_models import LanguageModel
from silisocs.runtime.telemetry import SimMetricsCollector

_GM_METHODS = (
    "initialize",
    "update",
    "acting_agents",
    "action_prompt",
    "make_observation",
    "resolve_action",
)


@dataclass
class RuntimeObjects:
    """Objects assembled by the runner and consumed by the engine."""

    agents: list[Agent] = field(default_factory=list)
    game_masters: list[Any] = field(default_factory=list)
    object_specs: dict[str, RuntimeSpec] = field(default_factory=dict)
    checkpoint_counter: int = 0

    def game_masters_by_sequence(self) -> list[Any]:
        """Return game masters in configured orchestration order."""

        def _gm_sequence(game_master: Any) -> int:
            spec = self.object_specs.get(game_master.name)
            if not spec:
                return 0
            # Already coerced to int when the GM specs were built
            # (construction/game_masters.py), so there is nothing to guard against.
            return int(spec.params.get("sequence", 0))

        return sorted(self.game_masters, key=lambda gm: (_gm_sequence(gm), gm.name))


# Keys construction adds to every game master's params for its own bookkeeping
# (error-message paths); a custom GM class need not declare them.
_GM_FRAMEWORK_KWARGS = frozenset({"components_path"})


def _constructor_params(spec: RuntimeSpec) -> dict[str, Any]:
    """Spec params minus the framework directives ``model`` and ``lenient_params``.

    The ``model`` entry is consumed by ``build_deduped_models`` to select the built
    ``LanguageModel``; splatting it through would clobber the built model with the raw
    config mapping. ``lenient_params`` names the params a class receives only if it
    declares them (see ``agent_builders.params``). Both stay on the spec itself
    (checkpoint restore re-reads it); they just never reach a constructor.
    """
    return {
        key: value for key, value in spec.params.items() if key not in {"model", LENIENT_PARAMS_KEY}
    }


def build_runtime_objects(
    *,
    specs: Sequence[RuntimeSpec],
    models: dict[str, LanguageModel],
    object_to_model: dict[str, str],
    memory_factory: Any | None = None,
) -> RuntimeObjects:
    """Build agents and game masters from direct runtime specs."""
    runtime = RuntimeObjects()
    agent_specs = [spec for spec in specs if spec.role == RuntimeRole.AGENT]
    gm_specs = [spec for spec in specs if spec.role == RuntimeRole.GAME_MASTER]

    t0 = time.time()
    for spec in agent_specs:
        add_agent(
            runtime=runtime,
            spec=spec,
            models=models,
            object_to_model=object_to_model,
            memory_factory=memory_factory,
        )
    if agent_specs:
        print(f"Built {len(agent_specs)} agents in {time.time() - t0:.2f}s")

    for spec in gm_specs:
        t0 = time.time()
        gm = add_game_master(
            runtime=runtime, spec=spec, models=models, object_to_model=object_to_model
        )
        print(f"Built game master '{gm.name}' in {time.time() - t0:.2f}s")

    return runtime


def _reject_duplicate_name(runtime: RuntimeObjects, name: str) -> None:
    """Agents and game masters share one namespace (object specs, checkpoint objects)."""
    existing = runtime.object_specs.get(name)
    if existing is not None:
        role = RuntimeRole(existing.role).value.replace("_", " ")
        raise ValueError(
            f"Duplicate {role} name: {name} (agent and game-master names share one namespace)"
        )


def add_agent(
    *,
    runtime: RuntimeObjects,
    spec: RuntimeSpec,
    models: dict[str, LanguageModel],
    object_to_model: dict[str, str],
    state: dict[str, Any] | None = None,
    memory_factory: Any | None = None,
) -> Agent:
    """Build and add one agent."""
    if spec.role != RuntimeRole.AGENT:
        raise ValueError("Runtime spec role must be agent.")
    name = str((spec.params or {}).get("name", "")).strip()
    if not name:
        raise ValueError("Agent runtime specs must include a non-empty `name` param.")
    # O(1) via the spec index (every added object registers there); scanning
    # runtime.agents per insertion is O(N^2) across construction.
    _reject_duplicate_name(runtime, name)
    model = models[object_to_model[name]]
    if spec.compat not in (None, "", "concordia"):
        raise ValueError(f"Unsupported agent compat value: {spec.compat}")
    cls = _load_class_for_compat(spec, kind="Agent")
    if spec.compat == "concordia":
        agent = _build_concordia_agent(builder_cls=cls, spec=spec, model=model)
    else:
        agent_kwargs: dict[str, Any] = {"model": model, **_constructor_params(spec)}
        # Inject the memory-policy factory only into agents that accept it (a
        # framework kwarg, so it is filtered rather than raising for agents —
        # e.g. FixedAgent — that don't take it; user params still raise on typo).
        accepted = supported_kwargs(cls)
        if memory_factory is not None and (accepted is None or "memory_policy" in accepted):
            agent_kwargs["memory_policy"] = memory_factory
        # Params the builder filled in for every class (lenient) are passed only when
        # the class declares them; any other key must be accepted, so typos still fail.
        lenient = set(spec.params.get(LENIENT_PARAMS_KEY) or ())
        built = instantiate_with_supported_kwargs(
            cls,
            agent_kwargs,
            strict_keys=set(agent_kwargs) - lenient,
            config_path=f"agents.persona_pipeline params for agent '{name}'",
        )
        if not isinstance(built, Agent):
            raise TypeError(
                f"Agent class '{spec.class_path}' returned {type(built).__name__}, "
                "not a native silisocs Agent. Use `compat: concordia` only for "
                "Concordia-shaped agents."
            )
        agent = built
    if state:
        setter = getattr(agent, "set_state", None)
        if not callable(setter):
            raise TypeError(f"Agent '{name}' does not support checkpoint state restore.")
        setter(state)
    runtime.agents.append(agent)
    runtime.object_specs[agent.name] = spec
    return agent


def add_game_master(
    *,
    runtime: RuntimeObjects,
    spec: RuntimeSpec,
    models: dict[str, LanguageModel],
    object_to_model: dict[str, str],
    state: dict[str, Any] | None = None,
) -> Any:
    """Build and add one game master."""
    if spec.role != RuntimeRole.GAME_MASTER:
        raise ValueError("Runtime spec role must be game_master.")
    name = str(spec.params["name"])
    _reject_duplicate_name(runtime, name)
    model = models[object_to_model[name]]
    if spec.compat not in (None, "", "concordia"):
        raise ValueError(f"Unsupported game-master compat value: {spec.compat}")
    cls = _load_class_for_compat(spec, kind="Game master")
    if spec.compat == "concordia":
        gm = _build_concordia_game_master(
            builder_cls=cls, spec=spec, model=model, agents=runtime.agents
        )
    else:
        gm_kwargs = {"model": model, "agents": runtime.agents, **_constructor_params(spec)}
        built = instantiate_with_supported_kwargs(
            cls,
            gm_kwargs,
            # Framework-supplied: a GM that does not declare it simply does not get it.
            strict_keys=set(gm_kwargs) - _GM_FRAMEWORK_KWARGS,
            config_path=f"env.gm params for game master '{name}'",
        )
        missing = [method for method in _GM_METHODS if not callable(getattr(built, method, None))]
        if missing:
            raise TypeError(
                f"Game master class '{spec.class_path}' is missing native methods: "
                f"{', '.join(missing)}."
            )
        gm = built
    if state:
        setter = getattr(gm, "set_state", None)
        if not callable(setter):
            raise TypeError(f"Game master '{name}' does not support checkpoint state restore.")
        setter(state)
    runtime.object_specs[gm.name] = spec
    runtime.game_masters.append(gm)
    return gm


def construct_runtime_with_metrics(
    *,
    specs: Sequence[RuntimeSpec],
    models: dict[str, LanguageModel],
    object_to_model: dict[str, str],
    memory_factory: Any | None = None,
) -> RuntimeObjects:
    """Build runtime objects under the shared metrics phase."""
    with SimMetricsCollector.get().phase("runtime_construction"):
        return build_runtime_objects(
            specs=specs,
            models=models,
            object_to_model=object_to_model,
            memory_factory=memory_factory,
        )


def _load_class_for_compat(spec: RuntimeSpec, *, kind: str) -> Any:
    """Load ``spec.class_path``, refusing a class whose declared bridge is not selected.

    Compatibility code (e.g. the Concordia prefab) declares the bridge it needs as a
    ``silisocs_compat`` ClassVar (namespaced, so an unrelated class attribute named
    ``compat`` is never mistaken for it); construction asks the class rather than
    its import path.
    """
    cls = load_attr(spec.class_path)
    declared = getattr(cls, "silisocs_compat", None)
    if isinstance(declared, str) and declared and declared != spec.compat:
        raise TypeError(
            f"{kind} class '{spec.class_path}' is {declared} compatibility code. "
            f"Set `compat: {declared}` so it is wrapped by its compatibility adapter."
        )
    return cls


def _build_concordia_agent(*, builder_cls: Any, spec: RuntimeSpec, model: LanguageModel) -> Agent:
    adapter = importlib.import_module("silisocs.adapters.concordia")
    builder = instantiate_with_supported_kwargs(builder_cls, {"params": _constructor_params(spec)})
    memory_bank = adapter.make_concordia_memory_bank(
        str(spec.params.get("memory_backend", "list") or "list")
    )
    built = builder.build(model=model, memory_bank=memory_bank)
    return adapter.ConcordiaAgentAdapter(built, model)


def _build_concordia_game_master(
    *,
    builder_cls: Any,
    spec: RuntimeSpec,
    model: LanguageModel,
    agents: list[Agent],
) -> Any:
    adapter = importlib.import_module("silisocs.adapters.concordia")
    builder = instantiate_with_supported_kwargs(builder_cls, {"params": _constructor_params(spec)})
    if hasattr(builder, "agents"):
        builder.agents = agents
    memory_bank = adapter.make_concordia_memory_bank(
        str(spec.params.get("memory_backend", "list") or "list")
    )
    built = builder.build(model=model, memory_bank=memory_bank)
    return adapter.ConcordiaGameMasterAdapter(built)
