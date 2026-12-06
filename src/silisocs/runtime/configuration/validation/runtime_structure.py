"""Framework-owned config sections: allowed keys, slot shapes, and engine knobs.

``params`` blocks stay open (they are strict constructor arguments, checked at
build); everything else the framework reads has a fixed vocabulary, so a typo'd
key fails here instead of silently falling back to a default.
"""

import difflib
from collections.abc import Mapping
from typing import Any

from omegaconf import DictConfig, ListConfig, OmegaConf

from silisocs.environments.gm.components.roles import COMPONENT_ROLES
from silisocs.runtime.configuration.validation._persona import uses_persona_builder
from silisocs.runtime.model_fields import MODEL_FIELDS

# Shared config-key vocabularies (single source of truth for both the config
# validator here and the GM-spec builder in construction/game_masters.py).
BACKEND_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"type", "class_path", "params", "enabled_actions", "excluded_actions", "action_aliases"}
)
# Framework-defined keys under sim.engine.step.params. The engine consumes
# agent_to_flow/gm_turn_policies/gm_concurrency_caps; flow_order/flow_turn_policies
# are resolved and injected into any step strategy (built-in or class_path) that
# declares them. A built-in strategy takes only these keys; a class_path strategy
# may add its own (strict at build).
ENGINE_STEP_PARAM_KEYS: frozenset[str] = frozenset(
    {"flow_order", "agent_to_flow", "gm_turn_policies", "gm_concurrency_caps", "flow_turn_policies"}
)
# The uniform policy-slot shape ({built_in|class_path, params}) used by every
# sim.engine sub-slot.
_POLICY_SLOT_KEYS: frozenset[str] = frozenset({"built_in", "class_path", "params"})
# sim.checkpoint keys (``branch`` is validated by runtime/execution/branching.py).
_CHECKPOINT_KEYS: set[str] = {
    "every_n_steps",
    "explicit_steps",
    "source_run",
    "source_step",
    "auto_resume",
    "branch",
    "save",
    "restore",
}
# The two named rates every ``activity_transition_rates`` entry may declare. They
# are named, never positional, so neither number's meaning depends on its order.
_ACTIVITY_RATE_KEYS: tuple[str, ...] = ("inactive_to_active", "active_to_inactive")
# Retired config keys -> (current spelling, where the user changes it). A renamed
# key is never silently aliased: carrying the old spelling fails the run with a
# message naming both spellings (see ``_reject_renamed_keys``).
_RENAMED_CONFIG_KEYS: dict[str, tuple[str, str]] = {
    "output_rootname": (
        "output_dir",
        "your scenario's conf/world/*.yaml (the universal run params block)",
    ),
}


