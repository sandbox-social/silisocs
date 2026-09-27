"""Existence checks for the data files a scenario config references."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from omegaconf import DictConfig, OmegaConf

from silisocs.runtime.configuration.scenario_files import scenario_file_candidates
from silisocs.runtime.configuration.validation._persona import (
    FIXED_ACTION_SETS_PATHS,
    select_persona_classes,
)

# Persona ``data.source`` values that name a file on disk (as opposed to inline
# records, a config path, or a remote dataset), so a typo'd path can be caught
# before any model is built.
_FILE_DATA_SOURCES: frozenset[str] = frozenset({"local_json", "csv", "jsonl"})


def validate_data_files(cfg: DictConfig, scenario_path: Path) -> None:
    """
    Validate that referenced data files exist.

    Args:
        cfg: scenario configuration
        scenario_path: Path to scenario directory

    Raises
    ------
        FileNotFoundError: If required files don't exist
    """
    selected = select_persona_classes(cfg)
    classes_path, class_pipeline = selected if selected is not None else ("", {})

    missing_files = _missing_legacy_data_files(
        cfg, scenario_path, has_class_pipeline=bool(class_pipeline)
    )
    for class_name, class_cfg in class_pipeline.items():
        if isinstance(class_cfg, (Mapping, DictConfig)):
            where = f"{classes_path}.{class_name}"
            missing_files.extend(_missing_persona_class_files(where, class_cfg, scenario_path))
    for base in FIXED_ACTION_SETS_PATHS:
        fixed_action_file = OmegaConf.select(cfg, f"{base}.file")
        if fixed_action_file and _resolve_local_path(str(fixed_action_file), scenario_path) is None:
            missing_files.append(f"{base}.file path not found: {fixed_action_file}")

    if missing_files:
        raise FileNotFoundError(
            "Data file validation failed. Missing files:\n"
            + "\n".join(f"  - {f}" for f in missing_files)
        )

    print("✓ Data file validation passed")


def _resolve_local_path(raw_path: str, scenario_path: Path) -> Path | None:
    """Return the file the persona loader would read for ``raw_path``, or None."""
    if not raw_path:
        return None
    candidates = scenario_file_candidates(Path(raw_path), scenario_path)
    return next((candidate for candidate in candidates if candidate.exists()), None)


def _missing_legacy_data_files(
    cfg: DictConfig, scenario_path: Path, *, has_class_pipeline: bool
) -> list[str]:
    """Missing files named by the pre-pipeline ``data`` block (persona and news files)."""
    missing: list[str] = []
    if not has_class_pipeline and hasattr(cfg, "data") and hasattr(cfg.data, "persona_file"):
        persona_file = scenario_path / "input" / "personas" / cfg.data.persona_file
        if not persona_file.exists():
            missing.append(str(persona_file))

    # The news file only matters when a news agent is used.
    data = getattr(cfg, "data", None)
    use_news_agent = getattr(data, "use_news_agent", None)
    if (
        use_news_agent
        and use_news_agent != "none"
        and data is not None
        and hasattr(data, "news_file")
    ):
        news_file = scenario_path / "input" / "news_data" / f"{data.news_file}.json"
        if not news_file.exists():
            missing.append(str(news_file))
    return missing


def _missing_persona_class_files(
    where: str, class_cfg: Mapping[str, Any], scenario_path: Path
) -> list[str]:
    """Missing ``data.path`` / ``shared_memories.path`` files for one persona class."""
    missing: list[str] = []
    data_cfg = class_cfg.get("data")
    if isinstance(data_cfg, (Mapping, DictConfig)):
        # ``local_json`` is the default source, so an omitted ``source`` with a
        # ``path`` is still a file reference.
        data_source = str(data_cfg.get("source") or "local_json").strip()
        data_path = data_cfg.get("path") or data_cfg.get("dataset")
        if (
            data_source in _FILE_DATA_SOURCES
            and data_path
            and _resolve_local_path(str(data_path), scenario_path) is None
        ):
            missing.append(f"{where}.data.path not found: {data_path}")

    shared_memories = class_cfg.get("shared_memories")
    if isinstance(shared_memories, (Mapping, DictConfig)):
        shared_path = shared_memories.get("path")
        if shared_path and _resolve_local_path(str(shared_path), scenario_path) is None:
            missing.append(f"{where}.shared_memories.path not found: {shared_path}")
    return missing
