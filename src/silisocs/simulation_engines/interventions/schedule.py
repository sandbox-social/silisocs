"""Parsing, validation and step-boundary dispatch of the ``interventions`` schedule."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import psutil
from omegaconf import DictConfig, ListConfig, OmegaConf

from silisocs.runtime.class_loading import build_slot
from silisocs.runtime.telemetry import SimMetricsCollector
from silisocs.simulation_engines.control import (
    INTERVENTION_INBOX,
    append_live_intervention,
    read_live_interventions,
)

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

# A live intervention request the run refused (or discarded at startup); counted, the
# run continues (it is an operator's command, not the run's config).
LIVE_REJECTED_COUNTER = "live_interventions_rejected"
# What a live request's checks may raise before anything changed (a bad key, value,
# target, or an unimportable ``kind: custom`` class).
_REFUSALS = (ValueError, TypeError, ImportError, KeyError)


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
    # The id of the live intervention this action replays from the run's record
    # (None for a configured one): checked when it fires, and refused softly.
    live_id: str | None = None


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
        # The run directory, once the run records (and maybe takes) live interventions.
        self._output_dir: Path | None = None
        self._takes_requests = False

    def __bool__(self) -> bool:
        return bool(self._interventions) or self._takes_requests

    def load_live_record(self, output_dir: str | Path) -> None:
        """Add the live interventions this run already applied (its record) to the schedule.

        Call before :meth:`prepare`, so a resume replays them like configured ones:
        each at its recorded step, after the configured actions of that step, in
        the order they were applied. Unlike a configured one, a recorded action is
        checked when it fires, as its request was, and one the re-run refuses is
        rejected like a request (:meth:`_refire`), never failing the run.
        """
        self._output_dir = Path(output_dir)
        for row in read_live_interventions(self._output_dir):
            action = _parse_action(row["action"], where=f"live intervention {row.get('id')}")
            self._add_live(int(row["at_step"]), replace(action, live_id=str(row.get("id"))))

    def take_requests(
        self, output_dir: str | Path, *, emit: Callable[..., None] | None = None
    ) -> None:
        """Take live intervention requests from ``<output>/interventions.inbox`` from now on.

        Each is applied at the next episode boundary (:meth:`apply_due`). Requests
        left from before this process started are discarded, each reported as an
        ``intervention_rejected`` run event, so a stale command never fires.
        """
        if self._output_dir is None:
            self.load_live_record(output_dir)
        self._takes_requests = True
        try:
            started = psutil.Process().create_time() - 1.0
        except psutil.Error:
            started = float("inf")  # cannot date the requests: treat every one as stale
        applied = {str(row.get("id")) for row in read_live_interventions(output_dir)}
        for path in _pending_requests(Path(output_dir) / INTERVENTION_INBOX):
            if path.stat().st_mtime < started:
                request = _read_request(path)
                # Applied and recorded, then the run died before removing the file:
                # it is replayed from the record, so it was not refused.
                if str(request.get("id")) not in applied:
                    _reject(
                        emit,
                        request,
                        path.stem,
                        step=None,
                        reason="the run restarted before applying it",
                    )
                path.unlink(missing_ok=True)

    def reject_pending_requests(self, *, emit: Callable[..., None] | None = None) -> None:
        """Refuse the requests still waiting when the run ends; call after the loop.

        A request sent during the last step (or before a stop) meets no further
        boundary; it gets its verdict instead of sitting in the inbox unanswered.
        """
        if not self._takes_requests or self._output_dir is None:
            return
        for path in _pending_requests(self._output_dir / INTERVENTION_INBOX):
            reason = "the run ended before applying it"
            _reject(emit, _read_request(path), path.stem, step=None, reason=reason)
            path.unlink(missing_ok=True)

    def _add_live(self, at_step: int, action: _Action) -> None:
        self._interventions.append(_Intervention(at_step=at_step, actions=[action]))
        # Stable: after the configured actions of the same step, in the order applied.
        self._interventions.sort(key=lambda i: i.at_step)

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
        self.validate_targets(
            agent_names=[agent.name for agent in agents],
            max_steps=max_steps,
            game_masters=game_masters,
            engine=engine,
            agents=agents,
        )
        self.replay_persistent(
            start_step=start_step, engine=engine, game_masters=game_masters, agents=agents
        )

    @classmethod
    def parse(cls, cfg: Any, *, sim_roles: Mapping[str, str] | None = None) -> InterventionSchedule:
        raw = OmegaConf.select(cfg, "interventions") if isinstance(cfg, DictConfig) else None
        if raw is None and isinstance(cfg, Mapping):
            raw = cfg.get("interventions")
        return cls(_parse_interventions(raw), sim_roles)

    def validate_targets(
        self,
        *,
        agent_names: Collection[str],
        max_steps: int,
        game_masters: Sequence[Any] = (),
        engine: Any = None,
        agents: Sequence[Any] = (),
    ) -> None:
        """Check the schedule against the live run before its first step.

        An agent name no agent has raises (a misspelled ban would otherwise do
        nothing), as does a ``backend`` its game master does not have, and whatever
        each handler's ``check`` refuses (a retune no component takes, a value it
        refuses); an account name no agent has is warned about, as is an
        ``at_step`` past the run's horizon, since it legitimately never fires in a
        shorter (e.g. branched) run. A live intervention replayed from the run's
        record is not checked here but when it fires, as its request was.
        """
        roster = {str(name) for name in agent_names}
        live = InterventionContext(
            engine=engine,
            game_masters=list(game_masters),
            agents=list(agents),
            sim_roles=self._sim_roles,
            step=0,
        )
        # Game masters whose components an earlier action may have rebuilt.
        rebuilt: set[str] = set()
        for intervention in self._interventions:
            if intervention.at_step >= max_steps:
                logger.warning(
                    "intervention at step %s never fires: the run ends after step %s.",
                    intervention.at_step,
                    max_steps - 1,
                )
            for action in intervention.actions:
                where = f"intervention {action.handler.kind!r} at step {intervention.at_step}"
                if action.live_id is not None:  # checked when it fires (_refire)
                    _check_on_live_run(action, live, rebuilt, where=where, check=False)
                    continue
                for key in action.handler.agent_keys:
                    unknown = _names_outside(action.config.get(key), roster)
                    if unknown:
                        raise ValueError(f"{where} names unknown agent(s) {unknown} in '{key}'.")
                _check_backend(action.config, game_masters, where=where)
                _check_on_live_run(
                    action,
                    replace(live, step=intervention.at_step, config_path=action.where),
                    rebuilt,
                    where=where,
                )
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
        """Fire every action whose ``at_step == step``, then the live requests waiting.

        Live requests come after the step's scheduled actions, the order a resume
        replays them in.
        """
        self._driven = True
        self._dispatch(
            engine=engine,
            game_masters=game_masters,
            agents=agents,
            predicate=lambda at: at == step,
            persistent_only=False,
            replayed=False,
        )
        if self._takes_requests and self._output_dir is not None:
            self._apply_requests(step=step, engine=engine, game_masters=game_masters, agents=agents)

    def _apply_requests(
        self, *, step: int, engine: Any, game_masters: Sequence[Any], agents: Sequence[Any]
    ) -> None:
        """Apply each waiting live request, then record it; refuse (and report) a bad one.

        Apply-then-record: a recorded row is an action that was applied at ``step``,
        on disk before the step's checkpoint. A request is one action whose checks
        run before it changes anything, so a refused one changes nothing.
        """
        assert self._output_dir is not None
        emit = getattr(getattr(engine, "run_event_log", None), "emit", None)
        gms = list(game_masters)
        for path in _pending_requests(self._output_dir / INTERVENTION_INBOX):
            request = _read_request(path)
            try:
                action = self._checked_request(
                    request, step=step, engine=engine, game_masters=gms, agents=agents
                )
                ctx = InterventionContext(
                    engine=engine,
                    game_masters=gms,
                    agents=list(agents),
                    sim_roles=self._sim_roles,
                    step=step,
                    config_path=action.where,
                )
                action.handler.apply(action.config, ctx)
            except _REFUSALS as exc:
                _reject(emit, request, path.stem, step=step, reason=str(exc))
            else:
                append_live_intervention(
                    self._output_dir,
                    {
                        "id": request["id"],
                        "at_step": step,
                        "action": dict(action.config),
                        "applied_at": datetime.now(UTC).isoformat(),
                    },
                )
                self._add_live(step, replace(action, live_id=str(request["id"])))
                self._record(step=step, kind=action.handler.kind, replayed=False, live=True)
                if callable(emit):
                    emit(
                        "intervention_applied",
                        id=request["id"],
                        step=step,
                        action_kind=action.handler.kind,
                    )
            path.unlink(missing_ok=True)

    def _checked_request(
        self,
        request: Mapping[str, Any],
        *,
        step: int,
        engine: Any,
        game_masters: Sequence[Any],
        agents: Sequence[Any],
    ) -> _Action:
        """Parse a request's one action and run every check a scheduled one gets."""
        if not request.get("id"):
            raise ValueError("unreadable request (expected JSON with an 'id' and an 'action').")
        action = _parse_action(request.get("action"), where=f"live intervention {request['id']}")
        self._check_action(
            action, step=step, engine=engine, game_masters=game_masters, agents=agents
        )
        return action

    def _check_action(
        self,
        action: _Action,
        *,
        step: int,
        engine: Any,
        game_masters: Sequence[Any],
        agents: Sequence[Any],
    ) -> None:
        """Run every check a scheduled action gets on one live action, at ``step``."""
        action.handler.validate(
            action.config, gm_names={str(gm.name) for gm in game_masters}, flow_names=()
        )
        checked = replace(action, live_id=None)
        InterventionSchedule([_Intervention(step, [checked])], self._sim_roles).validate_targets(
            agent_names=[agent.name for agent in agents],
            max_steps=step + 1,
            game_masters=game_masters,
            engine=engine,
            agents=agents,
        )

    def _refire(self, action: _Action, ctx: InterventionContext) -> bool:
        """Apply a recorded live action again; one the re-run refuses is rejected, not fatal.

        It was the operator's command for this step in an earlier attempt; the re-run
        may not hold what it named (a post the re-run never made), so it gets a
        request's verdict: an ``intervention_rejected`` run event and the
        ``live_interventions_rejected`` counter. The record keeps the row.
        """
        try:
            self._check_action(
                action,
                step=ctx.step,
                engine=ctx.engine,
                game_masters=ctx.game_masters,
                agents=ctx.agents,
            )
            action.handler.apply(action.config, ctx)
        except _REFUSALS as exc:
            emit = getattr(getattr(ctx.engine, "run_event_log", None), "emit", None)
            request = {"id": action.live_id, "action": action.config}
            reason = f"recorded live intervention could not be re-applied: {exc}"
            _reject(emit, request, str(action.live_id), step=ctx.step, reason=reason)
            return False
        return True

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
                action_ctx = replace(ctx, config_path=action.where)
                if action.live_id is None:
                    action.handler.apply(action.config, action_ctx)
                elif not self._refire(action, action_ctx):
                    continue
                self._record(step=intervention.at_step, kind=action.handler.kind, replayed=replayed)

    def _record(self, *, step: int, kind: str, replayed: bool, live: bool = False) -> None:
        self._log.append({"step": step, "kind": kind, "replayed": replayed, "live": live})
        logger.info(
            "intervention fired: step=%s kind=%s replayed=%s live=%s", step, kind, replayed, live
        )
        collector = SimMetricsCollector.get()
        collector.increment_counter("interventions_fired")
        collector.set_meta("interventions", list(self._log))