def validate_runtime_structure(cfg: DictConfig) -> None:
    """Validate framework-owned config sections while leaving params open."""
    _reject_renamed_keys(cfg)
    _reject_root_probes_block(cfg)
    _assert_allowed_keys(cfg, "agents.builder", {"class_path", "params"})
    _assert_allowed_keys(cfg, "agents.persona_pipeline", {"defaults", "classes"})
    _validate_persona_classes(cfg)

    _assert_allowed_keys(
        cfg,
        "env",
        {"gm", "gm_orchestration"},
    )
    _assert_allowed_keys(
        cfg,
        "env.gm",
        {
            "backend",
            "backends",
            "components",
            "name",
            "class_path",
            "action_mode",
            "tool_calling_mode",
            "tool_calling",
        },
    )
    _assert_allowed_keys(cfg, "env.gm.backend", set(BACKEND_ALLOWED_KEYS))
    _assert_allowed_keys(cfg, "env.gm_orchestration", {"gms", "flow_bindings"})
    _assert_allowed_keys(cfg, "env.gm_orchestration.flow_bindings", {"flow_to_gms"})
    _assert_allowed_keys(cfg, "env.gm.components", set(COMPONENT_ROLES))
    for slot in COMPONENT_ROLES:
        _assert_component_slot(cfg, f"env.gm.components.{slot}")

    _assert_allowed_keys(
        cfg,
        "sim",
        {
            "llm",
            "max_concurrent_actions",
            "action_mode",
            "tool_calling",
            "prompt_additions",
            "initialization",
            "memory",
            "checkpoint",
            "engine",
            "telemetry",
            "roleplaying_instructions",
            # Read only by Studio's cost estimate; a run ignores it.
            "preflight",
        },
    )
    _assert_allowed_keys(
        cfg, "sim.preflight", {"prompt_tokens_per_call", "completion_tokens_per_call"}
    )
    _assert_allowed_keys(cfg, "sim.memory", set(_POLICY_SLOT_KEYS))
    _assert_allowed_keys(cfg, "sim.tool_calling", {"mode"})
    _assert_allowed_keys(cfg, "sim.prompt_additions", {"action_count_guidance"})
    _assert_allowed_keys(cfg, "sim.initialization", {"agents", "game_masters", "simulation"})
    for phase in ("agents", "game_masters", "simulation"):
        _assert_allowed_keys(cfg, f"sim.initialization.{phase}", set(_POLICY_SLOT_KEYS))
    _assert_allowed_keys(cfg, "sim.checkpoint", _CHECKPOINT_KEYS)
    _assert_allowed_keys(cfg, "sim.checkpoint.save", set(_POLICY_SLOT_KEYS))
    _assert_allowed_keys(cfg, "sim.checkpoint.restore", set(_POLICY_SLOT_KEYS))
    _assert_allowed_keys(cfg, "sim.telemetry", {"record_active_agent_names"})
    # ``pricing`` is telemetry-only (cost reporting): read by the usage summary,
    # ignored by model construction/dedup (build_global_llm_config reads only
    # MODEL_FIELDS), so it must be allowed here without entering MODEL_FIELDS.
    _assert_allowed_keys(cfg, "sim.llm", set(MODEL_FIELDS) | {"pricing"})
    _assert_allowed_keys(cfg, "sim.llm.pricing", {"input_per_1m", "output_per_1m"})
    _reject_no_op_model_under_tool_calling(cfg)
    provider = OmegaConf.select(cfg, "sim.llm.provider")
    if provider is not None:
        from silisocs.runtime.language_models.catalog import (
            BUILT_IN_PROVIDERS,
            OPENAI_COMPATIBLE_PRESETS,
        )
        from silisocs.runtime.language_models.registry import get_llm_provider

        provider_text = str(provider)
        is_built_in = (
            provider_text in BUILT_IN_PROVIDERS or provider_text in OPENAI_COMPATIBLE_PRESETS
        )
        is_registered = get_llm_provider(provider_text) is not None
        is_class_path = "." in provider_text
        if not (is_built_in or is_registered or is_class_path):
            raise ValueError(
                f"Unsupported sim.llm.provider: {provider!r}. Use a built-in "
                f"({', '.join(BUILT_IN_PROVIDERS)}), an OpenAI-compatible preset "
                f"({', '.join(sorted(OPENAI_COMPATIBLE_PRESETS))}), a provider "
                "registered via @register_llm_provider, or a class path."
            )
    _assert_allowed_keys(
        cfg,
        "sim.engine",
        {
            "class_path",
            "params",
            "loop",
            "step",
            "turn_policy",
            "participation",
            "executor",
            "control",
        },
    )
    executor = OmegaConf.select(cfg, "sim.engine.executor")
    if executor is not None and str(executor).strip().lower() not in {"threads", "asyncio"}:
        raise ValueError(
            f"Unsupported sim.engine.executor: {executor!r}. Use 'threads' (default) or 'asyncio'."
        )
    _validate_control_config(cfg)
    _validate_engine_slots(cfg)
    _assert_allowed_keys(cfg, "eval", {"probes"})
    # ``eval.probes.enabled`` is the classic typo: the switch is deployment.enabled.
    _assert_allowed_keys(
        cfg, "eval.probes", {"deployment", "schedule", "probes", "probe_lib_module"}
    )
    _validate_interventions_config(cfg)
    print("✓ Runtime section validation passed")


