"""Parsing, validation and step-boundary dispatch of the ``interventions`` schedule."""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, cast

from omegaconf import DictConfig, ListConfig, OmegaConf

from silisocs.runtime.class_loading import build_slot
from silisocs.runtime.telemetry import SimMetricsCollector

# Importing the built-in handler modules registers their kinds.
from silisocs.simulation_engines.interventions import (  # noqa: F401
    components,
    inject,
    participation,
    policies,
)
from silisocs.simulation_engines.interventions.base import (
    InterventionContext,
    InterventionHandler,
    registered_handler,
    registered_intervention_kinds,
)

logger = logging.getLogger(__name__)


def _resolve_handler(
    action: Mapping[str, Any], *, where: str = "interventions"
) -> InterventionHandler:
    kind = str(action.get("kind") or "").strip()
    if kind == "custom":
        class_path = str(action.get("class_path") or "").strip()
        if not class_path:
            raise ValueError(f"{where}: intervention kind 'custom' requires a 'class_path'.")
        return cast(
            InterventionHandler,
            build_slot(
                {"class_path": class_path, "params": action.get("params")},
                built_ins={},
                base=InterventionHandler,
                config_path=where,
            ),
        )
    handler = registered_handler(kind)
    if handler is None:
        raise ValueError(
            f"unknown intervention kind '{kind}'; available: "
            f"{registered_intervention_kinds()} or 'custom' with a class_path. "
            "Arbitrary config overrides are not hot-swappable."
        )
    return handler


# --------------------------------------------------------------------------- #
# Schedule
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Action:
    handler: InterventionHandler
    config: Mapping[str, Any]
    where: str = "interventions"


@dataclass(frozen=True)
class _Intervention:
    at_step: int
    actions: list[_Action]


def _to_plain(node: Any) -> Any:
    if isinstance(node, (DictConfig, ListConfig)):
        return OmegaConf.to_container(node, resolve=True)
    return node


_ENTRY_KEYS = frozenset({"at_step", "actions"})


def _reject_unknown_keys(
    config: Mapping[str, Any], allowed: Collection[str], *, what: str, where: str
) -> None:
    unknown = sorted(set(config) - set(allowed))
    if unknown:
        raise ValueError(
            f"{where}: unknown key(s) {unknown} for {what}; allowed: {sorted(allowed)}."
        )


def _parse_action(raw: Any, *, where: str) -> _Action:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where}: each action must be a mapping with a 'kind'.")
    handler = _resolve_handler(raw, where=where)
    kind = str(raw.get("kind") or "").strip()
    common = {"kind", "class_path", "params"} if kind == "custom" else {"kind"}
    retired = sorted(set(raw) & set(handler.retired_keys))
    if retired:
        raise ValueError(
            f"{where}: {kind} '{retired[0]}' was removed: {handler.retired_keys[retired[0]]}."
        )
    allowed = common | handler.allowed_keys | {*handler.agent_keys, *handler.account_keys}
    _reject_unknown_keys(raw, allowed, what=f"intervention kind {kind!r}", where=where)
    return _Action(handler=handler, config=dict(raw), where=where)