def _check_backend(config: Mapping[str, Any], game_masters: Sequence[Any], *, where: str) -> None:
    """Refuse a ``backend`` the action's game master does not have (before any step runs)."""
    backend = config.get("backend")
    named = config.get("gm")
    targets = [gm for gm in game_masters if named is None or str(gm.name) == str(named)]
    if not backend or len(targets) != 1:
        return  # No backend named, or the game master is resolved (and checked) at fire time.
    members = getattr(targets[0].backend, "backends", None) or {}
    if str(backend) not in members:
        held = f"it has {sorted(members)}" if members else "it has one backend"
        raise ValueError(
            f"{where} names backend {backend!r}, which game master {targets[0].name!r} "
            f"does not have ({held})."
        )


def _pending_requests(inbox: Path) -> list[Path]:
    """The inbox's request files, oldest first (in-flight temp files skipped)."""
    if not inbox.is_dir():
        return []
    return sorted(
        path for path in inbox.iterdir() if path.suffix == ".json" and not path.name.startswith(".")
    )


def _read_request(path: Path) -> dict[str, Any]:
    try:
        request = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return request if isinstance(request, dict) else {}


def _reject(
    emit: Callable[..., None] | None,
    request: Mapping[str, Any],
    name: str,
    *,
    step: int | None,
    reason: str,
) -> None:
    """Report a refused live intervention ``name`` (its request file's stem, or its id)."""
    action = request.get("action")
    kind = str(action.get("kind") or "") if isinstance(action, Mapping) else ""
    logger.warning("live intervention %s refused: %s", name, reason)
    SimMetricsCollector.get().increment_counter(LIVE_REJECTED_COUNTER)
    if callable(emit):
        emit(
            "intervention_rejected",
            id=str(request.get("id") or name),
            step=step,
            action_kind=kind,
            reason=reason,
        )