def _reject_renamed_keys(cfg: DictConfig) -> None:
    """Fail loudly on config keys that were renamed, never silently alias them.

    A renamed key that merely stopped being read is the worst failure mode this
    codebase has: the composed config still carries it, nothing complains, and
    the run silently uses the default instead. Each entry names the old key, the
    new key, and the file the user has to edit.
    """
    absent = object()
    for old_key, (new_key, where) in _RENAMED_CONFIG_KEYS.items():
        # A sentinel default, not None: an explicit ``output_rootname:`` with an
        # empty/null value is still the retired key and must still fail.
        if OmegaConf.select(cfg, old_key, default=absent) is absent:
            continue
        raise ValueError(
            f"'{old_key}' was renamed to '{new_key}'. Rename the key in {where} "
            f"(and in any override you pass, e.g. '++{new_key}=<path>'). "
            f"'{old_key}' is no longer read by the runtime."
        )


def _reject_root_probes_block(cfg: DictConfig) -> None:
    """Fail on a ``probes:`` block at the CONFIG ROOT — nothing reads it.

    Probes live at ``eval.probes``. A ``probes:`` block written into a scenario's
    ``conf/world/default.yaml`` lands at the root instead, because that file
    carries ``# @package _global_``; the run then completes normally and emits
    ZERO probe events, silently dropping the scenario's measurement instrument.
    Only the flat ``conf/eval.yaml`` (merged under ``eval``) reaches the deployer.
    """
    absent = object()
    if OmegaConf.select(cfg, "probes", default=absent) is absent:
        return
    raise ValueError(
        "Config error: a root-level `probes:` block is not read by anything.\n"
        "Probes are configured at `eval.probes`, never at the config root.\n\n"
        "Move the block into your scenario's flat conf/eval.yaml, whose top-level "
        "keys are merged under `eval`:\n\n"
        "  # <scenario>/conf/eval.yaml   (no @package directive)\n"
        "  probes:\n"
        "    deployment:\n"
        "      enabled: true\n"
        "      start_step: 1\n"
        "      every_n_steps: 1\n"
        "    probes:\n"
        "      my_probe:\n"
        "        probe_name: my_probe\n"
        "        probe_type: BinaryProbe\n"
        "        probe_data:\n"
        "          name: MyProbe\n"
        "          question: 'Answer yes or no.'\n\n"
        "A `probes:` block in conf/world/default.yaml lands at the root because that "
        "file declares `# @package _global_`, so the run would succeed with zero probe "
        "events. See docs/configuration.md."
    )


def _reject_no_op_model_under_tool_calling(cfg: DictConfig) -> None:
    """Fail when the no-op model is paired with tool-call parsing.

    ``sim.llm.disabled=true`` (equivalently ``sim.llm.provider=disabled``) builds
    :class:`NoLanguageModel`, whose ``sample_tool_calls`` returns an EMPTY list.
    Under ``sim.tool_calling.mode: single|multi`` — the packaged default is
    ``single`` — the agent layer raises on that empty result, so every agent turn
    of the run fails and no action is ever committed. That is a config the run
    cannot legitimately continue past, so it fails at build instead of producing a
    100%-degraded run that looks like it worked.
    """
    disabled_flag = bool(OmegaConf.select(cfg, "sim.llm.disabled") or False)
    provider = str(OmegaConf.select(cfg, "sim.llm.provider") or "").strip().lower()
    if not disabled_flag and provider != "disabled":
        return
    mode = str(OmegaConf.select(cfg, "sim.tool_calling.mode") or "none").strip().lower()
    if mode == "none":
        return
    selector = "sim.llm.disabled=true" if disabled_flag else "sim.llm.provider=disabled"
    raise ValueError(
        f"Config error: {selector} cannot be combined with sim.tool_calling.mode="
        f"{mode!r}.\n"
        "The disabled provider is a no-op model: it answers a tool-call action spec "
        "with an empty tool-call list, which the agent layer rejects — so EVERY agent "
        "turn would fail and the run would commit no actions.\n\n"
        "Pick one:\n"
        "  - sim.llm.provider=scripted  (deterministic offline model that DOES answer "
        "tool calls; drop sim.llm.disabled) — use this for a smoke run\n"
        "  - sim.tool_calling.mode=none (keep the no-op model; agents then emit plain "
        "text that the parsed_action/generic_action resolve components read)\n\n"
        "This check reads the top-level sim.tool_calling.mode only; a per-GM "
        "env.gm.tool_calling.mode / env.gm_orchestration.gms.<name>.tool_calling.mode "
        "override does not exempt it."
    )


