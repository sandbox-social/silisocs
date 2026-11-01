"""Capability-based planning and validation for independent checkpoint branches.

Branching is deliberately a construction concern: a child is a new run whose
runtime is rebuilt from configuration and whose state is restored from one
explicit checkpoint. This module plans that operation (parent side) and
validates the composed child (child side) without importing Studio or naming
any backend implementation.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml
from omegaconf import DictConfig, OmegaConf

from silisocs.runtime.checkpointing import (
    checkpoint_has_backend_state,
    checkpoint_runtime_metadata,
    load_checkpoint_file,
    resolve_checkpoint_source,
)
from silisocs.runtime.execution.config_drift import config_drift, interpolated_paths, under
from silisocs.simulation_engines.control import (
    append_live_intervention,
    read_live_interventions,
)

# Config keys the branch launcher sets on every child (Studio strips them from the
# parent's argv before appending its own); a user override may not touch them.
LAUNCHER_MANAGED_KEYS = frozenset(
    {
        "output_dir",
        "hydra",
        "hydra.run.dir",
        "seed",
        "sim.checkpoint.source_run",
        "sim.checkpoint.source_step",
        "sim.checkpoint.auto_resume",
        "sim.engine.control.built_in",
        "sim.engine.control.control_file",
        "sim.engine.control.start_paused",
        "sim.checkpoint.branch.id",
        "sim.checkpoint.branch.group_id",
        "sim.checkpoint.branch.parent_run_id",
        "sim.checkpoint.branch.checkpoint_step",
        "sim.checkpoint.branch.mode",
        "sim.checkpoint.branch.continuation_seed",
        "sim.checkpoint.branch.override_keys",
    }
)
# Paths a child may differ from its parent in without a user override: run
# identity, checkpoint cadence/ancestry, and run control are launcher concerns.
_DRIFT_EXEMPT_PATHS = ("output_dir", "sim.checkpoint", "sim.engine.control")
_LINEAGE_FIELDS = (
    "id",
    "group_id",
    "parent_run_id",
    "checkpoint_step",
    "mode",
    "continuation_seed",
    "override_keys",
)
_OVERRIDE_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\[\]-]*$")
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class BranchSource:
    """One resolved, isolation-checked parent checkpoint, shared by a batch."""

    run: Path
    checkpoint_path: Path
    checkpoint_step: int
    num_steps: Any


@dataclass(frozen=True)
class BranchPlan:
    """Validated inputs for launching one independent continuation."""

    source_run: Path
    checkpoint_path: Path
    checkpoint_step: int
    mode: str
    continuation_seed: int | None
    overrides: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the portable plan payload exposed by Studio."""
        return {
            "source_run": str(self.source_run),
            "checkpoint_path": str(self.checkpoint_path),
            "checkpoint_step": self.checkpoint_step,
            "mode": self.mode,
            "continuation_seed": self.continuation_seed,
            "overrides": list(self.overrides),
        }

    @property
    def override_keys(self) -> list[str]:
        """Return the config keys this branch deliberately changes."""
        return [override_key(item) for item in self.overrides]

    @property
    def replaced_keys(self) -> frozenset[str]:
        """Keys a launcher strips from the parent's argv before appending the child's.

        The launcher-managed keys plus the user's overrides; an exact continuation
        keeps the parent's ``seed`` (only ``resample`` replaces it).
        """
        keys = LAUNCHER_MANAGED_KEYS | set(self.override_keys)
        return keys if self.mode == "resample" else keys - {"seed"}

    def launch_overrides(
        self, *, output_dir: str | Path, branch_id: str, group_id: str, parent_run_id: str
    ) -> list[str]:
        """The Hydra overrides that turn a parent's launch command into this child's.

        Append them (after :attr:`overrides`) to the parent argv with every
        :attr:`replaced_keys` assignment removed. Values render as JSON scalars,
        which Hydra parses back unchanged.
        """
        lineage = {
            "id": branch_id,
            "group_id": group_id,
            "parent_run_id": parent_run_id,
            "checkpoint_step": self.checkpoint_step,
            "mode": self.mode,
            "continuation_seed": self.continuation_seed,
            "override_keys": self.override_keys,
        }
        assignments: dict[str, Any] = {
            "++output_dir": str(output_dir),
            "hydra.run.dir": str(output_dir),
            "sim.checkpoint.source_run": str(self.source_run),
            "sim.checkpoint.source_step": self.checkpoint_step,
            "sim.checkpoint.auto_resume": False,
            **{f"sim.checkpoint.branch.{name}": lineage[name] for name in _LINEAGE_FIELDS},
        }
        if self.continuation_seed is not None:
            assignments["seed"] = self.continuation_seed
        return [f"{key}={_override_scalar(value)}" for key, value in assignments.items()]


