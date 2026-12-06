"""Checkpoint restore strategies."""

from __future__ import annotations

import contextlib
import inspect
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from omegaconf import OmegaConf

from silisocs.runtime.checkpointing.policy import checkpoint_schedule
from silisocs.runtime.checkpointing.replay_mappers import replay_mapper_for
from silisocs.runtime.class_loading import build_slot
from silisocs.runtime.io.jsonl_read import iter_jsonl
from silisocs.runtime.types import ActionOutput, require_committed

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class RestoreContext:
    """Everything a restore strategy may read, handed over as one value.

    ``game_masters`` is the full GM set (so flow-chain routing stays intact);
    ``authoritative_gm_names`` lists game masters this call must NOT reconstruct
    because they were already restored elsewhere (from an authoritative snapshot, or
    by a per-GM restore override). ``action_events_files`` are the source run's
    action logs (one flat file for single-GM runs, one per GM for multi-GM runs);
    ``flow_chains`` is the config-resolved flow -> GM-sequence routing topology, used
    to route untagged events to their owning GM; ``run_dir`` is the source run
    directory the checkpoint came from (``None`` when built programmatically). New
    fields are added here, so a strategy's signature never changes again.
    """

    game_masters: Sequence[Any]
    checkpoint_step: int
    authoritative_gm_names: frozenset[str] = frozenset()
    action_events_files: Sequence[Path] = ()
    flow_chains: Mapping[str, Any] = field(default_factory=dict)
    run_dir: Path | None = None

    def replay_game_masters(self) -> list[Any]:
        """The game masters this call reconstructs (not authoritatively restored)."""
        return [
            gm
            for gm in self.game_masters
            if str(getattr(gm, "name", "")) not in self.authoritative_gm_names
        ]