def _validate_persona_classes(cfg: DictConfig) -> None:
    """Reject unknown sub-keys under ``agents.persona_pipeline.classes.<class>``.

    The persona-pipeline builder reads a fixed set of sub-keys, so anything else is a
    typo that would otherwise be silently ignored (``flow_tags`` instead of
    ``flow_tag`` leaves every agent in the default flow). A custom
    ``agents.builder.class_path`` defines its own class vocabulary, so the check is
    skipped there.
    """
    if not uses_persona_builder(cfg):
        return
    classes = OmegaConf.select(cfg, "agents.persona_pipeline.classes")
    if not isinstance(classes, (Mapping, DictConfig)):
        return
    # Imported lazily: construction imports this module, so a top-level import
    # would be circular.
    from silisocs.runtime.construction.agent_builders.persona_pipeline import PERSONA_CLASS_KEYS

    for class_name, class_cfg in classes.items():
        if not isinstance(class_cfg, (Mapping, DictConfig)):
            continue
        for key in (str(k) for k in class_cfg):
            if key in PERSONA_CLASS_KEYS:
                continue
            close = difflib.get_close_matches(key, sorted(PERSONA_CLASS_KEYS), n=1, cutoff=0.6)
            suggestion = f" Did you mean `{close[0]}`?" if close else ""
            raise ValueError(
                f"Unsupported config key `{key}` under "
                f"agents.persona_pipeline.classes.{class_name}.{suggestion} "
                f"Known keys: {sorted(PERSONA_CLASS_KEYS)}. Per-agent constructor "
                "arguments belong under `params`."
            )


def _validate_control_config(cfg: DictConfig) -> None:
    """Validate the optional ``sim.engine.control`` interactive-run slot."""
    control = OmegaConf.select(cfg, "sim.engine.control")
    if control is None:
        return
    _assert_allowed_keys(
        cfg,
        "sim.engine.control",
        # A standard slot ({built_in|class_path, params}) plus the built-ins' own
        # top-level knobs. `class_path`/`params` are what `build_run_control` reads
        # for a custom controller, so omitting them here made that seam unreachable
        # from config.
        {"built_in", "class_path", "params", "start_paused", "control_file", "poll_interval"},
    )
    built_in = str(OmegaConf.select(cfg, "sim.engine.control.built_in") or "none").strip()
    if built_in not in {"none", "stdin", "control_file"}:
        raise ValueError(
            f"Unsupported sim.engine.control.built_in: {built_in!r}. "
            "Use 'none' (default), 'stdin', or 'control_file'."
        )
    start_paused = OmegaConf.select(cfg, "sim.engine.control.start_paused")
    if start_paused is not None and not isinstance(start_paused, bool):
        raise ValueError("sim.engine.control.start_paused must be a boolean")
    poll_interval = OmegaConf.select(cfg, "sim.engine.control.poll_interval")
    if poll_interval is not None:
        if isinstance(poll_interval, bool) or not isinstance(poll_interval, (int, float)):
            raise ValueError("sim.engine.control.poll_interval must be a positive number")
        if float(poll_interval) <= 0:
            raise ValueError("sim.engine.control.poll_interval must be greater than zero")


