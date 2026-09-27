"""Record, memory, and path loading for agent builders."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from silisocs.runtime.configuration.scenario_files import scenario_file_candidates
from silisocs.runtime.construction.agent_builders.common import (
    extract_path,
    normalize_memories,
    safe_path_exists,
    to_plain,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[5]

# Suffixes that mark a bare memory string as a file reference rather than memory text.
_MEMORY_FILE_SUFFIXES = frozenset({".txt", ".json", ".jsonl", ".md", ".csv", ".yaml", ".yml"})


class RecordLoader:
    """Load persona records and scenario-local support files."""

    def __init__(
        self,
        config: Any,
        *,
        scenario_name: str | None = None,
        project_root: str | Path | None = None,
    ):
        self.config = config
        self.scenario_name = scenario_name
        self.project_root = Path(project_root) if project_root is not None else _PROJECT_ROOT

    def load_records(
        self,
        data_cfg: dict[str, Any],
        *,
        max_records: int | None = None,
    ) -> list[dict[str, Any]]:
        records = to_plain(self._load_source_records(data_cfg, max_records=max_records))
        if isinstance(records, dict):
            records = list(records.values()) if data_cfg.get("expand_values") else [records]
        if not isinstance(records, list):
            raise ValueError(f"Expected list of records, got {type(records).__name__}")
        return [record if isinstance(record, dict) else {"value": record} for record in records]

    def _load_source_records(self, data_cfg: dict[str, Any], *, max_records: int | None) -> Any:
        """Load the raw records ``data_cfg.source`` names, before list normalization."""
        source = data_cfg.get("source", "local_json")
        if source == "inline":
            records = data_cfg.get("records", [])
        elif source == "config_path":
            records = extract_path(to_plain(self.config), _required_path(data_cfg, source))
        elif source == "csv":
            records = self.load_csv(_required_path(data_cfg, source), max_records=max_records)
        elif source == "jsonl":
            records = self.load_jsonl(_required_path(data_cfg, source), max_records=max_records)
        elif source == "hf_dataset":
            records = self.load_hf_dataset(data_cfg, max_records=max_records)
        elif source == "local_json":
            path = data_cfg.get("path") or data_cfg.get("dataset")
            if not path:
                raise ValueError(f"{source} source requires a `path` or `dataset` field")
            with open(self.resolve_file_path(str(path))) as f:
                records = json.load(f)
        elif "." in str(source):
            records = _load_custom_source(source, data_cfg, max_records=max_records)
        else:
            raise ValueError(
                f"Unknown persona data source {source!r}. Built-ins: inline, "
                "config_path, csv, jsonl, hf_dataset, local_json; or a dotted "
                "path to a callable (data_cfg, max_records=None) -> records."
            )
        return records

    def load_hf_dataset(
        self,
        data_cfg: dict[str, Any],
        *,
        max_records: int | None = None,
    ) -> list[dict[str, Any]]:
        dataset_name = data_cfg.get("dataset")
        split = data_cfg.get("split", "train")
        subset = data_cfg.get("subset")
        if not dataset_name:
            raise ValueError("hf_dataset source requires a `dataset` field")

        try:
            from datasets import load_dataset
        except ImportError as exc:
            raise ImportError(
                "This scenario's persona pipeline loads a Hugging Face dataset, "
                "which requires the optional `hf` extra. Install it with "
                "`uv sync --extra hf` (or `pip install 'silisocs[hf]'`)."
            ) from exc

        load_kwargs: dict[str, Any] = {"split": split}
        load_args: tuple[Any, ...] = (dataset_name, subset) if subset else (dataset_name,)
        dataset = load_dataset(*load_args, **load_kwargs)
        return self.materialize_hf_records(dataset, max_records=max_records)

    @staticmethod
    def materialize_hf_records(ds: Any, *, max_records: int | None) -> list[dict[str, Any]]:
        """Materialize at most ``max_records`` rows from a dataset-like object."""
        if max_records is None:
            return list(ds)
        limit = max(0, int(max_records))
        if limit == 0:
            return []

        if hasattr(ds, "select"):
            try:
                total = len(ds)
            except Exception:
                total = limit
            try:
                return list(ds.select(range(min(limit, total))))
            except Exception:
                pass

        records: list[dict[str, Any]] = []
        for idx, item in enumerate(ds):
            if idx >= limit:
                break
            records.append(item)
        return records

    def load_csv(self, path: str, *, max_records: int | None = None) -> list[dict[str, Any]]:
        file_path = self.resolve_file_path(str(path))
        records: list[dict[str, Any]] = []
        with open(file_path, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if max_records is not None and len(records) >= max_records:
                    break
                records.append(dict(row))
        return records

    def load_jsonl(self, path: str, *, max_records: int | None = None) -> list[dict[str, Any]]:
        file_path = self.resolve_file_path(str(path))
        records: list[dict[str, Any]] = []
        with open(file_path, encoding="utf-8") as f:
            for raw in f:
                if max_records is not None and len(records) >= max_records:
                    break
                line = raw.strip()
                if not line:
                    continue
                row = json.loads(line)
                records.append(row if isinstance(row, dict) else {"value": row})
        return records

    def scenario_paths(self, path_str: str) -> list[Path]:
        """Candidate locations for a scenario data file, in resolution order."""
        try:
            raw = Path(path_str)
        except (TypeError, ValueError, OSError):
            return []
        scenario_dir = self.project_root / "scenarios" / str(self.scenario_name or "default")
        return scenario_file_candidates(raw, scenario_dir)

    def resolve_file_path(self, path_str: str) -> Path:
        for candidate in self.scenario_paths(path_str):
            if safe_path_exists(candidate):
                return candidate
        raise FileNotFoundError(f"Unable to resolve path: {path_str}")

    def load_memories(self, value: Any) -> list[str]:
        value = to_plain(value)
        if value is None:
            return []
        if isinstance(value, list):
            merged: list[str] = []
            for item in value:
                merged.extend(self.load_memories(item))
            return merged
        if isinstance(value, dict):
            if path := value.get("path"):
                return self.load_memories(str(self.resolve_file_path(str(path))))
            return normalize_memories(value.get("text"))
        if not isinstance(value, str):
            return normalize_memories(value)
        return self._load_memory_string(value)

    def _load_memory_string(self, value: str) -> list[str]:
        """Memories from a string: a resolvable file's contents, else the text itself."""
        for candidate in self.scenario_paths(value):
            if safe_path_exists(candidate):
                return _read_memory_file(candidate)
        text = value.strip()
        if not any(ch.isspace() for ch in text) and Path(text).suffix.lower() in (
            _MEMORY_FILE_SUFFIXES
        ):
            # A single token with a file suffix is a file reference, not memory text: a
            # misspelled path must not silently become the literal memory "memorys.txt".
            raise FileNotFoundError(f"Unable to resolve memory file: {value}")
        return normalize_memories(value)


def _required_path(data_cfg: dict[str, Any], source: str) -> Any:
    """Return the ``path`` a file-backed persona data ``source`` requires."""
    path = data_cfg.get("path")
    if not path:
        raise ValueError(f"{source} source requires a `path` field")
    return path


def _load_custom_source(source: Any, data_cfg: dict[str, Any], *, max_records: int | None) -> Any:
    """Call a custom source: a dotted path to ``(data_cfg, max_records=None) -> records``.

    The same plain-callable seam as branch routers, no base class to subclass.
    """
    from silisocs.runtime.class_loading import load_attr

    try:
        loader = load_attr(str(source))
    except (ImportError, AttributeError) as exc:
        raise ValueError(
            f"Persona data source {source!r} was interpreted as a dotted "
            f"import path but did not resolve ({exc}). For a data FILE, "
            "use source: local_json/csv/jsonl with a `path` field."
        ) from exc
    return loader(data_cfg, max_records=max_records)


def _read_memory_file(path: Path) -> list[str]:
    """Memories from a file: a JSON document, or one memory per non-blank line."""
    if str(path).endswith(".json"):
        with open(path) as f:
            return normalize_memories(json.load(f))
    with open(path) as f:
        return [line.strip() for line in f if line.strip()]