def _parse_interventions(raw: Any) -> list[_Intervention]:
    """Structurally validate + resolve handlers (raises on malformed config)."""
    raw = _to_plain(raw)
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError("'interventions' must be a list of {at_step, actions} entries.")
    parsed: list[_Intervention] = []
    for entry_index, raw_entry in enumerate(raw):
        entry = _to_plain(raw_entry)
        if not isinstance(entry, Mapping):
            raise ValueError("each intervention must be a mapping with 'at_step' and 'actions'.")
        _reject_unknown_keys(
            entry, _ENTRY_KEYS, what="an intervention", where=f"interventions[{entry_index}]"
        )
        try:
            at_step = int(entry["at_step"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("intervention 'at_step' must be an integer.") from exc
        if at_step < 0:
            raise ValueError(f"intervention 'at_step' must be >= 0 (got {at_step}).")
        actions_raw = _to_plain(entry.get("actions"))
        if not isinstance(actions_raw, (list, tuple)) or not actions_raw:
            raise ValueError(f"intervention at step {at_step} needs a non-empty 'actions' list.")
        actions = [
            _parse_action(
                _to_plain(raw_action), where=f"interventions[{entry_index}].actions[{index}]"
            )
            for index, raw_action in enumerate(actions_raw)
        ]
        parsed.append(_Intervention(at_step=at_step, actions=actions))
    parsed.sort(key=lambda i: i.at_step)  # stable: same-step entries keep declaration order
    return parsed


def _names_outside(value: Any, roster: Collection[str]) -> list[str]:
    """Return the names in ``value`` (a name or a list of names) that ``roster`` lacks."""
    names = [value] if isinstance(value, str) else list(value or [])
    return sorted({str(name).strip() for name in names} - set(roster))


class InterventionSchedule:
    """A parsed, replay-stable schedule of step-indexed interventions."""

    def __init__(
        self, interventions: list[_Intervention], sim_roles: Mapping[str, str] | None = None
    ) -> None:
        self._interventions = interventions
        self._sim_roles = dict(sim_roles or {})
        self._log: list[dict[str, Any]] = []
        self._driven = False

    def __bool__(self) -> bool:
        return bool(self._interventions)

    @property
    def driven(self) -> bool:
        """Whether a loop strategy has driven this schedule (``prepare``/``apply_due``)."""
        return self._driven

    def require_driven(self, *, loop_name: str = "") -> None:
        """Raise if this non-empty schedule was never driven; call at run end.

        A custom ``LoopStrategy`` that forgets the intervention helpers would
        otherwise run to completion with the whole schedule silently skipped.
        """
        if self._interventions and not self._driven:
            raise RuntimeError(
                f"{len(self._interventions)} configured intervention(s) never ran: the loop "
                f"strategy {loop_name or '(unnamed)'!r} did not drive the schedule. Call "
                "prepare_interventions() before the loop and apply_due_interventions() at "
                "each step boundary (silisocs.simulation_engines.policies.loops)."
            )

    def prepare(
        self,
        *,
        engine: Any,
        game_masters: Sequence[Any],
        agents: Sequence[Any],
        start_step: int,
        max_steps: int,
    ) -> None:
        """Check targets against the live run and replay persistent state on resume.

        Call once before the first step; see :meth:`validate_targets` and
        :meth:`replay_persistent`.
        """
        self._driven = True
        self.validate_targets(agent_names=[agent.name for agent in agents], max_steps=max_steps)
        self.replay_persistent(
            start_step=start_step, engine=engine, game_masters=game_masters, agents=agents
        )

    @classmethod
    def parse(cls, cfg: Any, *, sim_roles: Mapping[str, str] | None = None) -> InterventionSchedule:
        raw = OmegaConf.select(cfg, "interventions") if isinstance(cfg, DictConfig) else None
        if raw is None and isinstance(cfg, Mapping):
            raw = cfg.get("interventions")
        return cls(_parse_interventions(raw), sim_roles)

    def validate_targets(self, *, agent_names: Collection[str], max_steps: int) -> None:
        """Check the schedule against the live run before its first step.

        An agent name no agent has raises (a misspelled ban would otherwise do
        nothing); an account name no agent has is warned about, as is an
        ``at_step`` past the run's horizon, since it legitimately never fires in a
        shorter (e.g. branched) run.
        """
        roster = {str(name) for name in agent_names}
        for intervention in self._interventions:
            if intervention.at_step >= max_steps:
                logger.warning(
                    "intervention at step %s never fires: the run ends after step %s.",
                    intervention.at_step,
                    max_steps - 1,
                )
            for action in intervention.actions:
                where = f"intervention {action.handler.kind!r} at step {intervention.at_step}"
                for key in action.handler.agent_keys:
                    unknown = _names_outside(action.config.get(key), roster)
                    if unknown:
                        raise ValueError(f"{where} names unknown agent(s) {unknown} in '{key}'.")
                for key in action.handler.account_keys:
                    unknown = _names_outside(action.config.get(key), roster)
                    if unknown:
                        logger.warning(
                            "%s: %s in '%s' is not a simulated agent and will act from a "
                            "backend-only account; check the spelling.",
                            where,
                            unknown,
                            key,
                        )

    def apply_due(
        self, *, step: int, engine: Any, game_masters: Sequence[Any], agents: Sequence[Any]
    ) -> None:
        """Fire every action whose ``at_step == step`` (persistent and one-shot)."""
        self._driven = True
        self._dispatch(
            engine=engine,
            game_masters=game_masters,
            agents=agents,
            predicate=lambda at: at == step,
            persistent_only=False,
            replayed=False,
        )

    def replay_persistent(
        self, *, start_step: int, engine: Any, game_masters: Sequence[Any], agents: Sequence[Any]
    ) -> None:
        """Re-apply persistent actions with ``at_step < start_step`` on resume.

        One-shot events with ``at_step < start_step`` already ran before the
        checkpoint (their effect is in restored backend/agent state), so they are
        NOT replayed. The live loop fires ``at_step == start_step`` itself.
        """
        if start_step <= 0:
            return
        self._dispatch(
            engine=engine,
            game_masters=game_masters,
            agents=agents,
            predicate=lambda at: at < start_step,
            persistent_only=True,
            replayed=True,
        )

    def _dispatch(
        self,
        *,
        engine: Any,
        game_masters: Sequence[Any],
        agents: Sequence[Any],
        predicate: Any,
        persistent_only: bool,
        replayed: bool,
    ) -> None:
        gms = list(game_masters)
        roster = list(agents)
        for intervention in self._interventions:
            if not predicate(intervention.at_step):
                continue
            ctx = InterventionContext(
                engine=engine,
                game_masters=gms,
                agents=roster,
                sim_roles=self._sim_roles,
                step=intervention.at_step,
            )
            for action in intervention.actions:
                if persistent_only and not action.handler.persistent:
                    continue
                action.handler.apply(action.config, replace(ctx, config_path=action.where))
                self._record(step=intervention.at_step, kind=action.handler.kind, replayed=replayed)

    def _record(self, *, step: int, kind: str, replayed: bool) -> None:
        self._log.append({"step": step, "kind": kind, "replayed": replayed})
        logger.info("intervention fired: step=%s kind=%s replayed=%s", step, kind, replayed)
        collector = SimMetricsCollector.get()
        collector.increment_counter("interventions_fired")
        collector.set_meta("interventions", list(self._log))


def intervention_turn_policy_slots(cfg: Any, gm_name: str) -> list[tuple[str, Any]]:
    """``(config path, slot)`` of every scheduled turn policy that may drive ``gm_name``."""
    raw = OmegaConf.select(cfg, "interventions") if isinstance(cfg, DictConfig) else None
    return [
        (f"{action.where}.slot", slot)
        for intervention in _parse_interventions(raw)
        for action in intervention.actions
        if (slot := action.handler.turn_policy_slot(action.config, gm_name)) is not None
    ]


def validate_interventions(
    cfg: Any, *, gm_names: Collection[str], flow_names: Collection[str] = ()
) -> None:
    """Structurally + semantically validate the ``interventions`` config (if present).

    ``flow_names`` are the flows statically declared in config; empty means flows
    are not statically known (e.g. a custom step strategy) and flow targets are
    deferred to fire-time resolution — the same convention as ``gm_names``.
    """
    raw = OmegaConf.select(cfg, "interventions") if isinstance(cfg, DictConfig) else None
    if raw is None and isinstance(cfg, Mapping):
        raw = cfg.get("interventions")
    for intervention in _parse_interventions(raw):
        for action in intervention.actions:
            action.handler.validate(
                action.config, gm_names=set(gm_names), flow_names=set(flow_names)
            )
