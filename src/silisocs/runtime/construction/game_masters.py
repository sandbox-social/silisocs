"""Game master runtime-spec construction."""

from __future__ import annotations

import itertools
import os
from collections.abc import Mapping, Sequence
from typing import Any

from omegaconf import DictConfig, OmegaConf

from silisocs.environments.backends.factory import resolve_backend_db_path
from silisocs.environments.gm.components.factory import _slot_instances_cfg
from silisocs.environments.gm.components.roles import COMPONENT_ROLES
from silisocs.environments.gm.game_master import ComponentGameMaster
from silisocs.environments.gm.routing import build_flow_to_component_map, component_key
from silisocs.runtime.class_loading import load_attr
from silisocs.runtime.configuration.projection import (
    RuntimeProjection,
    normalize_action_mode,
    normalize_tool_calling_mode,
    selected_resolve_class,
    validate_resolve_tool_calling,
)
from silisocs.runtime.configuration.validation import (
    BACKEND_ALLOWED_KEYS,
    validate_component_slot_shape,
)
from silisocs.runtime.construction.prompts import build_action_prompt
from silisocs.runtime.construction.specs import GameMasterConfig, RuntimeSpec
from silisocs.runtime.types import DEFAULT_FLOW_TAG, flow_of
from silisocs.simulation_engines.interventions.schedule import intervention_turn_policy_slots
from silisocs.simulation_engines.policies.factory import step_strategy_class, turn_policy_class
from silisocs.simulation_engines.policies.routers import BranchSpec


def _collect_declared_flow_tags(cfg: DictConfig) -> set[str]:
    declared: set[str] = set()
    agent_to_flow = OmegaConf.select(cfg, "sim.engine.step.params.agent_to_flow", default={})
    if isinstance(agent_to_flow, Mapping):
        for flow_tag in agent_to_flow.values():
            normalized = str(flow_tag or "").strip()
            if normalized:
                declared.add(normalized)

    classes_cfg = (
        getattr(getattr(cfg.agents, "persona_pipeline", object()), "classes", None)
        if hasattr(cfg, "agents")
        else None
    )
    if not isinstance(classes_cfg, Mapping):
        return declared

    for class_cfg in classes_cfg.values():
        if not isinstance(class_cfg, Mapping):
            continue
        flow_tag = str(class_cfg.get("flow_tag", "") or "").strip()
        if flow_tag:
            declared.add(flow_tag)
    return declared


def require_action_prompts(
    game_masters: Sequence[RuntimeSpec],
    agent_configs: Sequence[RuntimeSpec],
    agent_flow_tags: Mapping[str, str],
) -> None:
    """Refuse a text-mode game master on which an agent reading its prompt gets none.

    In ``custom`` action mode without tool calling, the prompt text is all that shows
    an agent which actions exist (``generic`` mode writes the backend's catalog, tool
    calling carries the schemas, a ``class_path`` prompt component writes its own).
    Checked once agents are routed: only an agent whose class reads the prompt
    (``reads_action_prompt``, and no Tool Bridge: ``wants_tool_surface``) needs text,
    from the action-prompt component serving its flow on each game master it reaches.
    """
    classes = {a.class_path: load_attr(a.class_path) for a in agent_configs if not a.compat}
    readers = {
        str(a.params["name"]): flow_of(agent_flow_tags, str(a.params["name"]))
        for a in agent_configs
        if a.compat
        or (
            getattr(classes[a.class_path], "reads_action_prompt", True)
            and not getattr(classes[a.class_path], "wants_tool_surface", False)
        )
    }
    # A flow no chain names runs on the lowest-sequence game master.
    routed = {flow for gm in game_masters for flow in gm.params.get("owned_flows", ())}
    lowest = min(game_masters, key=lambda gm: int(gm.params.get("sequence", 0)), default=None)
    for gm in game_masters:
        if _acts_in_custom_text(gm.params):
            owned = set(gm.params.get("owned_flows", ()))
            served = {
                name: flow
                for name, flow in readers.items()
                if flow in owned or (gm is lowest and flow not in routed)
            }
            _require_gm_action_prompts(gm, served)