def _validate_interventions_config(cfg: DictConfig) -> None:
    """Validate the optional top-level ``interventions`` schedule (if present)."""
    from silisocs.simulation_engines.interventions import validate_interventions

    validate_interventions(
        cfg, gm_names=_declared_gm_names(cfg), flow_names=_declared_flow_names(cfg)
    )


def _validate_engine_slots(cfg: DictConfig) -> None:
    """Validate the shape of each ``sim.engine`` sub-slot and its GM-scoped maps.

    Without this, a typo in the newest, most actively-configured knobs (e.g.
    ``sim.engine.step.buit_in`` or a bogus ``step.params`` key) would silently fall
    back to defaults instead of failing loudly.
    """
    _reject_retired_engine_path(OmegaConf.select(cfg, "sim.engine.class_path"))
    for slot in ("step", "loop", "turn_policy", "participation"):
        _assert_allowed_keys(cfg, f"sim.engine.{slot}", set(_POLICY_SLOT_KEYS))

    _validate_activity_transition_rates(cfg)

    # step.params keys are framework-defined for built-in step strategies; a custom
    # class_path step strategy may carry its own params, so only enforce for built-ins.
    step_class_path = OmegaConf.select(cfg, "sim.engine.step.class_path")
    if not step_class_path:
        step_params = OmegaConf.select(cfg, "sim.engine.step.params")
        if isinstance(step_params, (Mapping, DictConfig)) and "chain_execution" in step_params:
            # Preserve the dedicated migration hint (also raised at engine-build time)
            # instead of a generic "unsupported key" error.
            raise ValueError(
                "sim.engine.step.params.chain_execution has been removed. Select the "
                "traversal via sim.engine.step.built_in instead: 'multi_gm' (concurrent, "
                "the default), 'multi_gm_serial' (legacy flow-by-flow), or 'multi_gm_staged' "
                "(global per-stage barrier)."
            )
        _assert_allowed_keys(cfg, "sim.engine.step.params", _built_in_step_param_keys(cfg))

    _validate_gm_scoped_maps(cfg)


def _built_in_step_param_keys(cfg: DictConfig) -> set[str]:
    """The framework step keys plus the selected built-in strategy's own params.

    A built-in strategy with its own knobs (``autonomous``: ``actions_per_agent``,
    ...) declares them on its constructor; the strict build rejects a key it does not
    declare, so this preflight only needs to let them through.
    """
    # Lazy: the engine layer is heavier than this validation module needs at import.
    from silisocs.runtime.class_loading import supported_kwargs  # noqa: PLC0415
    from silisocs.simulation_engines.policies.factory import step_strategy_class  # noqa: PLC0415

    step_cfg = OmegaConf.select(cfg, "sim.engine.step")
    slot: dict[str, Any] = {}
    if isinstance(step_cfg, DictConfig):
        materialized = OmegaConf.to_container(step_cfg, resolve=True)
        if isinstance(materialized, Mapping):
            slot = {str(key): value for key, value in materialized.items()}
    declared = supported_kwargs(step_strategy_class(slot))
    return set(ENGINE_STEP_PARAM_KEYS) | (declared or set())


# Engine presets retired in the strategy-based refactor; a stale
# ``sim.engine.class_path`` naming one gets this migration hint, not an ImportError.
_RETIRED_ENGINE_PATHS = frozenset(
    {
        "silisocs.simulation_engines.base_engines.BaseRuntimeEngine",
        "silisocs.simulation_engines.base_engines.FlowRuntimeEngine",
        "silisocs.simulation_engines.base_engines.MultiGMRuntimeEngine",
    }
)
_RETIRED_ENGINE_MODULE = "silisocs.simulation_engines.multi_gm"