class CheckpointRestoreStrategy:
    """Checkpoint-owned runtime restore hook: ``restore(context)``.

    Subclasses override :meth:`restore` and read what they need from the
    :class:`RestoreContext`. The pre-context keyword signature
    (``restore(self, *, game_masters, action_events_files, checkpoint_step, ...)``)
    is refused when the subclass is defined, naming the replacement.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        restore = cls.__dict__.get("restore")
        if restore is not None and not _takes_context(restore):
            raise TypeError(
                f"{cls.__module__}.{cls.__qualname__}.restore uses the removed keyword "
                "signature restore(*, game_masters, action_events_files, checkpoint_step, "
                "...). Checkpoint restore strategies now take one argument: "
                "def restore(self, context: RestoreContext) -> None, reading "
                "context.game_masters / context.action_events_files / "
                "context.checkpoint_step / context.authoritative_gm_names / "
                "context.flow_chains / context.run_dir "
                "(silisocs.runtime.checkpointing.RestoreContext)."
            )

    def restore(self, context: RestoreContext) -> None:
        """Reconstruct the game masters not in ``context.authoritative_gm_names``."""
        del context


def _takes_context(restore: Any) -> bool:
    """Whether ``restore`` accepts one positional ``context`` after ``self``."""
    try:
        params = list(inspect.signature(restore).parameters.values())[1:]
    except (TypeError, ValueError):
        return True
    positional = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    return any(
        param.kind in positional or param.kind == inspect.Parameter.VAR_POSITIONAL
        for param in params
    )


class SocialActionEventReplayRestore(CheckpointRestoreStrategy):
    """Replay social backend action events through the native GM resolve surface.

    Each event is routed to its owning game master and mapped to a backend action
    by the replay mapper registered for that GM's ``backend_type`` (see
    ``replay_mappers.py``), so heterogeneous backends each translate their own
    logged vocabulary without carrying a replay-specific method. Game masters
    already restored authoritatively from a snapshot are skipped.
    """

    def restore(self, context: RestoreContext) -> None:
        game_masters = context.game_masters
        if not game_masters:
            raise ValueError("Checkpoint restore requires at least one game master.")
        chains = dict(context.flow_chains)
        replay_gms = context.replay_game_masters()
        if not replay_gms:
            # Every game master was restored from its authoritative snapshot.
            return
        if not context.action_events_files:
            raise ValueError("Checkpoint replay requires action_events.jsonl.")
        _assert_backends_replayable(replay_gms)
        replay_names = frozenset(str(getattr(gm, "name", "")) for gm in replay_gms)
        records = _rewind_records(replay_gms)
        # Replay files in order (each per-GM log is chronological); each row is
        # routed back to its resolving GM via the ``gm_name`` tag.
        for events_file in context.action_events_files:
            # A torn last line belongs to the crashed segment being discarded.
            for row in iter_jsonl(events_file, tolerate_torn_tail=True):
                fields = _replay_event_fields(row, context.checkpoint_step)
                if fields is None:
                    continue
                label, source_user, data = fields
                owner_name = str(row.get("gm_name", "") or "").strip()
                target_gm, action = _route_and_map_event(
                    source_user,
                    label,
                    data,
                    game_masters,
                    replay_names,
                    owner_name=owner_name,
                    flow_chains=chains,
                )
                if target_gm is None or action is None:
                    continue
                # The row is already in action_events.jsonl: replay it into the
                # backend's state and mirror (original episode) without re-logging.
                episode = int(row["episode"])
                replaying = getattr(target_gm.backend, "replaying", None)
                with replaying(episode) if replaying else contextlib.nullcontext():
                    report = target_gm.resolve_action(source_user, action)
                # A logged row committed once; refused now, the restored state would
                # silently differ from the checkpoint.
                require_committed(
                    report, what=f"Replaying {label!r} by {source_user!r} (episode {episode})"
                )
        for recorder, events in records:
            if events:
                recorder.restore(events)


def _rewind_records(game_masters: Sequence[Any]) -> list[tuple[Any, list[dict[str, Any]]]]:
    """Empty each replayed game master's committed events of the rows replay rebuilds.

    ``set_state`` restored the checkpoint's whole record; replayed actions that read
    their history (``count_committed_events``) must see only what preceded them, as
    they first did. Rows the backend declares non-replayable stay (replay never
    re-records them). Returns each recorder with the checkpointed record, put back
    once replay ends: it keeps those rows' order and payloads exactly (an older
    checkpoint without one keeps the record the replay rebuilt).
    """
    records = []
    for game_master in game_masters:
        recorder = getattr(game_master, "recorder", None)
        if recorder is None:
            continue
        events = recorder.state()
        skipped = _replay_skipped_labels(game_master)
        recorder.restore([event for event in events if event.get("label") in skipped])
        records.append((recorder, events))
    return records


def _replay_skipped_labels(game_master: Any) -> frozenset[str]:
    """The labels ``game_master``'s backend declares non-replayable."""
    backend = getattr(game_master, "backend", None)
    labels: frozenset[str] = getattr(type(backend), "replay_skipped_labels", frozenset)()
    return labels


def _replay_event_fields(
    row: Mapping[str, Any], checkpoint_step: int
) -> tuple[str, str, Mapping[str, Any]] | None:
    """Validate one action-log row and return (label, source_user, data), or None to skip."""
    if str(row.get("event_type", "")) != "action":
        return None
    episode = row.get("episode")
    try:
        if episode is None or int(episode) >= int(checkpoint_step):
            return None
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Malformed action event episode: {row}") from exc
    label = str(row.get("label", "") or "").strip()
    source_user = str(row.get("source_user", "") or "").strip()
    if not source_user:
        raise ValueError(f"Action event missing source_user: {row}")
    data = row.get("data")
    if not isinstance(data, Mapping):
        raise ValueError(f"Action event data must be a mapping: {row}")
    return label, source_user, data


