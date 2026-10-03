"""Engine recorder implementations and episode summary helpers."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from silisocs.runtime.telemetry import SimMetricsCollector
from silisocs.simulation_engines.runtime_base import EngineRecorder, StepResult


def retry_empty() -> dict[str, Any]:
    """Return an empty retry telemetry payload."""
    return {
        "calls": 0,
        "failed_calls": 0,
        "retries": 0,
        "retry_per_call": 0.0,
        "failure_ratio": 0.0,
        "models_with_activity": 0,
    }


def probe_empty(total_agents: int) -> dict[str, Any]:
    """Return an empty probe phase payload."""
    return {
        "deployed": False,
        "total_agents": total_agents,
        "selected_agents": 0,
        "duration_s": 0.0,
        "dynamic_worker_cap": 0,
        "worker_limit": 0,
        "retry": retry_empty(),
    }


class DefaultEngineRecorder(EngineRecorder):
    """Small metrics/log writer used by the runtime loop."""

    def __init__(self, *, output_dir: str, record_active_agent_names: bool = False) -> None:
        self._output_dir = output_dir
        # Per-episode active-agent NAME lists are O(active x steps) memory held
        # for the whole run (and dumped into sim_metrics.json); counts are always
        # recorded, names only when sim.telemetry.record_active_agent_names asks.
        self._record_active_agent_names = bool(record_active_agent_names)
        self._metrics = SimMetricsCollector.get()

    def record_episode(
        self,
        *,
        episode: int,
        duration_s: float,
        total_agents: int,
        step_result: StepResult,
    ) -> None:
        retry_telemetry = dict(step_result.retry_telemetry or {})
        probe_phase = dict(step_result.probe_phase or probe_empty(total_agents))
        action_phase = dict(step_result.action_phase or {})
        phase_timings = dict(step_result.phase_timings or {})

        append_episode_run_stats(
            output_dir=self._output_dir,
            episode=episode,
            duration_s=duration_s,
            requested_workers=int(step_result.requested_workers),
            dynamic_worker_cap=int(step_result.dynamic_worker_cap),
            configured_worker_cap=step_result.configured_worker_cap,
            worker_limit=int(step_result.worker_limit),
            probe_dynamic_worker_cap=int(probe_phase.get("dynamic_worker_cap", 0)),
            probe_worker_limit=int(probe_phase.get("worker_limit", 0)),
            retry_telemetry=retry_telemetry,
            phase_timings=phase_timings,
            probe_phase=probe_phase,
            action_phase=action_phase,
        )

        episode_extra: dict[str, Any] = {}
        if self._record_active_agent_names:
            episode_extra["active_agent_names"] = sorted(step_result.active_agent_names)
        self._metrics.log_episode(
            episode=episode,
            duration_s=round(duration_s, 4),
            total_agents=total_agents,
            active_agents=len(step_result.active_agent_names),
            **episode_extra,
            skipped=bool(step_result.skipped),
            degraded=step_result.degraded,
            failed_turns=list(step_result.failed_turns),
            game_master=step_result.primary_game_master,
            worker_limit=int(step_result.worker_limit),
            requested_workers=int(step_result.requested_workers),
            phase_timings=phase_timings,
            configured_worker_cap=step_result.configured_worker_cap,
            retry_telemetry=retry_telemetry,
            probe_phase=probe_phase,
            action_phase=action_phase,
        )
        self._metrics.snapshot_resources(label=f"episode_{episode}_end")


def append_episode_run_stats(
    output_dir: str,
    episode: int,
    duration_s: float,
    requested_workers: int,
    dynamic_worker_cap: int,
    configured_worker_cap: int | None,
    worker_limit: int,
    probe_dynamic_worker_cap: int,
    probe_worker_limit: int,
    retry_telemetry: Mapping[str, Any],
    phase_timings: Mapping[str, float],
    probe_phase: Mapping[str, Any],
    action_phase: Mapping[str, Any],
) -> None:
    """Append structured per-episode lines to run_stats.log."""
    stats_path = os.path.join(output_dir, "run_stats.log")
    with open(stats_path, "a", encoding="utf-8") as f:
        f.write(f"Episode {episode} duration: {duration_s:.2f}s\n")
        f.write(
            f"Episode {episode} workers: requested={requested_workers}, "
            f"dynamic_cap={dynamic_worker_cap}, configured_cap={configured_worker_cap}, "
            f"effective={worker_limit}\n"
        )
        f.write(
            f"Episode {episode} probe_phase: deployed={probe_phase.get('deployed')}, "
            f"selected_agents={probe_phase.get('selected_agents')}, "
            f"dynamic_cap={probe_dynamic_worker_cap}, "
            f"effective_workers={probe_worker_limit}, "
            f"duration_s={probe_phase.get('duration_s')}, "
            f"calls={probe_phase.get('retry', {}).get('calls')}, "
            f"retries={probe_phase.get('retry', {}).get('retries')}, "
            f"retry_per_call={probe_phase.get('retry', {}).get('retry_per_call')}, "
            f"failures={probe_phase.get('retry', {}).get('failed_calls')}\n"
        )
        f.write(
            f"Episode {episode} action_phase: active_agents={action_phase.get('active_agents')}, "
            f"duration_s={action_phase.get('duration_s')}, "
            f"calls={action_phase.get('retry', {}).get('calls')}, "
            f"retries={action_phase.get('retry', {}).get('retries')}, "
            f"retry_per_call={action_phase.get('retry', {}).get('retry_per_call')}, "
            f"failures={action_phase.get('retry', {}).get('failed_calls')}\n"
        )
        f.write(
            f"Episode {episode} retry: models={retry_telemetry.get('model_count')}, "
            f"retry_samples={retry_telemetry.get('retry_samples')}, "
            f"retry_avg={retry_telemetry.get('retry_avg')}, "
            f"failure_ratio={retry_telemetry.get('failure_ratio')}, "
            f"retry_per_call={retry_telemetry.get('retry_per_call')}\n"
        )
        phase_summary = ", ".join(
            f"{phase}={elapsed:.3f}s" for phase, elapsed in sorted(phase_timings.items())
        )
        f.write(f"Episode {episode} timings: {phase_summary}\n")