def _acts_in_custom_text(gm_params: Mapping[str, Any]) -> bool:
    return (
        "components" in gm_params
        and gm_params.get("action_mode") != "generic"
        and gm_params.get("tool_calling_mode") not in {"single", "multi"}
    )


def _require_gm_action_prompts(gm: RuntimeSpec, readers: Mapping[str, str]) -> None:
    """Every reader (name -> flow) gets prompt text from the component serving its flow."""
    path = f"{gm.params.get('components_path', 'env.gm.components')}.action_prompt"
    slot = _plain_mapping(gm.params["components"].get("action_prompt"))
    slots = {"action_prompt": (path, slot)}
    if getattr(load_attr(gm.class_path), "routes_flows", False):
        nested = "instances" in slot
        slots |= {
            f"action_prompt__{name}": (
                f"{path}.instances.{name}" if nested else f"{path}.{name}",
                _plain_mapping(instance),
            )
            for name, instance in _slot_instances_cfg(slot).items()
        }
    flow_map = (
        build_flow_to_component_map(
            readers,
            {role: {role: None} for role in COMPONENT_ROLES} | {"action_prompt": slots},
            {"action_prompt": slot},
        )
        if len(slots) > 1
        else {}
    )
    # The game master's template, compiled from the primary slot's params, replaces an
    # instance's own ``action_prompt`` whenever it is non-empty (the action-count
    # guidance alone makes it so); only the per-agent / per-flow templates win over it.
    primary_text = str(_plain_mapping(slot.get("params")).get("action_prompt") or "").strip()
    own_text_used = not str(gm.params.get("action_prompt_template") or "").strip()
    for agent, flow in readers.items():
        slot_path, served = slots[component_key(flow_map, flow=flow, role="action_prompt")]
        problem = _missing_prompt(served, agent, flow, primary_text, own_text_used=own_text_used)
        if problem:
            raise ValueError(
                f"{slot_path}: game master {gm.params.get('name')!r} acts in text (tool "
                f"calling 'none') with action_mode 'custom', but agent {agent!r} (flow "
                f"{flow!r}) {problem}, so it would never be shown which actions exist. "
                f"Write one under {path}.params.action_prompt (or its flow_prompt_templates "
                "/ agent_prompt_templates), or set action_mode: generic to show the "
                "backend's action catalog."
            )


def _missing_prompt(
    slot: Mapping[str, Any], agent: str, flow: str, primary_text: str, *, own_text_used: bool
) -> str:
    """Why ``agent`` gets no prompt text from ``slot`` ('' when it gets some)."""
    if slot.get("class_path"):
        return ""
    params = _plain_mapping(slot.get("params"))
    for key, templates in (
        (agent, _plain_mapping(params.get("agent_prompt_templates"))),
        (flow, _plain_mapping(params.get("flow_prompt_templates"))),
    ):
        if key in templates:
            return "" if str(templates[key] or "").strip() else "has no action prompt"
    own_text = str(params.get("action_prompt") or "").strip()
    if primary_text or (own_text and own_text_used):
        return ""
    if own_text:
        return (
            "has no action prompt: this instance's own action_prompt is replaced by the game "
            "master's template (compiled from the primary slot's params; put the text in "
            "flow_prompt_templates instead)"
        )
    return "has no action prompt"


def _build_action_prompt(
    cfg: DictConfig,
    action_mode: str,
    tool_calling_mode: str,
    action_prompt_params: Mapping[str, Any] | None = None,
) -> str:
    action_mode = str(action_mode or "custom").strip().lower()
    if action_mode == "generic":
        return ""

    return build_action_prompt(
        cfg=cfg,
        action_mode=action_mode,
        tool_calling_mode=tool_calling_mode,
        gm_prompt_cfg=action_prompt_params,
    )


def _plain_mapping(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, DictConfig):
        value = OmegaConf.to_container(value, resolve=True)
    if not isinstance(value, Mapping):
        raise ValueError(f"Expected mapping config, got {type(value).__name__}.")
    return dict(value)


def _validate_components_cfg(components: Mapping[str, Any], *, path: str) -> None:
    extras = sorted(str(key) for key in components if str(key) not in COMPONENT_ROLES)
    if extras:
        raise ValueError(f"Unsupported config key(s) under {path}: {extras}")
    for slot, slot_cfg in components.items():
        validate_component_slot_shape(slot_cfg, path=f"{path}.{slot}")