def _assert_backends_replayable(game_masters: Sequence[Any]) -> None:
    """Reject backends without a replay mapper (declared ``replay_mapper`` or registered).

    Backends without one must restore from an authoritative snapshot or a custom
    strategy.
    """
    for game_master in game_masters:
        if getattr(game_master, "backend", None) is None:
            continue
        if getattr(game_master.backend, "backends", None):
            raise ValueError(
                f"Game master {game_master.name!r} combines several backends; it "
                "restores only from its backends' authoritative snapshots "
                "(provides_checkpoint_state=True on every backend), not by replay, and "
                f"backend(s) {_without_snapshot(game_master)} provide none."
            )
        backend_type = str(getattr(game_master, "backend_type", "") or "")
        if replay_mapper_for(game_master) is None:
            gm_name = str(getattr(game_master, "name", "")) or "<unnamed>"
            raise ValueError(
                f"Game master {gm_name!r} uses backend {backend_type or 'unknown'!r}, which "
                "has no replay mapper, so the built-in "
                "'social_action_event_replay' strategy cannot reconstruct it. Restore it "
                "from an authoritative snapshot (provides_checkpoint_state=True), declare a "
                "replay_mapper on the backend class (or register_replay_mapper), or configure a custom "
                "sim.checkpoint.restore.class_path strategy."
            )


def _without_snapshot(game_master: Any) -> list[str]:
    """The names of ``game_master``'s backends that provide no authoritative snapshot."""
    backend = getattr(game_master, "backend", None)
    members = getattr(backend, "backends", None) or {str(game_master.name): backend}
    return sorted(
        name
        for name, member in members.items()
        if member is not None and not getattr(member, "provides_checkpoint_state", False)
    )


def warn_unresumable(cfg: Any, game_masters: Sequence[Any]) -> None:
    """Warn at startup when the checkpoints this run saves could not be resumed.

    A game master whose backends do not all provide snapshots is restored by its
    restore strategy; the built-in replay strategy needs a replay mapper and cannot
    replay a game master of several backends. Such checkpoints still serve
    evaluation (``silisocs-study`` saves them for its evaluators), so this warns
    rather than refuses; resuming one raises.
    """
    every_n, explicit = checkpoint_schedule(OmegaConf.select(cfg, "sim.checkpoint"))
    restore_cfg = OmegaConf.select(cfg, "sim.checkpoint.restore")
    partial = [gm for gm in game_masters if _without_snapshot(gm)]
    if (every_n is None and not explicit) or restore_cfg is None or not partial:
        return
    default = build_checkpoint_restore(restore_cfg)
    per_gm = build_per_gm_checkpoint_restores(cfg)
    for game_master in partial:
        if type(per_gm.get(str(game_master.name), default)) is not SocialActionEventReplayRestore:
            continue
        try:
            _assert_backends_replayable([game_master])
        except ValueError as error:
            _LOGGER.warning("This run's checkpoints cannot be resumed: %s", error)


def build_checkpoint_restore(slot_cfg: Any) -> CheckpointRestoreStrategy:
    """Build the configured checkpoint restore strategy.

    A custom ``class_path`` takes precedence over ``built_in`` so backends without
    authoritative snapshot state (e.g. Mastodon) can supply their own restore
    logic. The class must subclass :class:`CheckpointRestoreStrategy`.
    """
    if slot_cfg is None:
        raise ValueError("sim.checkpoint.source_run requires sim.checkpoint.restore.")
    strategy: CheckpointRestoreStrategy = build_slot(
        slot_cfg,
        built_ins={"social_action_event_replay": SocialActionEventReplayRestore},
        base=CheckpointRestoreStrategy,
        config_path="sim.checkpoint.restore",
    )
    return strategy