def _reject_retired_engine_path(class_path: Any) -> None:
    path = str(class_path or "")
    if path in _RETIRED_ENGINE_PATHS or path.split(".")[:3] == _RETIRED_ENGINE_MODULE.split("."):
        raise ValueError(
            f"Retired engine class_path {path!r}. The BaseRuntimeEngine/FlowRuntimeEngine/"
            "MultiGMRuntimeEngine presets and the silisocs.simulation_engines.multi_gm "
            "module were removed: traversal is now selected by sim.engine.step.built_in "
            "(base | flow | multi_gm | multi_gm_serial | multi_gm_staged) with no engine "
            "class_path. Drop sim.engine.class_path and set sim.engine.step.built_in instead."
        )


def _validate_activity_transition_rates(cfg: DictConfig) -> None:
    """Validate the shape of every ``activity_transition_rates`` entry.

    The canonical (and only) entry shape is a mapping naming its two rates
    explicitly — ``{inactive_to_active: <p>, active_to_inactive: <p>}`` — so the
    numbers are never positional. A bare pair (``user: [0.8, 0.1]``) or a scalar
    would otherwise survive composition and only surface at the first step, as
    "no entry matches agent X"; here it fails at validation, naming the shape.
    """
    path = "sim.engine.participation.params.activity_transition_rates"
    rates = OmegaConf.select(cfg, path)
    if rates is None:
        return
    if not isinstance(rates, (Mapping, DictConfig)):
        raise ValueError(f"{path} must be a mapping of agent name or sim role -> rates.")
    for key, entry in rates.items():
        where = f"{path}.{key}"
        if not isinstance(entry, (Mapping, DictConfig)):
            raise ValueError(
                f"{where} must be a mapping naming its rates explicitly, e.g. "
                "{inactive_to_active: 0.8, active_to_inactive: 0.1}; got "
                f"{type(entry).__name__}. Positional pairs are not supported."
            )
        declared = [name for name in _ACTIVITY_RATE_KEYS if entry.get(name) is not None]
        if not declared:
            raise ValueError(
                f"{where} declares neither 'inactive_to_active' nor 'active_to_inactive'. "
                "Declare at least one (the missing one mirrors it)."
            )
        for name in declared:
            try:
                value = float(entry[name])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{where}.{name} must be a number between 0 and 1.") from exc
            if not 0.0 <= value <= 1.0:
                raise ValueError(
                    f"{where}.{name} must be a probability between 0 and 1; got {value}."
                )


def _declared_gm_names(cfg: DictConfig) -> set[str]:
    """Collect GM names declared in config (single ``env.gm`` and/or orchestration)."""
    names: set[str] = set()
    single = OmegaConf.select(cfg, "env.gm.name")
    if single:
        names.add(str(single))
    gms = OmegaConf.select(cfg, "env.gm_orchestration.gms")
    if isinstance(gms, (list, ListConfig)):
        for gm in gms:
            if not isinstance(gm, (Mapping, DictConfig)):
                continue
            # Construction resolves each GM's name from ``gm_name`` first, then
            # ``name`` (build_game_masters); mirror that precedence so per-GM
            # validation (interventions, gm_turn_policies) sees the real names.
            name = gm.get("gm_name") or gm.get("name")
            if name:
                names.add(str(name))
    return names