def _override_scalar(value: Any) -> str:
    """Render a value as Hydra-safe JSON syntax (quoted strings, ``null``, lists)."""
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def override_key(override: str) -> str:
    """Return a normalized dotted key from one Hydra override."""
    text = str(override).strip()
    if not text or "=" not in text or text.startswith("~"):
        raise ValueError(f"Branch override must be a key=value assignment: {override!r}")
    key, value = text.split("=", 1)
    key = key.lstrip("+").strip()
    if not key or not value.strip() or not _OVERRIDE_KEY.fullmatch(key):
        raise ValueError(f"Invalid branch override: {override!r}")
    if any(character in text for character in ("\n", "\r", "\x00")):
        raise ValueError("Branch overrides must be single-line assignments")
    return key


def _validate_overrides(overrides: tuple[str, ...]) -> None:
    """Validate override syntax while leaving compatibility to runtime contracts."""
    seen: set[str] = set()
    for override in overrides:
        key = override_key(override)
        if key in seen:
            raise ValueError(f"Branch override {key!r} is assigned more than once")
        seen.add(key)
        # An ancestor (``sim.checkpoint={...}``) would reassign owned paths too.
        if any(under(key, path) or under(path, key) for path in LAUNCHER_MANAGED_KEYS):
            raise ValueError(f"Branch override {key!r} is managed by the branch launcher")


def _require_steps_after(num_steps: Any, step: int) -> None:
    if isinstance(num_steps, bool) or not isinstance(num_steps, int) or num_steps <= step:
        raise ValueError(
            f"num_steps must be an integer greater than checkpoint step {step} "
            f"(got {num_steps!r}); a branch must run at least one step"
        )


def _validate_backend_isolation(checkpoint: Mapping[str, Any]) -> None:
    if not checkpoint_has_backend_state(checkpoint):
        raise ValueError(
            "This checkpoint does not contain authoritative state for every game master; "
            "an independent branch cannot be created safely."
        )
    metadata = checkpoint_runtime_metadata(checkpoint)
    game_masters = metadata.get("game_masters")
    if not isinstance(game_masters, list) or not game_masters:
        raise ValueError("Checkpoint is missing game-master branch capability metadata")
    unsupported = [
        str(item.get("name") or "?")
        for item in game_masters
        if not isinstance(item, dict) or not item.get("supports_checkpoint_branching")
    ]
    if unsupported:
        raise ValueError(
            "Independent checkpoint branching is not supported by game master(s): "
            + ", ".join(unsupported)
        )


def _effective_config(run_dir: Path) -> dict[str, Any]:
    path = run_dir / "effective_config.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"Run has no effective_config.yaml: {path}")
    parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"Effective config must be a mapping: {path}")
    return parsed


def resolve_branch_source(
    source_run: str | Path, checkpoint_step: int | None = None
) -> BranchSource:
    """Resolve and isolation-check one parent checkpoint without mutating the parent."""
    source = Path(source_run).expanduser().resolve()
    checkpoint_path = resolve_checkpoint_source(source, checkpoint_step)
    checkpoint = load_checkpoint_file(checkpoint_path)
    step = checkpoint.get("step")
    if isinstance(step, bool) or not isinstance(step, int):
        raise ValueError("Checkpoint is missing its integer step")
    _validate_backend_isolation(checkpoint)
    return BranchSource(
        run=source,
        checkpoint_path=checkpoint_path,
        checkpoint_step=step,
        num_steps=_effective_config(source).get("num_steps"),
    )


