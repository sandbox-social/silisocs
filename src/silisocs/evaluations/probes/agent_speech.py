"""Probe deployment: structured questionnaire mode with single-probe fallback."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from silisocs.evaluations.probes.types import probe_row_fields
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from silisocs.runtime.types import ActionSpec, OutputType

logger = logging.getLogger(__name__)


def _count_probe_failure() -> None:
    """A probe the run survived without an answer: counted in run health, never silent."""
    SimMetricsCollector.get().increment_counter("probe_failures")


def _agent_name(agent) -> str:
    """Return the public agent name without depending on private storage."""
    return str(getattr(agent, "name", getattr(agent, "_agent_name", "unknown")))


def _probe_label(probe) -> str:
    return getattr(probe, "probe_name", getattr(probe, "name", type(probe).__name__))


def _probe_row(agent, probe, data: dict[str, Any]) -> dict[str, Any]:
    """One probe row, its ``data`` stamped with the probe's declaration.

    Every row — answered, failed, or from a duck-typed probe class — carries
    ``probe_class`` / ``analysis_kind`` / ``choices``, so evaluators type it from
    the row instead of re-reading the run's config in another process.
    """
    return {
        "source_user": _agent_name(agent),
        "label": _probe_label(probe),
        "data": {**probe_row_fields(probe), **data},
    }


def _failed_probe_data(probe, exc: Exception, probe_mode: str) -> dict[str, Any]:
    return {
        "probe_type": _probe_label(probe),
        "probe_return": None,
        "raw_response": None,
        "probe_error": str(exc),
        "probe_mode": probe_mode,
    }


def _build_questionnaire_prompt(agent, probes):
    """Build a single multi-question prompt for the agent."""
    lines = [
        "Return only answer lines in this exact style and order:",
        "Q0: <answer>",
        "Q1: <answer>",
        "Do not include any other text.",
        "",
        "Questions:",
    ]
    for idx, query in enumerate(probes):
        lines.append(f"Q{idx}: {query.form_question_for_agent(agent)}")
    return "\n".join(lines)


def _parse_q_prefixed_answers(raw_response: str, expected_count: int) -> dict[str, str]:
    """Parse ``Q0: ...`` lines (first occurrence wins); re-index a one-based ``Q1..Qn`` set."""
    parsed: dict[str, str] = {}
    line_pattern = re.compile(r"(?im)(?:^|\s)q(?P<idx>\d+)\s*[:\-]\s*(?P<answer>.+?)\s*$")
    for match in line_pattern.finditer(raw_response):
        idx = int(match.group("idx"))
        key = f"q{idx}"
        if key not in parsed:
            parsed[key] = match.group("answer").strip()

    if expected_count > 0 and "q0" not in parsed:
        one_based_keys = [f"q{i}" for i in range(1, expected_count + 1)]
        if all(k in parsed for k in one_based_keys):
            parsed = {f"q{i - 1}": parsed[f"q{i}"] for i in range(1, expected_count + 1)}
    return parsed


def _parse_numbered_answers(raw_response: str, expected_count: int) -> dict[str, str]:
    """Parse ``1. ...`` / ``1) ...`` numbered lines as one-based answers."""
    del expected_count
    parsed: dict[str, str] = {}
    numbered_pattern = re.compile(r"(?im)^\s*(?P<num>\d+)[\)\.\:\-]\s*(?P<answer>.+?)\s*$")
    for match in numbered_pattern.finditer(raw_response):
        idx = int(match.group("num")) - 1
        if idx >= 0:
            parsed[f"q{idx}"] = match.group("answer").strip()
    return parsed


def _parse_line_answers(raw_response: str, expected_count: int) -> dict[str, str]:
    """Fall back to taking the first ``expected_count`` non-empty lines in order."""
    fallback_lines = [line.strip() for line in raw_response.splitlines() if line.strip()]
    return {f"q{idx}": line for idx, line in enumerate(fallback_lines[:expected_count])}


# Tried in order; the first parser that yields any answers wins.
_QUESTIONNAIRE_PARSERS = (
    _parse_q_prefixed_answers,
    _parse_numbered_answers,
    _parse_line_answers,
)


def _parse_questionnaire_answers(raw_response: str, expected_count: int) -> dict[str, str]:
    """Parse ``Q0: ..., Q1: ...`` formatted answers from model output.

    Falls back to numbered lines, then to plain lines, when the model ignores the format.
    """
    for parse in _QUESTIONNAIRE_PARSERS:
        parsed = parse(raw_response, expected_count)
        if parsed:
            return parsed
    raise ValueError("Could not parse questionnaire answers from response.")


def _ask_structured_questionnaire(agent, probes) -> dict[str, str]:
    """Send the full questionnaire to an agent and parse the response."""
    questionnaire_prompt = _build_questionnaire_prompt(agent, probes)
    action_spec = ActionSpec(
        prompt=questionnaire_prompt,
        output_type=OutputType.TEXT,
        tag="probe",
    )
    raw_response = str(agent.act(action_spec=action_spec))
    return _parse_questionnaire_answers(raw_response, expected_count=len(probes))


def _run_single_probes(agent, probes, structured_error: Exception | None = None) -> list[dict]:
    """Fallback to native one-query-per-call probing."""
    agent_results = []
    for probe in probes:
        try:
            agent_probe_return = probe.submit(agent)
            agent_probe_return["probe_mode"] = "single_probe"
        except Exception as exc:
            logger.exception(
                "Probe failed for agent=%s probe=%s",
                _agent_name(agent),
                _probe_label(probe),
            )
            _count_probe_failure()
            agent_probe_return = _failed_probe_data(probe, exc, "single_probe")
        if structured_error is not None:
            agent_probe_return["structured_probe_error"] = str(structured_error)
        agent_results.append(_probe_row(agent, probe, agent_probe_return))
    return agent_results


def _run_single_probe_query(
    agent,
    probe,
    *,
    structured_error: Exception | None = None,
    fallback_reason: str | None = None,
) -> dict:
    """Fallback one failed structured question to native single-probe mode."""
    try:
        agent_probe_return = probe.submit(agent)
        agent_probe_return["probe_mode"] = "single_probe_fallback"
    except Exception as exc:
        logger.exception(
            "Single-probe fallback query failed for agent=%s query=%s",
            _agent_name(agent),
            _probe_label(probe),
        )
        _count_probe_failure()
        agent_probe_return = _failed_probe_data(probe, exc, "single_probe_fallback")
    if structured_error is not None:
        agent_probe_return["structured_probe_error"] = str(structured_error)
    if fallback_reason is not None:
        agent_probe_return["structured_fallback_reason"] = fallback_reason
    return _probe_row(agent, probe, agent_probe_return)


def _stamp_and_log(probe_event_logger, agent_results: list[dict], anchor: str) -> None:
    """Tag each probe row with its loop anchor, then log the batch."""
    for result in agent_results:
        result["anchor"] = anchor
    probe_event_logger.log(agent_results)


def deploy_probes_to_agent(agent, probes, probe_event_logger, anchor: str = "pre_step"):
    """Run all probes against a single agent: one text questionnaire for the probes
    that batch, a call of its own for each probe that does not (``batchable = False``).
    """
    if not probes:
        return

    alone = [probe for probe in probes if not getattr(probe, "batchable", True)]
    agent_results: list[dict] = _run_single_probes(agent, alone) if alone else []
    probes = [probe for probe in probes if probe not in alone]
    if not probes:
        _stamp_and_log(probe_event_logger, agent_results, anchor)
        return
    try:
        answers_by_id = _ask_structured_questionnaire(agent, probes)
    except Exception as exc:
        logger.exception(
            "Structured probe questionnaire failed for agent=%s. Falling back to single-probe mode.",
            _agent_name(agent),
        )
        agent_results += _run_single_probes(agent, probes, structured_error=exc)
        _stamp_and_log(probe_event_logger, agent_results, anchor)
        return

    for idx, probe in enumerate(probes):
        key = f"q{idx}"
        raw_answer = answers_by_id.get(key, "")

        if key not in answers_by_id or not str(raw_answer).strip():
            agent_results.append(
                _run_single_probe_query(
                    agent,
                    probe,
                    fallback_reason=f"missing_or_empty_structured_answer:{key}",
                )
            )
            continue

        try:
            agent_probe_return = probe.submit_with_raw_response(raw_answer)
            agent_probe_return["probe_mode"] = "single_structured_lines"
        except Exception as exc:
            logger.exception(
                "Structured probe parse failed for agent=%s probe=%s",
                _agent_name(agent),
                _probe_label(probe),
            )
            agent_results.append(
                _run_single_probe_query(
                    agent,
                    probe,
                    structured_error=exc,
                    fallback_reason=f"structured_parse_failed:{key}",
                )
            )
            continue

        agent_results.append(_probe_row(agent, probe, agent_probe_return))

    _stamp_and_log(probe_event_logger, agent_results, anchor)


def deploy_probes(
    agents,
    probes,
    probe_event_logger,
    worker_limit: int | None = None,
    anchor: str = "pre_step",
):
    """Deploy built probe objects to all agents in parallel with optional worker cap.

    ``probes`` are built once by the orchestrator (:func:`~silisocs.evaluations.
    probes.types.build_probe`); this function never reads probe config.
    """
    max_workers = None if worker_limit is None or worker_limit <= 0 else worker_limit
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                deploy_probes_to_agent, agent, probes, probe_event_logger, anchor
            ): agent
            for agent in agents
        }
        for future in as_completed(futures):
            agent = futures[future]
            try:
                future.result()
            except Exception:
                logger.exception(
                    "Probe deployment failed for agent=%s",
                    _agent_name(agent),
                )
                _count_probe_failure()