def _declared_flow_names(cfg: DictConfig) -> set[str]:
    """Collect flow names statically declared in config, for preflight validation.

    Sources mirror how the engine materializes ``agent_flow_tags``: per-class
    ``flow_tag``, ``flow_order``, ``agent_to_flow`` values, and the keys of
    ``flow_bindings.flow_to_gms``. An empty set means flows are not statically
    known (e.g. a custom step strategy) and callers defer to fire-time checks;
    when any flow IS declared, the implicit ``default`` flow (agents without a
    ``flow_tag``) is included.
    """
    names: set[str] = set()
    classes = OmegaConf.select(cfg, "agents.persona_pipeline.classes")
    if isinstance(classes, (Mapping, DictConfig)):
        for spec in classes.values():
            if isinstance(spec, (Mapping, DictConfig)) and spec.get("flow_tag"):
                names.add(str(spec["flow_tag"]))
    flow_order = OmegaConf.select(cfg, "sim.engine.step.params.flow_order")
    if isinstance(flow_order, (list, ListConfig)):
        names.update(str(flow) for flow in flow_order if flow)
    agent_to_flow = OmegaConf.select(cfg, "sim.engine.step.params.agent_to_flow")
    if isinstance(agent_to_flow, (Mapping, DictConfig)):
        names.update(str(flow) for flow in agent_to_flow.values() if flow)
    flow_to_gms = OmegaConf.select(cfg, "env.gm_orchestration.flow_bindings.flow_to_gms")
    if isinstance(flow_to_gms, (Mapping, DictConfig)):
        names.update(str(flow) for flow in flow_to_gms if flow)
    if names:
        names.add("default")
    return names


def _validate_gm_scoped_maps(cfg: DictConfig) -> None:
    """Reject unknown GM names in the per-GM maps under ``sim.engine.step.params``.

    Mirrors the loud-failure standard set by the retired ``chain_execution`` knob:
    a typo'd GM key would otherwise silently no-op.
    """
    declared = _declared_gm_names(cfg)
    if not declared:
        return
    for key in ("gm_turn_policies", "gm_concurrency_caps"):
        mapping = OmegaConf.select(cfg, f"sim.engine.step.params.{key}")
        if not isinstance(mapping, (Mapping, DictConfig)):
            continue
        unknown = sorted(str(name) for name in mapping if str(name) not in declared)
        if unknown:
            raise ValueError(
                f"sim.engine.step.params.{key} references unknown game master(s) "
                f"{unknown}; declared GMs are {sorted(declared)}. Check the GM name(s)."
            )


def _assert_allowed_keys(cfg: DictConfig, path: str, allowed: set[str]) -> None:
    value = OmegaConf.select(cfg, path)
    if value is None:
        return
    if not isinstance(value, DictConfig):
        raise ValueError(f"{path} must be a mapping.")
    extras = sorted(str(key) for key in value if str(key) not in allowed)
    if extras:
        raise ValueError(f"Unsupported config key(s) under {path}: {extras}")


def validate_component_slot_shape(value: Any, *, path: str) -> None:
    """Validate one GM component slot's shape (allowed keys + nested instances).

    Accepts either a raw ``DictConfig`` node (config-validation phase) or an
    already-extracted mapping (GM-spec construction), so both phases share the
    same structural rules.
    """
    if not isinstance(value, (Mapping, DictConfig)):
        raise ValueError(f"{path} must be a mapping.")
    allowed = {"built_in", "class_path", "params", "instances", "flow_map"}
    extras = sorted(str(key) for key in value if str(key) not in allowed)
    if extras:
        raise ValueError(f"Unsupported config key(s) under {path}: {extras}")
    instances = value.get("instances")
    if instances is None:
        return
    if not isinstance(instances, (Mapping, DictConfig)):
        raise ValueError(f"{path}.instances must be a mapping.")
    for instance_name, instance_cfg in instances.items():
        instance_path = f"{path}.instances.{instance_name!s}"
        if not isinstance(instance_cfg, (Mapping, DictConfig)):
            raise ValueError(f"{instance_path} must be a mapping.")
        instance_extras = sorted(
            str(key) for key in instance_cfg if str(key) not in {"built_in", "class_path", "params"}
        )
        if instance_extras:
            raise ValueError(f"Unsupported config key(s) under {instance_path}: {instance_extras}")


def _assert_component_slot(cfg: DictConfig, path: str) -> None:
    value = OmegaConf.select(cfg, path)
    if value is None:
        return
    validate_component_slot_shape(value, path=path)