def _gm_components_cfg(cfg: DictConfig) -> dict[str, Any]:
    components = _plain_mapping(OmegaConf.select(cfg, "env.gm.components", default={}) or {})
    _validate_components_cfg(components, path="env.gm.components")
    return components


def _may_use_finish_action(cfg: DictConfig, gm_name: str) -> bool:
    """Whether any turn policy that can drive ``gm_name`` declares ``uses_finish_action``.

    Covers the global policy, this GM's ``gm_turn_policies`` entry, every per-flow
    policy (a flow may hop onto any GM), and every scheduled intervention that can
    install a turn policy on this GM — the FINISHED control action must stay callable for all of
    them. Each slot's policy class (built-in or ``class_path``) is asked for the
    flag, so a custom multi-action policy keeps FINISHED by declaring it.
    """
    step_params = _plain_mapping(OmegaConf.select(cfg, "sim.engine.step.params", default={}))
    # (config path, slot): the path names the slot in a resolution error.
    slots: list[tuple[str, Any]] = [
        ("sim.engine.turn_policy", OmegaConf.select(cfg, "sim.engine.turn_policy", default=None)),
        (
            f"sim.engine.step.params.gm_turn_policies['{gm_name}']",
            _plain_mapping(step_params.get("gm_turn_policies")).get(gm_name),
        ),
        *(
            (f"sim.engine.step.params.flow_turn_policies['{flow}']", slot)
            for flow, slot in _plain_mapping(step_params.get("flow_turn_policies")).items()
        ),
    ]
    slots += intervention_turn_policy_slots(cfg, gm_name)
    # Read the class-level flag without constructing the policy: the engine builds
    # (and validates the params of) each policy later. A step strategy that runs its
    # own agent loop (``autonomous``) declares the flag the same way.
    step_slot = _plain_mapping(OmegaConf.select(cfg, "sim.engine.step", default={}))
    if getattr(step_strategy_class(step_slot), "uses_finish_action", False):
        return True
    return any(
        bool(getattr(turn_policy_class(slot, config_path=path), "uses_finish_action", False))
        for path, slot in slots
        if slot is not None
    )


def _backend_config(
    cfg: DictConfig,
    raw_backend: Mapping[str, Any],
    *,
    path: str,
) -> dict[str, Any]:
    unsupported = sorted(set(raw_backend) - BACKEND_ALLOWED_KEYS)
    if unsupported:
        raise ValueError(f"Unsupported config key(s) under {path}: {unsupported}")
    backend_type = str(raw_backend.get("type", "") or "").strip()
    if not backend_type:
        raise ValueError(f"{path}.type is required.")
    backend_params = _plain_mapping(raw_backend.get("params") or {})
    return {
        "backend_type": backend_type,
        "output_dir": str(OmegaConf.select(cfg, "output_dir", default="") or ""),
        "app_description": str(backend_params.pop("app_description", "") or ""),
        "class_path": raw_backend.get("class_path"),
        "params": backend_params,
        "enabled_actions": raw_backend.get("enabled_actions"),
        "excluded_actions": raw_backend.get("excluded_actions"),
        "action_aliases": _plain_mapping(raw_backend.get("action_aliases") or {}) or None,
    }


def _reject_shared_databases(entries: list[tuple[str, dict[str, Any]]]) -> None:
    """Reject two backends resolving to one database path.

    ``entries`` pairs a backend's label (its GM name, or ``<gm>.<backend>`` in a
    game master of several) with its config, whose ``output_dir`` is already placed (see
    :func:`_gm_output_dir`), so same-type backends never share one
    ``<backend_type>.db`` / ``action_events.jsonl`` and clobber one another on
    checkpoint restore.
    """
    seen: dict[str, str] = {}
    for label, backend_config in entries:
        # Resolve the db path through the same helper ``create_backend_app`` uses
        # so the guard checks the exact path that will be opened, including any
        # configured ``params.db_path`` override.
        configured_params = backend_config.get("params") or {}
        db_key = resolve_backend_db_path(
            str(backend_config.get("output_dir") or ""),
            str(backend_config["backend_type"]),
            db_path=configured_params.get("db_path"),
        )
        if db_key in seen:
            raise ValueError(
                f"Backends {seen[db_key]!r} and {label!r} resolve to the same backend "
                f"database path {db_key!r}; checkpoint restore would clobber one with the other. "
                "Give them distinct names or backend output paths."
            )
        seen[db_key] = label