def plan_branch(
    source: BranchSource,
    *,
    mode: str = "exact",
    continuation_seed: int | None = None,
    overrides: tuple[str, ...] = (),
) -> BranchPlan:
    """Validate one branch request against an already resolved source."""
    branch_mode = str(mode).strip().lower()
    if branch_mode not in {"exact", "resample"}:
        raise ValueError("Branch mode must be 'exact' or 'resample'")
    if branch_mode == "exact" and continuation_seed is not None:
        raise ValueError("An exact branch cannot set continuation_seed")
    if branch_mode == "resample" and continuation_seed is None:
        raise ValueError("A resampled branch requires continuation_seed")
    if continuation_seed is not None and (
        isinstance(continuation_seed, bool) or not isinstance(continuation_seed, int)
    ):
        raise ValueError("continuation_seed must be an integer")

    normalized = tuple(str(item).strip() for item in overrides if str(item).strip())
    _validate_overrides(normalized)
    num_steps = source.num_steps
    for override in normalized:
        if override_key(override) == "num_steps":
            try:
                num_steps = yaml.safe_load(override.split("=", 1)[1])
            except yaml.YAMLError as exc:
                raise ValueError(f"Invalid num_steps override: {override!r}") from exc
    _require_steps_after(num_steps, source.checkpoint_step)

    return BranchPlan(
        source_run=source.run,
        checkpoint_path=source.checkpoint_path,
        checkpoint_step=source.checkpoint_step,
        mode=branch_mode,
        continuation_seed=continuation_seed,
        overrides=normalized,
    )


def plan_checkpoint_branch(
    source_run: str | Path,
    *,
    checkpoint_step: int | None = None,
    mode: str = "exact",
    continuation_seed: int | None = None,
    overrides: tuple[str, ...] = (),
) -> BranchPlan:
    """Resolve a parent checkpoint and validate one branch request against it."""
    return plan_branch(
        resolve_branch_source(source_run, checkpoint_step),
        mode=mode,
        continuation_seed=continuation_seed,
        overrides=overrides,
    )


def branch_lineage(cfg: Any) -> dict[str, Any] | None:
    """Project branch config into portable run-manifest lineage (``None`` for a root run)."""
    raw = OmegaConf.select(cfg, "sim.checkpoint.branch")
    if isinstance(raw, DictConfig):
        raw = OmegaConf.to_container(raw, resolve=True)
    if not isinstance(raw, Mapping) or not any(raw.get(key) for key in _LINEAGE_FIELDS):
        return None
    if not raw.get("id") or not OmegaConf.select(cfg, "sim.checkpoint.source_run"):
        raise ValueError("sim.checkpoint.branch requires branch.id and sim.checkpoint.source_run")
    return {key: raw.get(key) for key in _LINEAGE_FIELDS}


def apply_branch_seed(cfg: DictConfig) -> int | None:
    """Use a resampled branch's seed for future construction and randomness."""
    lineage = branch_lineage(cfg)
    if lineage is None or lineage["mode"] != "resample":
        return None
    value = lineage["continuation_seed"]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("A resampled branch requires an integer continuation_seed")
    OmegaConf.update(cfg, "seed", value, merge=False)
    return value


def _validate_component_records(name: Any, live_gm: Any, saved: dict[str, Any]) -> None:
    saved_states = saved.get("components")
    saved_classes = saved.get("component_classes", {})
    saved_types = saved.get("component_types")
    if (
        not isinstance(saved_states, Mapping)
        or not isinstance(saved_classes, Mapping)
        or not isinstance(saved_types, Mapping)
    ):
        raise ValueError(f"Checkpoint game master {name!r} has invalid component metadata")
    live_components = getattr(live_gm, "components", {})
    for key, saved_state in saved_states.items():
        component = live_components.get(str(key))
        expected = saved_classes.get(str(key))
        if component is None:
            if saved_state:
                raise ValueError(
                    f"Branch removes stateful component {key!r} from game master {name!r}"
                )
            continue
        actual = f"{type(component).__module__}.{type(component).__qualname__}"
        saved_type = saved_types.get(str(key)) or expected
        if saved_type == actual:
            continue
        if expected:
            raise ValueError(
                f"Branch replaces stateful component {key!r} on game master {name!r}; "
                "only stateless component replacements are supported"
            )
        getter = getattr(component, "get_state", None)
        live_state = getter() if callable(getter) else {}
        if live_state:
            raise ValueError(
                f"Branch replaces stateless component {key!r} on game master {name!r} "
                "with a stateful component; only stateless replacements are supported"
            )
    for key in set(live_components) - set(saved_types):
        component = live_components[key]
        getter = getattr(component, "get_state", None)
        if callable(getter) and getter():
            raise ValueError(
                f"Branch adds stateful component {key!r} to game master {name!r}; "
                "only stateless component additions are supported"
            )