def validate_intervention_action(
    action: Any, *, gm_names: Collection[str] = (), flow_names: Collection[str] = ()
) -> None:
    """Check one intervention action's shape before sending it to a running run.

    Its kind, its keys (strict) and the kind's own ``validate``; raises
    ``ValueError``. Checks against the live run happen in the run.
    """
    parsed = _parse_action(_to_plain(action), where="intervention")
    parsed.handler.validate(parsed.config, gm_names=set(gm_names), flow_names=set(flow_names))


def _check_on_live_run(
    action: _Action,
    ctx: InterventionContext,
    rebuilt: set[str],
    *,
    where: str,
    check: bool = True,
) -> None:
    """Run the handler's ``check``, unless an earlier action may have rebuilt its game master.

    A game master named in ``rebuilt`` had its components swapped by an earlier
    action, so what the check would ask may not exist yet; it is checked at fire time.
    ``check=False`` only notes what the action rebuilds (it is checked when it fires).
    """
    gms = ctx.game_masters
    target = str(action.config.get("gm") or (gms[0].name if len(gms) == 1 else ""))
    if check and gms and target not in rebuilt:
        try:
            action.handler.check(action.config, ctx)
        except (ValueError, TypeError) as exc:
            kind = ValueError if isinstance(exc, ValueError) else TypeError
            raise kind(f"{where}: {exc}") from exc
    if action.handler.rebuilds_components:
        rebuilt.add(target)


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
