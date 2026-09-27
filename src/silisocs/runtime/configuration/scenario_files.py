"""The single search order for scenario data files.

Config validation and the persona-record loader both resolve relative data paths here,
so a file validation accepts is exactly the file the loader reads.
"""

from __future__ import annotations

from pathlib import Path

# Where a relative scenario data path is looked up, in order, under the scenario dir.
SCENARIO_FILE_SUBDIRS = ("", "input", "input/personas", "input/news_data")


def scenario_file_candidates(raw: Path, scenario_dir: Path) -> list[Path]:
    """The path as given, then each ``SCENARIO_FILE_SUBDIRS`` entry under the scenario dir."""
    if raw.is_absolute():
        return [raw]
    return [raw, *(scenario_dir / subdir / raw for subdir in SCENARIO_FILE_SUBDIRS)]