def _validate_roster(runtime: Any, checkpoint: Mapping[str, Any]) -> Mapping[str, Any]:
    """Require the same object names; per-object identity is checked by restore itself."""
    objects = checkpoint.get("objects")
    if not isinstance(objects, Mapping):
        raise ValueError("Checkpoint objects must be a mapping")
    live_names = {str(name) for name in runtime.object_specs}
    saved_names = {str(name) for name in objects}
    if saved_names != live_names:
        added = sorted(live_names - saved_names)
        removed = sorted(saved_names - live_names)
        raise ValueError(
            f"Branch cannot change the agent/game-master roster (added={added}, removed={removed})"
        )
    return objects


def _saved_game_masters(checkpoint: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw = checkpoint_runtime_metadata(checkpoint).get("game_masters")
    if not isinstance(raw, list):
        raise ValueError("Checkpoint is missing game-master branch metadata")
    return {
        str(item.get("name") or ""): dict(item)
        for item in raw
        if isinstance(item, Mapping) and item.get("name")
    }


def _validate_game_master(  # noqa: PLR0913 - one GM's checkpoint contract
    name: str,
    live_gm: Any,
    spec: Any,
    record: Mapping[str, Any],
    metadata: Mapping[str, Any],
    output_dir: Path,
) -> None:
    saved = record.get("state")
    if not isinstance(saved, dict):
        raise ValueError(f"Checkpoint game master {name!r} has invalid state")
    _validate_backend_snapshot(name, live_gm, saved, output_dir)
    saved_sequence = int(metadata.get("sequence", 0) or 0)
    live_sequence = int(spec.params.get("sequence", 0) or 0)
    scheduling = saved.get("scheduling")
    if not isinstance(scheduling, Mapping):
        raise ValueError(f"Checkpoint game master {name!r} is missing scheduling metadata")
    saved_routing = (
        dict(scheduling.get("agent_flow_tags") or {}),
        tuple(scheduling.get("owned_flows") or ()),
        saved_sequence,
    )
    live_routing = (
        dict(getattr(live_gm, "agent_flow_tags", {}) or {}),
        tuple(getattr(live_gm, "owned_flows", ()) or ()),
        live_sequence,
    )
    if saved_routing != live_routing:
        raise ValueError(
            f"Branch cannot change game master {name!r} flow ownership, agent-flow "
            "assignment, or sequence"
        )
    _validate_component_records(name, live_gm, saved)


def _validate_backend_snapshot(
    name: str, live_gm: Any, saved: Mapping[str, Any], output_dir: Path
) -> None:
    """Check a checkpointed backend snapshot fits the live game master (each of several)."""
    members = getattr(getattr(live_gm, "backend", None), "backends", None) or {}
    if members:
        saved_backends = saved.get("backends")
        if not isinstance(saved_backends, Mapping) or set(saved_backends) != set(members):
            raise ValueError(f"Branch cannot change the backends of game master {name!r}")
        for key, backend in members.items():
            # Each backend is checked as a single-backend game master's would be.
            one = SimpleNamespace(backend=backend, backend_type=live_gm.backend.backend_types[key])
            _validate_backend_snapshot(
                f"{name}.{key}", one, {"backend": saved_backends[key]}, output_dir
            )
        return
    backend = saved.get("backend")
    if not isinstance(backend, Mapping):
        raise ValueError(f"Checkpoint game master {name!r} has invalid backend metadata")
    saved_backend = (
        str(backend.get("backend_type") or ""),
        str(backend.get("backend_class") or ""),
    )
    live_backend = getattr(live_gm, "backend", None)
    live_backend_identity = (
        str(getattr(live_gm, "backend_type", "") or ""),
        f"{type(live_backend).__module__}.{type(live_backend).__qualname__}",
    )
    if saved_backend != live_backend_identity:
        raise ValueError(
            f"Branch cannot change game master {name!r} backend identity from "
            f"{saved_backend!r} to {live_backend_identity!r}"
        )
    # The class capability promises a clonable world; a configured absolute
    # database path would still share one store between parent and children.
    db_path = getattr(live_backend, "db_path", None)
    if db_path and not Path(db_path).resolve().is_relative_to(output_dir.resolve()):
        raise ValueError(
            f"Game master {name!r} backend database {db_path} lies outside the branch "
            f"output directory {output_dir}; restoring would overwrite a store shared with "
            "the parent or sibling branches. Use a relative db_path."
        )


def validate_runtime_branch_compatibility(
    runtime: Any, checkpoint: Mapping[str, Any], *, output_dir: str | Path
) -> None:
    """Validate a constructed child runtime against checkpoint-owned contracts.

    Config keys are intentionally absent from this check: backend capability,
    roster, backend identity and isolation, routing identity, and component state
    determine compatibility, so custom implementations participate without
    registration.
    """
    _validate_backend_isolation(checkpoint)
    objects = _validate_roster(runtime, checkpoint)
    game_masters = {str(gm.name): gm for gm in runtime.game_masters_by_sequence()}
    metadata = _saved_game_masters(checkpoint)
    if set(metadata) != set(game_masters):
        raise ValueError("Branch cannot change the game-master topology")
    for name, live_gm in game_masters.items():
        _validate_game_master(
            name,
            live_gm,
            runtime.object_specs[name],
            objects[name],
            metadata[name],
            Path(output_dir),
        )


def _fired_interventions(config: Mapping[str, Any], step: int) -> list[Any]:
    # Kept alongside the drift check: a declared ``interventions`` override exempts
    # the whole list from it, yet entries that already fired must still match.
    return [
        entry
        for entry in config.get("interventions") or []
        if isinstance(entry, Mapping)
        and isinstance(entry.get("at_step"), int)
        and entry["at_step"] < step
    ]


def inherit_live_interventions(source_run: str | Path, output_dir: str | Path, step: int) -> None:
    """Give a branch from ``step`` the live interventions its parent applied before it.

    They already happened in the parent, so they are the child's history too (a
    resume of the child replays them); the parent's later ones are its own future.
    A child that already has a record (a re-launch into its directory) must agree.
    """
    inherited = [row for row in read_live_interventions(source_run) if int(row["at_step"]) < step]
    present = [row for row in read_live_interventions(output_dir) if int(row["at_step"]) < step]
    if present:
        if present != inherited:
            raise ValueError(
                f"Branch's live interventions before checkpoint step {step} differ from its "
                "parent's: they already happened in the parent and cannot change."
            )
        return
    for row in inherited:
        append_live_intervention(output_dir, row)


def validate_branch_child(cfg: DictConfig, runtime: Any, checkpoint: Mapping[str, Any]) -> None:
    """Validate a composed branch child before checkpoint state is applied.

    Runs in the child process after construction. Besides the runtime contracts,
    the child's effective config must match its parent's except for launcher-owned
    paths and the declared ``branch.override_keys``, so a scenario file edited since
    the parent ran cannot silently change an "exact" continuation. Interventions
    scheduled before the checkpoint already fired in the parent and stay fixed.
    """
    step = int(checkpoint["step"])
    _require_steps_after(OmegaConf.select(cfg, "num_steps"), step)
    output_dir = Path(str(cfg.output_dir))
    validate_runtime_branch_compatibility(runtime, checkpoint, output_dir=output_dir)

    source_run = Path(str(OmegaConf.select(cfg, "sim.checkpoint.source_run"))).expanduser()
    parent = _effective_config(source_run.resolve())
    child = _effective_config(output_dir)
    branch = OmegaConf.select(cfg, "sim.checkpoint.branch")
    exempt = [
        *_DRIFT_EXEMPT_PATHS,
        *(["seed"] if branch.mode == "resample" else []),
        *(str(key).split("[", 1)[0] for key in branch.override_keys or []),
    ]
    drift, added = config_drift(parent, child, exempt=exempt, derived=interpolated_paths(cfg))
    if added:
        _LOGGER.warning(
            "Branch config has keys its parent's effective config lacks (likely new "
            "defaults from a silisocs upgrade): %s",
            ", ".join(added),
        )
    if drift:
        raise ValueError(
            "Branch config differs from its parent's effective config without a declared "
            f"override: {', '.join(drift)}. The parent's scenario files likely changed since "
            "it ran; re-express intended changes as branch overrides."
        )
    if _fired_interventions(parent, step) != _fired_interventions(child, step):
        raise ValueError(
            f"Branch cannot change interventions scheduled before checkpoint step {step}: "
            "they already fired in the parent. Schedule new interventions at or after "
            f"step {step}."
        )
    inherit_live_interventions(source_run.resolve(), output_dir, step)