def build_per_gm_checkpoint_restores(cfg: Any) -> dict[str, CheckpointRestoreStrategy]:
    """Build per-GM restore overrides from ``env.gm_orchestration.gms[*].restore``.

    Returns ``{gm_name: strategy}`` only for game masters that declare a
    ``restore`` block (same schema as ``sim.checkpoint.restore``). Game masters
    without one fall back to the global default, so this is empty for single-GM
    runs and for multi-GM runs that do not override any GM.
    """
    gms = OmegaConf.select(cfg, "env.gm_orchestration.gms", default=None)
    overrides: dict[str, CheckpointRestoreStrategy] = {}
    if not gms:
        return overrides
    for spec in gms:
        restore_cfg = OmegaConf.select(spec, "restore", default=None)
        if restore_cfg is None:
            continue
        name = str(
            OmegaConf.select(spec, "gm_name", default=None)
            or OmegaConf.select(spec, "name", default="")
            or ""
        ).strip()
        if name:
            overrides[name] = build_checkpoint_restore(restore_cfg)
    return overrides


def run_checkpoint_restores(
    context: RestoreContext,
    *,
    default_strategy: CheckpointRestoreStrategy,
    per_gm_strategies: Mapping[str, CheckpointRestoreStrategy],
) -> None:
    """Restore non-authoritative game masters with per-GM strategy overrides.

    The default strategy reconstructs every non-authoritative GM that has no
    override; each overridden GM is reconstructed by its own strategy. Every
    strategy receives the full game-master set (so flow-chain routing is intact)
    and only reconstructs the GMs not named in its context's
    ``authoritative_gm_names``.
    """
    names = [str(getattr(gm, "name", "")) for gm in context.game_masters]
    override_names = frozenset(name for name in names if name in per_gm_strategies)
    default_strategy.restore(
        replace(context, authoritative_gm_names=context.authoritative_gm_names | override_names)
    )
    for name in names:
        strategy = per_gm_strategies.get(name)
        if strategy is None or name in context.authoritative_gm_names:
            continue
        others = frozenset(other for other in names if other != name)
        strategy.restore(replace(context, authoritative_gm_names=others))


def _route_and_map_event(
    agent_name: str,
    label: str,
    data: Mapping[str, Any],
    game_masters: Sequence[Any],
    replay_names: frozenset[str],
    *,
    owner_name: str = "",
    flow_chains: Mapping[str, Any] | None = None,
) -> tuple[Any, ActionOutput | None]:
    """Route an event to its owning GM and map it via that GM's backend_type.

    When the row names its owning GM (``owner_name``, present on every real
    run's logs), the event is routed straight to that GM — correct even when
    several flow-chained GMs persist the same action. Untagged rows (e.g. test
    fixtures) fall back to deriving the owner from the agent's flow chain.

    Returns ``(game_master, action)`` to replay, or ``(None, None)`` to skip the
    event because its owning GM was already restored authoritatively (not in
    ``replay_names``) or no registered mapper maps the label.
    """
    if owner_name:
        owner = next(
            (gm for gm in game_masters if str(getattr(gm, "name", "")) == owner_name), None
        )
        if owner is not None:
            if owner_name not in replay_names:
                return None, None  # owner restored from an authoritative snapshot
            action = _map_event_for_gm(owner, label, data)
            return (owner, action) if action is not None else (None, None)
        # owner_name names no current GM -> fall back to flow-chain routing.
    for game_master in _candidate_game_masters(agent_name, game_masters, flow_chains):
        if str(getattr(game_master, "name", "")) not in replay_names:
            # Owned by an authoritative GM already restored from its snapshot.
            return None, None
        if replay_mapper_for(game_master) is None:
            continue
        action = _map_event_for_gm(game_master, label, data)
        if action is None:
            return None, None
        action_name = _first_tool_name(action)
        if action_name and not _gm_backend_exposes_action(game_master, action_name):
            continue
        return game_master, action
    return None, None


