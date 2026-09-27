"""Import check for every configured ``class_path``."""

from typing import Any

from omegaconf import DictConfig, OmegaConf

from silisocs.runtime.class_loading import load_attr


def _collect_class_paths(node: Any, location: str, found: list[tuple[str, str]]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            child_location = f"{location}.{key}" if location else str(key)
            if str(key) == "class_path" and isinstance(value, str) and value.strip():
                found.append((location or "<root>", value.strip()))
            else:
                _collect_class_paths(value, child_location, found)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _collect_class_paths(item, f"{location}[{index}]", found)


def validate_class_paths(cfg: DictConfig) -> None:
    """Verify every configured ``class_path`` is importable before any LLM call.

    Without this, a typo'd class path only surfaces at runtime-assembly time,
    after models are constructed and (for checkpoint resumes) state is loaded.
    """
    container = OmegaConf.to_container(cfg, resolve=False)
    found: list[tuple[str, str]] = []
    _collect_class_paths(container, "", found)

    errors: list[str] = []
    for location, class_path in found:
        if "${" in class_path:
            continue  # interpolation resolved later; cannot check statically
        if not class_path.rpartition(".")[0]:
            errors.append(
                f"{location}: '{class_path}' is not a fully qualified class path "
                "(expected 'package.module.ClassName')"
            )
            continue
        try:
            # The shared loader, so a path retired by a refactor reports its
            # curated migration hint here rather than a bare ImportError.
            load_attr(class_path)
        except (ImportError, AttributeError, ValueError) as exc:
            errors.append(f"{location}: cannot import '{class_path}': {exc}")
    if errors:
        raise ValueError(
            "Configured class_path entries failed to import:\n  - " + "\n  - ".join(errors)
        )
    print(f"✓ class_path validation passed ({len(found)} checked)")