def _gm_output_dir(cfg: DictConfig, gm_name: str, *, isolate: bool) -> str:
    """A game master's directory: the run's, or ``<output>/<gm_name>`` beside other GMs.

    Several backends of one game master nest one level further, under their names.
    """
    root = str(OmegaConf.select(cfg, "output_dir", default="") or "")
    return os.path.join(root, gm_name) if isolate else root


def _gm_tool_calling_mode(explicit: Any, alias: Any, *, path: str) -> str:
    """Resolve a per-GM tool-calling mode from the scalar ``tool_calling`` override.

    The single supported per-GM spelling is a scalar ``tool_calling: <none|single|multi>``
    (a sibling to the scalar ``action_mode``). Returns '' (unset) when ``tool_calling``
    is absent — the global ``sim.tool_calling.mode`` then governs. The retired
    ``tool_calling_mode`` key and the ``tool_calling: {mode: ...}`` block form each raise
    a migration error pointing at the scalar spelling (``explicit`` is the value of the
    retired ``tool_calling_mode`` key, ``alias`` the value of ``tool_calling``).
    """
    if explicit is not None:
        raise ValueError(
            f"{path}.tool_calling_mode is retired; use the scalar "
            f"{path}.tool_calling: <none|single|multi> instead."
        )
    if alias is None:
        return ""
    if isinstance(alias, Mapping):
        raise ValueError(
            f"{path}.tool_calling must be a scalar mode string (none|single|multi); "
            f"the '{{mode: ...}}' block form is retired — write {path}.tool_calling: <mode>."
        )
    return str(alias).strip()


_DEFAULT_GM_CLASS_PATH = f"{ComponentGameMaster.__module__}.{ComponentGameMaster.__qualname__}"


# Keys an entry of env.gm_orchestration.gms may set.
GM_ALLOWED_KEYS = frozenset(
    {
        "gm_name",
        "name",
        "class_path",
        "sequence",
        "mode",
        "backend",
        "backends",
        "components",
        "restore",
        "action_mode",
        "tool_calling_mode",
        "tool_calling",
    }
)