def _map_event_for_gm(game_master: Any, label: str, data: Mapping[str, Any]) -> ActionOutput | None:
    """Map one event using the GM backend's replay mapper.

    A label the GM's backend declares non-replayable (its setup/read rows, see
    ``BackendApp.non_replayable_labels``) is skipped before the mapper sees it.
    """
    if label in _replay_skipped_labels(game_master):
        return None
    mapper = replay_mapper_for(game_master)
    return mapper(label, data) if mapper is not None else None


def _candidate_game_masters(
    agent_name: str, game_masters: Sequence[Any], flow_chains: Mapping[str, Any] | None = None
) -> list[Any]:
    """Return the GM(s) that may own an agent's action, in routing order."""
    if not game_masters:
        raise ValueError("Checkpoint replay requires at least one game master.")
    if len(game_masters) == 1:
        return [game_masters[0]]

    by_name = {str(getattr(gm, "name", "")): gm for gm in game_masters}
    unnamed = [gm for gm in game_masters if not str(getattr(gm, "name", "")).strip()]
    if unnamed:
        raise ValueError("Checkpoint replay requires every game master to have a name.")
    if len(by_name) != len(game_masters):
        raise ValueError("Checkpoint replay requires unique game master names.")

    agent_flow = _flow_for_agent(agent_name, game_masters)
    chain = _flow_chain_for_flow(agent_flow, flow_chains)
    unknown = [name for name in chain if name not in by_name]
    if unknown:
        raise ValueError(
            f"Checkpoint replay flow '{agent_flow}' references unknown GM(s): {unknown}"
        )
    return [by_name[name] for name in chain]


def _first_tool_name(action: ActionOutput) -> str:
    """Return the first tool-call name in an ActionOutput, or '' if none."""
    tool_calls = getattr(action, "tool_calls", None) or []
    for call in tool_calls:
        name = str(getattr(call, "name", "") or "").strip()
        if name:
            return name
    return ""


def _flow_for_agent(agent_name: str, game_masters: Sequence[Any]) -> str:
    flows: set[str] = set()
    for gm in game_masters:
        flow_tags = getattr(gm, "agent_flow_tags", None)
        if isinstance(flow_tags, Mapping):
            flow = str(flow_tags.get(agent_name, "") or "").strip()
            if flow:
                flows.add(flow)
    if not flows:
        raise ValueError(f"Checkpoint replay requires agent_flow_tags for agent '{agent_name}'.")
    if len(flows) > 1:
        raise ValueError(
            f"Checkpoint replay found conflicting flows for agent '{agent_name}': {sorted(flows)}"
        )
    return next(iter(flows))


def _flow_chain_for_flow(flow: str, flow_chains: Mapping[str, Any] | None) -> list[str]:
    """Resolve a flow's GM chain from the config-resolved routing topology.

    ``flow_chains`` is the single authoritative map (engine config), so there is no
    longer any cross-GM reconciliation to do — the former "conflicting flow chains"
    case cannot arise from one source.
    """
    raw_chain = flow_chains.get(flow) if isinstance(flow_chains, Mapping) else None
    if isinstance(raw_chain, str):
        chain = [raw_chain.strip()] if raw_chain.strip() else []
    elif isinstance(raw_chain, Sequence) and not isinstance(raw_chain, (str, bytes)):
        # Skip ``None`` entries (staged "empty slots"): no GM resolves there.
        chain = [str(name).strip() for name in raw_chain if name is not None and str(name).strip()]
    elif raw_chain is None:
        chain = []
    else:
        raise ValueError(f"Checkpoint replay flow chain for '{flow}' must be a string or list.")
    if not chain:
        raise ValueError(f"Checkpoint replay requires flow_chains metadata for flow '{flow}'.")
    return chain


def _gm_backend_exposes_action(game_master: Any, action_name: str) -> bool:
    backend = getattr(game_master, "backend", None)
    actions = getattr(backend, "actions", None)
    if not callable(actions):
        return False
    for action in actions():
        if action_name in {
            str(getattr(action, "name", "")),
            str(getattr(action, "selectable_name", "")),
        }:
            return True
    return False