def _gm_spec(
    *,
    path: str,
    index: int,
    gm_name: str,
    class_path: str,
    sequence: int,
    mode: str,
    backend: Mapping[str, Any],
    components: Mapping[str, Any],
    action_mode: Any,
    tool_calling_mode: Any,
    tool_calling: Any,
    backends: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """One GM's resolved spec; ``path`` is where it sits in the config (for errors)."""
    return {
        "gm_name": gm_name,
        "class_path": class_path,
        "sequence": sequence,
        "mode": mode,
        "backend": dict(backend),
        "backend_path": f"{path}.backend",
        "backends": {str(name): dict(entry) for name, entry in (backends or {}).items()},
        "backends_path": f"{path}.backends",
        "components": dict(components),
        "action_mode": str(action_mode or "").strip(),
        "tool_calling_mode": _gm_tool_calling_mode(tool_calling_mode, tool_calling, path=path),
        "index": index,
        "resolve_path": f"{path}.components.resolve",
    }


def _backend_or_backends(
    raw_backend: Any, raw_backends: Any, *, path: str
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """A GM's ``backend`` block, or its named ``backends`` blocks (exactly one is set)."""
    backend = _plain_mapping(raw_backend)
    backends = {
        str(name): _plain_mapping(entry) for name, entry in _plain_mapping(raw_backends).items()
    }
    if backend and backends:
        raise ValueError(
            f"{path} sets both backend and backends; a game master has one backend or "
            "several (set the other to null)."
        )
    if not backend and not backends:
        raise ValueError(f"{path}.backend (or backends, for several) is required.")
    for name, entry in backends.items():
        unsupported = sorted(set(entry) - BACKEND_ALLOWED_KEYS)
        if unsupported:
            raise ValueError(
                f"Unsupported config key(s) under {path}.backends.{name}: {unsupported}"
            )
    return backend, backends


def _resolve_gm_specs(cfg: DictConfig) -> list[dict[str, Any]]:
    """The GM specs: the single ``env.gm``, or each ``env.gm_orchestration.gms`` entry."""
    default_class_path = str(
        OmegaConf.select(cfg, "env.gm.class_path", default=None) or _DEFAULT_GM_CLASS_PATH
    )
    default_name = str(OmegaConf.select(cfg, "env.gm.name", default=None) or "environment_gm")
    gm_specs_raw = OmegaConf.select(cfg, "env.gm_orchestration.gms", default=None)
    if not isinstance(gm_specs_raw, Sequence) or isinstance(gm_specs_raw, str) or not gm_specs_raw:
        backend, backends = _backend_or_backends(
            OmegaConf.select(cfg, "env.gm.backend", default=None),
            OmegaConf.select(cfg, "env.gm.backends", default=None),
            path="env.gm",
        )
        return [
            _gm_spec(
                path="env.gm",
                index=0,
                gm_name=default_name,
                class_path=default_class_path,
                sequence=0,
                mode="shared",
                backend=backend,
                backends=backends,
                components=_gm_components_cfg(cfg),
                action_mode=OmegaConf.select(cfg, "env.gm.action_mode", default=""),
                tool_calling_mode=OmegaConf.select(cfg, "env.gm.tool_calling_mode"),
                tool_calling=OmegaConf.select(cfg, "env.gm.tool_calling"),
            )
        ]

    specs: list[dict[str, Any]] = []
    for idx, gm_raw in enumerate(gm_specs_raw):
        path = f"env.gm_orchestration.gms[{idx}]"
        if not isinstance(gm_raw, Mapping):
            raise ValueError(f"{path} must be a mapping.")
        unsupported = sorted(set(gm_raw) - GM_ALLOWED_KEYS)
        if unsupported:
            raise ValueError(f"Unsupported config key(s) under {path}: {unsupported}")
        backend, backends = _backend_or_backends(
            gm_raw.get("backend"), gm_raw.get("backends"), path=path
        )
        components = _plain_mapping(gm_raw.get("components"))
        _validate_components_cfg(components, path=f"{path}.components")
        if backend:
            _backend_config(cfg, backend, path=f"{path}.backend")
        gm_name = str(gm_raw.get("gm_name", gm_raw.get("name", default_name)) or "").strip()
        if not gm_name:
            raise ValueError(f"{path} is missing gm_name/name.")
        specs.append(
            _gm_spec(
                path=path,
                index=idx,
                gm_name=gm_name,
                class_path=str(gm_raw.get("class_path", default_class_path) or "").strip(),
                sequence=int(gm_raw.get("sequence", idx)),
                mode=str(gm_raw.get("mode", "shared") or "shared").strip(),
                backend=backend,
                backends=backends,
                components=components,
                action_mode=gm_raw.get("action_mode", ""),
                tool_calling_mode=gm_raw.get("tool_calling_mode"),
                tool_calling=gm_raw.get("tool_calling"),
            )
        )

    names = [str(spec["gm_name"]) for spec in specs]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"Duplicate GM names in env.gm_orchestration.gms: {duplicates}")
    return specs


def _resolve_flow_chains(
    cfg: DictConfig,
    gm_specs: list[dict[str, Any]],
    declared_flows: set[str],
) -> dict[str, list[str | None | BranchSpec]]:
    if not gm_specs:
        return {}

    gm_names = {str(spec["gm_name"]) for spec in gm_specs}
    gm_sequences = {str(spec["gm_name"]): int(spec["sequence"]) for spec in gm_specs}
    default_gm = str(min(gm_specs, key=lambda item: int(item["sequence"]))["gm_name"])

    chains = _configured_flow_chains(cfg, gm_names)
    # Every other declared flow (and the implicit default flow) runs on the
    # lowest-sequence GM alone.
    for flow in sorted(declared_flows):
        chains.setdefault(flow, [default_gm])
    chains.setdefault(DEFAULT_FLOW_TAG, [default_gm])

    for flow_name, gm_chain in chains.items():
        _validate_serial_chain(flow_name, gm_chain, gm_sequences)
    return chains


def _configured_flow_chains(
    cfg: DictConfig, gm_names: set[str]
) -> dict[str, list[str | None | BranchSpec]]:
    """Parse ``env.gm_orchestration.flow_bindings.flow_to_gms`` into per-flow chains."""
    gm_orchestration_cfg = getattr(cfg.env, "gm_orchestration", None)
    bindings = getattr(gm_orchestration_cfg, "flow_bindings", None)
    if not isinstance(bindings, Mapping):
        return {}
    unsupported = sorted(str(key) for key in bindings if str(key) != "flow_to_gms")
    if unsupported:
        raise ValueError(
            f"Unsupported config key(s) under env.gm_orchestration.flow_bindings: {unsupported}"
        )
    flow_to_gms = bindings.get("flow_to_gms", {})
    if not isinstance(flow_to_gms, Mapping):
        if flow_to_gms:
            raise ValueError("env.gm_orchestration.flow_bindings.flow_to_gms must be a mapping.")
        return {}
    chains: dict[str, list[str | None | BranchSpec]] = {}
    for flow, gm_chain in flow_to_gms.items():
        flow_name = str(flow).strip()
        if flow_name:
            chains[flow_name] = _parse_flow_chain(flow_name, gm_chain, gm_names)
    return chains


def _parse_flow_chain(
    flow_name: str, gm_chain: Any, gm_names: set[str]
) -> list[str | None | BranchSpec]:
    """Parse one flow's ``flow_to_gms`` value into its chain entries.

    An entry is a GM name, ``None``/empty (an "empty slot": the flow idles that
    stage — only meaningful under multi_gm_staged), or a {branch: ...} node that
    fans the flow's agents across several GMs at one stage.
    """
    if isinstance(gm_chain, str):
        gm_chain_list: list[Any] = [gm_chain]
    elif isinstance(gm_chain, Sequence) and not isinstance(gm_chain, (str, bytes)):
        gm_chain_list = list(gm_chain)
    else:
        raise ValueError(
            f"flow_to_gms['{flow_name}'] must be a string or a list of GM names "
            "and/or {branch: ...} nodes."
        )
    resolved: list[str | None | BranchSpec] = []
    branch_count = 0
    for entry in gm_chain_list:
        if isinstance(entry, (Mapping, DictConfig)):
            resolved.append(_parse_branch(flow_name, entry, gm_names))
            branch_count += 1
        elif entry is None:
            resolved.append(None)
        else:
            resolved.append(str(entry).strip() or None)
    if branch_count > 1:
        raise ValueError(
            f"flow_to_gms['{flow_name}'] has {branch_count} branch nodes; at most "
            "one branch per chain is supported."
        )
    # Trailing empty slots have no effect, so trim them.
    while resolved and resolved[-1] is None:
        resolved.pop()
    if not any(isinstance(item, (str, BranchSpec)) for item in resolved):
        raise ValueError(f"flow_to_gms['{flow_name}'] cannot be empty.")
    unknown = [gm for gm in resolved if isinstance(gm, str) and gm not in gm_names]
    if unknown:
        raise ValueError(f"Unknown GMs in flow_to_gms['{flow_name}']: {unknown}")
    return resolved


def _validate_serial_chain(
    flow_name: str,
    gm_chain: list[str | None | BranchSpec],
    gm_sequences: dict[str, int],
) -> None:
    """Reject a chain whose GMs repeat or do not rise strictly by sequence.

    Each non-idle position contributes a sequence band: a single GM is a point band
    [seq, seq]; a branch spans [min, max] over its choices. Positions must be
    strictly increasing band-to-band, so a branch occupies one stage that sits
    cleanly between its neighbours (and the whole chain has no duplicate GM).
    """
    positions: list[tuple[int, int]] = []
    all_names: list[str] = []
    for entry in gm_chain:
        names = flow_chain_gm_names([entry])
        if not names:
            continue
        seqs = [gm_sequences[name] for name in names]
        positions.append((min(seqs), max(seqs)))
        all_names.extend(names)
    if len(set(all_names)) != len(all_names):
        raise ValueError(f"Flow '{flow_name}' has duplicate GMs in chain: {gm_chain}")
    for (_, left_max), (right_min, _) in itertools.pairwise(positions):
        if left_max >= right_min:
            raise ValueError(
                "Flow chain must be strictly serial by sequence for multi-GM flows: "
                f"flow='{flow_name}' chain={gm_chain}. "
                "Ensure each subsequent GM (or branch) has a higher sequence number."
            )


def resolve_flow_chains(cfg: DictConfig) -> dict[str, list[str | None | BranchSpec]]:
    """Resolve the flow -> GM-sequence routing topology from config.

    This is engine/scheduling config (the step strategy and the checkpoint replay
    router consume it), NOT game-master state. Exposed so callers that build the
    engine/restore path (``session.py``) can source the chains directly from config
    rather than introspecting them off a constructed game master. A chain entry is a GM
    name, ``None`` (an idle slot), or a :class:`BranchSpec` (a ``{branch: ...}`` node).
    """
    gm_specs = _resolve_gm_specs(cfg)
    declared_flows = _collect_declared_flow_tags(cfg)
    return _resolve_flow_chains(cfg, gm_specs, declared_flows)


def flow_chain_gm_names(chain: Sequence[Any]) -> list[str]:
    """Every concrete GM name a flow chain can route to, branch choices included.

    Used where a branch must be treated as "any of its choices": per-GM owned-flow
    derivation and the checkpoint-restore chain view.
    """
    names: list[str] = []
    for entry in chain:
        if isinstance(entry, BranchSpec):
            names.extend(entry.choices)
        elif isinstance(entry, str):
            names.append(entry)
    return names


def collapse_flow_chains(
    chains: Mapping[str, Sequence[Any]],
) -> dict[str, list[str | None]]:
    """Flatten branch nodes to their choices so non-routing consumers see plain names.

    The step strategy needs the rich chains (with ``BranchSpec`` routers); checkpoint
    restore only needs the set of GMs a flow can reach, so each branch is spread inline
    into its choices. Position is not meaningful to restore, so spreading is sufficient.
    """
    collapsed: dict[str, list[str | None]] = {}
    for flow, chain in chains.items():
        out: list[str | None] = []
        for entry in chain:
            if isinstance(entry, BranchSpec):
                out.extend(entry.choices)
            else:
                out.append(entry)
        collapsed[flow] = out
    return collapsed


def _parse_branch(flow_name: str, raw: Any, gm_names: set[str]) -> BranchSpec:
    """Parse a ``{branch: {router, choices}}`` chain node into a :class:`BranchSpec`.

    Validates only the static shape here (>= 2 known, distinct choices); the router is
    built later by the engine, and the branch's sequence band is checked against its
    chain neighbours by the caller.
    """
    data = OmegaConf.to_container(raw, resolve=True) if isinstance(raw, DictConfig) else dict(raw)
    if not isinstance(data, Mapping) or "branch" not in data:
        raise ValueError(
            f"flow_to_gms['{flow_name}'] chain entry must be a GM name, null, or a "
            f"{{branch: ...}} node; got {data!r}."
        )
    branch = dict(data.get("branch") or {})
    choices = tuple(str(c).strip() for c in (branch.get("choices") or []) if str(c).strip())
    if len(choices) < 2:
        raise ValueError(
            f"branch in flow_to_gms['{flow_name}'] needs at least 2 choices, got {list(choices)}."
        )
    if len(set(choices)) != len(choices):
        raise ValueError(f"branch in flow_to_gms['{flow_name}'] has duplicate choices: {choices}.")
    unknown = [c for c in choices if c not in gm_names]
    if unknown:
        raise ValueError(
            f"branch in flow_to_gms['{flow_name}'] references unknown GM(s): {unknown}."
        )
    router_slot = dict(branch.get("router") or {})
    return BranchSpec(choices=choices, router_slot=router_slot)


def build_game_masters(cfg: DictConfig) -> list[GameMasterConfig]:
    """Build the GM specs from a config the session has already validated."""
    gm_specs = _resolve_gm_specs(cfg)
    declared_flows = _collect_declared_flow_tags(cfg)
    flow_chains = _resolve_flow_chains(cfg, gm_specs, declared_flows)

    projection = RuntimeProjection.from_cfg(cfg)
    # Place every backend (a GM's, or each of its several) in its own directory and
    # reject db-path collisions before constructing GMs, so same-type backends can't
    # clobber each other.
    isolate = len(gm_specs) > 1
    output_dir_by_gm: dict[str, str] = {}
    backend_config_by_gm: dict[str, dict[str, Any]] = {}
    member_configs_by_gm: dict[str, dict[str, dict[str, Any]]] = {}
    placed: list[tuple[str, dict[str, Any]]] = []
    for spec in gm_specs:
        gm_name = str(spec["gm_name"])
        gm_dir = output_dir_by_gm[gm_name] = _gm_output_dir(cfg, gm_name, isolate=isolate)
        keep_finished = _may_use_finish_action(cfg, gm_name)
        if not spec["backends"]:
            backend_config = backend_config_by_gm[gm_name] = {
                **_backend_config(cfg, spec["backend"], path=str(spec["backend_path"])),
                "keep_finished": keep_finished,
                "output_dir": gm_dir,
            }
            placed.append((gm_name, backend_config))
            continue
        members: dict[str, dict[str, Any]] = {}
        for name, entry in spec["backends"].items():
            members[name] = {
                **_backend_config(cfg, entry, path=f"{spec['backends_path']}.{name}"),
                "keep_finished": keep_finished,
                "output_dir": os.path.join(gm_dir, name),
            }
            placed.append((f"{gm_name}.{name}", members[name]))
        member_configs_by_gm[gm_name] = members
    _reject_shared_databases(placed)

    game_masters: list[GameMasterConfig] = []
    for spec in gm_specs:
        gm_name = str(spec["gm_name"])
        # owned_flows is the per-GM scalar derivation the GM still needs (component
        # routing); the full flow_chains topology is engine config and no longer
        # copied onto every GM. See resolve_flow_chains / the step strategy.
        owned_flows = [
            flow for flow, chain in flow_chains.items() if gm_name in flow_chain_gm_names(chain)
        ]
        gm_components_cfg = dict(spec["components"])
        action_prompt_params = dict(
            dict(gm_components_cfg.get("action_prompt", {}) or {}).get("params", {}) or {}
        )
        # Per-GM overrides fall back to the global projection when unset (today's behavior).
        eff_action_mode = normalize_action_mode(spec.get("action_mode")) or projection.action_mode
        eff_tool_calling_mode = (
            normalize_tool_calling_mode(spec.get("tool_calling_mode"))
            or projection.tool_calling_mode
        )
        _, resolve_class = selected_resolve_class(gm_components_cfg.get("resolve"))
        validate_resolve_tool_calling(
            tool_calling_mode=eff_tool_calling_mode,
            resolve_class=resolve_class,
            resolve_path=str(spec["resolve_path"]),
        )
        action_prompt = _build_action_prompt(
            cfg,
            action_mode=eff_action_mode,
            tool_calling_mode=eff_tool_calling_mode,
            action_prompt_params=action_prompt_params,
        )
        backend_params: dict[str, Any] = (
            {
                "backends": member_configs_by_gm[gm_name],
                "output_dir": output_dir_by_gm[gm_name],
            }
            if spec["backends"]
            else {"backend_config": backend_config_by_gm[gm_name]}
        )
        gm_params = {
            "name": gm_name,
            **backend_params,
            "components": gm_components_cfg,
            # Component errors name this GM's own config path, not env.gm's.
            "components_path": str(spec["resolve_path"]).rsplit(".", 1)[0],
            "action_prompt_template": action_prompt,
            "action_mode": eff_action_mode,
            "tool_calling_mode": eff_tool_calling_mode,
            "sim_roles": {},
            "agent_flow_tags": {},
            "owned_flows": owned_flows,
            "prompt_config": dict(action_prompt_params),
            "sequence": int(spec["sequence"]),
            "mode": str(spec["mode"]),
        }
        game_masters.append(
            GameMasterConfig(
                class_path=str(spec["class_path"]),
                params=gm_params,
            )
        )

    return game_masters
