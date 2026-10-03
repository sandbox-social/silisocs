"""Trusted scenario repositories and declarative extension discovery for Studio."""

from __future__ import annotations

import ast
import contextlib
import functools
import hashlib
import importlib
import inspect
import pkgutil
import sys
import threading
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from silisocs.runtime.class_loading import load_attr
from silisocs.runtime.io.atomic import write_text_atomic
from silisocs.studio.scenario_repository import ScenarioRepository

_MANIFEST_NAMES = ("silisocs-studio.yaml", "silisocs-studio.yml")
_MAX_NICKNAME_LENGTH = 64
_FIRST_PRINTABLE_CODEPOINT = 32
_EXTENSION_KEYS = frozenset(
    {
        "agent.builders",
        "agent.classes",
        "analysis.panels",
        "analysis.scenes",
        "backend.classes",
        "component.action_prompt",
        "component.initialize",
        "component.next_acting",
        "component.observe",
        "component.resolve",
        "component.update",
        "evaluation.presets",
        "game_master.classes",
        "policy.loop",
        "policy.participation",
        "policy.probe",
        "policy.router",
        "policy.step",
        "policy.turn",
    }
)
_SKIPPED_MODULE_PARTS = frozenset(
    # Run outputs are data (possibly downloaded): never catalogued as code.
    {
        ".git",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
        "outputs",
        "scenarios",
        "tests",
    }
)
# The framework's extension roots and the catalog each one's subclasses fill.
# Everything else is derived from the installed class tree (``_installed_classes``),
# so a project subclassing a shipped intermediate class (``NativeAgent``,
# ``PlatformBackedSocialApp``, ``AppObservationComponent``, ...) is discovered too.
_ROOT_CATALOGS = {
    "silisocs.agents.base_agent.Agent": "agent.classes",
    "silisocs.analysis.exploration.ExplorationScene": "analysis.scenes",
    "silisocs.analysis.panel.Panel": "analysis.panels",
    "silisocs.environments.backends.base.BackendApp": "backend.classes",
    "silisocs.environments.backends.social.app.SocialBackendApp": "backend.classes",
    "silisocs.environments.gm.base_game_master.BaseGameMaster": "game_master.classes",
    "silisocs.environments.gm.components.base.ActionPromptComponent": "component.action_prompt",
    "silisocs.environments.gm.components.base.InitializeComponent": "component.initialize",
    "silisocs.environments.gm.components.base.NextActingComponent": "component.next_acting",
    "silisocs.environments.gm.components.base.ObservationComponent": "component.observe",
    "silisocs.environments.gm.components.observe.ObservationComponent": "component.observe",
    "silisocs.environments.gm.components.base.ResolveComponent": "component.resolve",
    "silisocs.environments.gm.components.base.UpdateComponent": "component.update",
    "silisocs.runtime.construction.agent_builders.base.AgentBuilder": "agent.builders",
    "silisocs.simulation_engines.policies.participation.ParticipationPolicy": (
        "policy.participation"
    ),
}


def _source_id(path: Path) -> str:
    return hashlib.sha256(str(path).encode()).hexdigest()[:12]


def _import_roots(path: Path) -> list[str]:
    return [str(root) for root in (path / "src", path) if root.is_dir()]


def _scenario_root(path: Path) -> Path:
    nested = path / "scenarios"
    if nested.is_dir():
        return nested
    if path.is_dir() and any((child / "conf").is_dir() for child in path.iterdir()):
        return path
    raise ValueError(f"{path} does not contain a scenarios directory or scenario config roots")


@dataclass(frozen=True)
class RepositorySource:
    """One explicit local source of scenario documents and Python extensions."""

    id: str
    path: Path
    scenario_root: Path
    label: str
    primary: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe source metadata."""
        return {
            "id": self.id,
            "path": str(self.path),
            "scenario_root": str(self.scenario_root),
            "label": self.label,
            "nickname": self.label,
            "primary": self.primary,
        }


def _manifest_extensions(source: RepositorySource) -> dict[str, set[str]]:
    manifest = next(
        (source.path / name for name in _MANIFEST_NAMES if (source.path / name).is_file()), None
    )
    if manifest is None:
        return {}
    payload = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
    if not isinstance(payload, Mapping):
        raise ValueError(f"{manifest} must contain a mapping")
    raw = payload.get("extensions") or {}
    if not isinstance(raw, Mapping):
        raise ValueError(f"{manifest}: extensions must be a mapping")
    result: dict[str, set[str]] = {}
    for raw_key, raw_values in raw.items():
        key = str(raw_key)
        if key not in _EXTENSION_KEYS:
            raise ValueError(f"{manifest}: unknown extension catalog {key!r}")
        values = [raw_values] if isinstance(raw_values, str) else raw_values
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise ValueError(f"{manifest}: extensions.{key} must be a string or list of strings")
        result[key] = {item.strip() for item in values if item.strip()}
    return result


def discover_extensions(source: RepositorySource) -> dict[str, set[str]]:
    """Read optional non-class extension metadata from a project manifest."""
    return _manifest_extensions(source)


@dataclass(frozen=True)
class _InstalledClasses:
    """Every installed framework class under an extension root, by catalog."""

    qualified: Mapping[str, str]
    by_name: Mapping[str, frozenset[str]]
    roots: frozenset[str]


def _import_package_tree(package: str) -> None:
    module = importlib.import_module(package)
    for info in pkgutil.walk_packages(module.__path__, f"{package}.", onerror=lambda _: None):
        if not info.name.endswith(".__main__"):
            # An optional dependency a built-in needs may be absent here.
            with contextlib.suppress(ImportError):
                importlib.import_module(info.name)


@functools.cache
def _installed_classes() -> _InstalledClasses:
    """Map each installed ``silisocs`` subclass of a root to the root's catalog.

    Imports happen here, on first discovery (Studio's warm-up thread), never at
    module import: each root, then the package tree that defines it, so every
    shipped intermediate class is in ``__subclasses__()`` before the walk.
    """
    qualified: dict[str, str] = {}
    for root_path, catalog in _ROOT_CATALOGS.items():
        root = load_attr(root_path)
        _import_package_tree(root.__module__.rpartition(".")[0])
        pending = [root]
        while pending:
            cls = pending.pop()
            name = f"{cls.__module__}.{cls.__qualname__}"
            if name in qualified or not cls.__module__.startswith("silisocs."):
                continue
            qualified[name] = catalog
            pending.extend(cls.__subclasses__())
    by_name: dict[str, set[str]] = defaultdict(set)
    for name, catalog in qualified.items():
        by_name[name.rpartition(".")[2]].add(catalog)
    return _InstalledClasses(
        qualified=qualified,
        by_name={name: frozenset(catalogs) for name, catalogs in by_name.items()},
        roots=frozenset(_ROOT_CATALOGS),
    )


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else ""


def _dotted_name(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        owner = _dotted_name(node.value)
        return f"{owner}.{node.attr}" if owner else ""
    return node.id if isinstance(node, ast.Name) else ""


def _imported_names(tree: ast.Module, module_name: str) -> dict[str, str]:
    """Map each top-level imported local name to the dotted path it names."""
    names: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            package = module_name.split(".")[: -node.level] if node.level else []
            origin = ".".join([*package, *([node.module] if node.module else [])])
            for alias in node.names:
                names[alias.asname or alias.name] = f"{origin}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                head = alias.name.partition(".")[0]
                names[alias.asname or head] = alias.name if alias.asname else head
    return names


def _installed_base_catalog(base: ast.expr, imports: Mapping[str, str]) -> str | None:
    """Catalog of a base that names an installed framework class, if any."""
    installed = _installed_classes()
    dotted = _dotted_name(base)
    head, _, rest = dotted.partition(".")
    qualified = ".".join(filter(None, (imports.get(head, head), rest)))
    if catalog := installed.qualified.get(qualified):
        return catalog
    # A package re-export (``from silisocs.agents import NativeAgent``) or a
    # star import: match the class name, but only when it is unambiguous and
    # the base was not imported from some other package.
    if head in imports and not qualified.startswith("silisocs."):
        return None
    catalogs = installed.by_name.get(qualified.rpartition(".")[2], frozenset())
    return next(iter(catalogs)) if len(catalogs) == 1 else None


# Policies are structural Protocols (nothing inherits from them), so a project class
# is recognised by implementing the Protocol's method. The required parameters are
# read from the Protocol itself, never restated here, so Studio cannot drift from it.
_STRUCTURAL_CATALOGS = {
    "policy.probe": (
        "silisocs.simulation_engines.runtime_base.ProbeSchedulePolicy",
        "should_run_probe_phase",
    ),
    "policy.turn": ("silisocs.simulation_engines.runtime_base.TurnPolicy", "run"),
    "policy.step": ("silisocs.simulation_engines.runtime_base.StepStrategy", "run"),
    "policy.loop": ("silisocs.simulation_engines.runtime_base.LoopStrategy", "run"),
    "policy.router": ("silisocs.simulation_engines.policies.routers.Router", "__call__"),
}


@dataclass(frozen=True)
class _ProtocolShape:
    method: str
    keywords: frozenset[str]  # required named parameters
    positional: int  # required positional-only parameters (named freely)


@functools.cache
def _protocol_shapes() -> dict[str, _ProtocolShape]:
    shapes: dict[str, _ProtocolShape] = {}
    for catalog, (protocol_path, method) in _STRUCTURAL_CATALOGS.items():
        parameters = list(
            inspect.signature(getattr(load_attr(protocol_path), method)).parameters.values()
        )[1:]
        required = [p for p in parameters if p.default is inspect.Parameter.empty]
        shapes[catalog] = _ProtocolShape(
            method,
            frozenset(p.name for p in required if p.kind is not inspect.Parameter.POSITIONAL_ONLY),
            sum(p.kind is inspect.Parameter.POSITIONAL_ONLY for p in required),
        )
    return shapes


def _implements(node: ast.ClassDef, shape: _ProtocolShape) -> bool:
    method = next(
        (
            item
            for item in node.body
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and item.name == shape.method
        ),
        None,
    )
    if method is None:
        return False
    arguments = method.args
    positional = [*arguments.posonlyargs, *arguments.args][1:]  # drop self
    named = {argument.arg for argument in (*positional, *arguments.kwonlyargs)}
    return shape.keywords <= named and (
        len(positional) >= shape.positional or bool(arguments.vararg)
    )


def _is_abstract(node: ast.ClassDef) -> bool:
    """Whether a class is not offered for selection: abstract, or declares itself unavailable.

    A class that sets ``unavailable_reason`` (a reserved class path that raises at
    construction) resolves but is left out of the catalogs.
    """
    return any(
        _base_name(decorator) == "abstractmethod"
        for item in node.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        for decorator in item.decorator_list
    ) or any(
        isinstance(target, ast.Name) and target.id == "unavailable_reason"
        for item in node.body
        for target in (
            item.targets
            if isinstance(item, ast.Assign)
            else [item.target]
            if isinstance(item, ast.AnnAssign)
            else []
        )
    )


def _class_catalog_from_shape(node: ast.ClassDef, imports: Mapping[str, str]) -> str | None:
    for base in node.bases:
        if catalog := _installed_base_catalog(base, imports):
            return catalog
    matches = [catalog for catalog, shape in _protocol_shapes().items() if _implements(node, shape)]
    # The most specific Protocol wins (a loop's run() also satisfies a looser shape).
    return max(matches, key=lambda c: len(_protocol_shapes()[c].keywords), default=None)


def _class_catalogs(module_name: str, source: str) -> dict[str, set[str]]:
    """Classify module classes from bases and structural method signatures."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    # A same-module class shadows an import; one the tree does not know is
    # followed by the fixed point below.
    imports = _imported_names(tree, module_name) | {
        name: f"{module_name}.{name}" for name in classes
    }
    roots = _installed_classes().roots
    candidates = {
        name: node
        for name, node in classes.items()
        if f"{module_name}.{name}" not in roots and not _is_abstract(node)
    }
    catalogs = {
        name: catalog
        for name, node in candidates.items()
        if (catalog := _class_catalog_from_shape(node, imports))
    }
    changed = True
    while changed:
        changed = False
        for name, node in candidates.items():
            if name in catalogs:
                continue
            inherited = next(
                (
                    catalogs[base_name]
                    for base in node.bases
                    if (base_name := _base_name(base)) in catalogs
                ),
                None,
            )
            if inherited:
                catalogs[name] = inherited
                changed = True
    found: dict[str, set[str]] = defaultdict(set)
    for name, catalog in catalogs.items():
        found[catalog].add(f"{module_name}.{name}")
    return dict(found)


def _project_module_files(
    source: RepositorySource,
) -> Iterable[tuple[str, Path]]:
    roots = [source.path / "src", source.path]
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        candidates = [
            path for path in root.iterdir() if path.is_dir() and (path / "__init__.py").is_file()
        ]
        candidates.extend(path for path in root.glob("*.py") if path.name != "setup.py")
        for candidate in candidates:
            paths = candidate.rglob("*.py") if candidate.is_dir() else (candidate,)
            for path in paths:
                resolved = path.resolve()
                if resolved in seen or _SKIPPED_MODULE_PARTS.intersection(path.parts):
                    continue
                seen.add(resolved)
                try:
                    text = path.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    continue
                if "class " not in text:  # nothing to classify: skip the parse
                    continue
                relative = path.relative_to(root).with_suffix("")
                parts = list(relative.parts)
                if parts[-1] == "__init__":
                    parts.pop()
                if parts:
                    yield ".".join(parts), path


def discover_project_classes(
    source: RepositorySource,
) -> tuple[dict[str, set[str]], list[str]]:
    """Classify project implementations without importing project modules."""
    found: dict[str, set[str]] = defaultdict(set)
    errors: list[str] = []
    for module_name, path in _project_module_files(source):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            errors.append(f"{module_name}: {type(exc).__name__}: {exc}")
            continue
        for catalog, values in _class_catalogs(module_name, text).items():
            found[catalog].update(values)
    return dict(found), errors


class WorkspaceCatalog:
    """Workspace and external repositories available to one Studio instance."""

    def __init__(
        self,
        repository_root: str | Path,
        state_dir: str | Path,
        *,
        additional: Iterable[str | Path] = (),
    ) -> None:
        self.repository_root = Path(repository_root).expanduser().resolve()
        self.state_path = Path(state_dir).expanduser().resolve() / "repositories.yaml"
        self._sources: dict[str, RepositorySource] = {}
        self._extension_cache: dict[str, dict[str, set[str]]] = {}
        # Guards both the source map (mutated by add/rename/remove while request
        # threads iterate it) and the extension cache.
        self._lock = threading.RLock()
        self._import_roots: dict[str, list[str]] = {}  # the sys.path entries each source added
        self.discovery_errors: dict[str, list[str]] = {}
        self._add_source(self.repository_root, primary=True)
        for stored_path, nickname in self._stored_sources():
            try:
                self._add_source(Path(stored_path), nickname=nickname)
            except (OSError, ValueError):
                continue
        for additional_path in additional:
            try:
                self._add_source(Path(additional_path))
            except (OSError, ValueError):
                continue

    def _stored_sources(self) -> tuple[tuple[str, str], ...]:
        if not self.state_path.is_file():
            return ()
        payload = yaml.safe_load(self.state_path.read_text(encoding="utf-8")) or {}
        if not isinstance(payload, Mapping) or payload.get("version") != 1:
            raise ValueError(f"{self.state_path}: expected repository config version 1")
        entries = payload.get("repositories") if isinstance(payload, Mapping) else None
        if not isinstance(entries, list):
            raise ValueError(f"{self.state_path}: repositories must be a list")
        if any(not isinstance(item, Mapping) for item in entries):
            raise ValueError(f"{self.state_path}: each repository must contain path and nickname")
        stored = tuple(
            (str(item.get("path") or "").strip(), str(item.get("nickname") or "").strip())
            for item in entries
        )
        if any(not path or not nickname for path, nickname in stored):
            raise ValueError(f"{self.state_path}: repository path and nickname must be non-empty")
        return stored

    def _nickname(self, value: str, path: Path, *, source_id: str = "") -> str:
        nickname = str(value).strip() or path.name
        if (
            not nickname
            or len(nickname) > _MAX_NICKNAME_LENGTH
            or any(ord(char) < _FIRST_PRINTABLE_CODEPOINT for char in nickname)
        ):
            raise ValueError("Repository nickname must be 1-64 printable characters")
        duplicate = next(
            (
                source
                for source in self._sources.values()
                if source.id != source_id and source.label.casefold() == nickname.casefold()
            ),
            None,
        )
        if duplicate:
            raise ValueError(
                f"Repository nickname {nickname!r} is already used by {duplicate.path}"
            )
        return nickname

    def _add_source(
        self,
        path: Path,
        *,
        nickname: str = "",
        primary: bool = False,
    ) -> RepositorySource:
        resolved = path.expanduser().resolve()
        source_id = "workspace" if primary else _source_id(resolved)
        source = RepositorySource(
            id=source_id,
            path=resolved,
            scenario_root=resolved / "scenarios" if primary else _scenario_root(resolved),
            label=(
                "Workspace" if primary else self._nickname(nickname, resolved, source_id=source_id)
            ),
            primary=primary,
        )
        with self._lock:
            self._sources[source.id] = source
        # The path was explicitly trusted. Make its packages importable only when
        # an existing class-path seam later imports a selected implementation —
        # appended, so a project module can never shadow an installed package.
        added = [root for root in _import_roots(resolved) if root not in sys.path]
        sys.path.extend(added)
        self._import_roots.setdefault(source.id, []).extend(added)
        return source

    def _persist(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        entries = [
            {"path": str(item.path), "nickname": item.label}
            for item in self.sources
            if not item.primary
        ]
        write_text_atomic(
            self.state_path,
            yaml.safe_dump({"version": 1, "repositories": entries}, sort_keys=False),
        )

    @property
    def sources(self) -> tuple[RepositorySource, ...]:
        """Return configured sources with the primary workspace first."""
        with self._lock:
            sources = tuple(self._sources.values())
        return tuple(sorted(sources, key=lambda item: (not item.primary, item.label)))

    def source(self, source_id: str | None = None) -> RepositorySource:
        """Resolve one source id, defaulting to the primary workspace."""
        key = str(source_id or "workspace")
        try:
            return self._sources[key]
        except KeyError as exc:
            raise KeyError(f"Unknown repository source {key!r}") from exc

    def add(self, path: str | Path, *, nickname: str = "") -> RepositorySource:
        """Trust and persist an additional project repository."""
        with self._lock:
            source = self._add_source(Path(path), nickname=nickname)
            self._extension_cache.pop(source.id, None)
            self._persist()
        return source

    def rename(self, source_id: str, nickname: str) -> RepositorySource:
        """Rename a connected repository without changing its runtime identity."""
        with self._lock:
            source = self.source(source_id)
            if source.primary:
                raise ValueError("The primary workspace repository cannot be renamed")
            renamed = RepositorySource(
                id=source.id,
                path=source.path,
                scenario_root=source.scenario_root,
                label=self._nickname(nickname, source.path, source_id=source.id),
            )
            self._sources[source.id] = renamed
            self._persist()
        return renamed

    def remove(self, source_id: str) -> None:
        """Disconnect a non-primary repository."""
        with self._lock:
            source = self.source(source_id)
            if source.primary:
                raise ValueError("The primary workspace repository cannot be removed")
            del self._sources[source.id]
            self._extension_cache.pop(source.id, None)
            self.discovery_errors.pop(source.id, None)
            self._persist()
        for import_root in self._import_roots.pop(source.id, []):
            if import_root in sys.path:
                sys.path.remove(import_root)

    def scenario_repository(self, source_id: str | None = None) -> ScenarioRepository:
        """Return the scenario document store for one source."""
        return ScenarioRepository(self.source(source_id).scenario_root)

    def scenarios(self) -> list[dict[str, Any]]:
        """List scenarios across all connected sources."""
        items: list[dict[str, Any]] = []
        for source in self.sources:
            items.extend(
                {
                    **item,
                    "source": source.id,
                    "source_label": source.label,
                    "source_path": str(source.path),
                    "config_pattern": str(source.scenario_root / "{scenario}" / "conf"),
                }
                for item in self.scenario_repository(source.id).list()
            )
        return sorted(items, key=lambda item: (item["name"], item["source_label"]))

    def extension_catalog(self) -> dict[str, list[dict[str, str]]]:
        """Return discovered extension values grouped by runtime contract."""
        with self._lock:
            catalog: dict[str, list[dict[str, str]]] = defaultdict(list)
            for source in self.sources:
                values_by_kind = self._extension_cache.get(source.id)
                if values_by_kind is None:
                    errors: list[str] = []
                    try:
                        values_by_kind = {
                            key: set(values) for key, values in discover_extensions(source).items()
                        }
                    except (OSError, ValueError, yaml.YAMLError) as exc:
                        values_by_kind = {}
                        errors.append(f"manifest: {type(exc).__name__}: {exc}")
                    classes, class_errors = discover_project_classes(source)
                    errors.extend(class_errors)
                    for key, values in classes.items():
                        values_by_kind.setdefault(key, set()).update(values)
                    self._extension_cache[source.id] = values_by_kind
                    self.discovery_errors[source.id] = errors
                for kind, values in values_by_kind.items():
                    catalog[kind].extend(
                        {"value": value, "origin": source.label, "source": source.id}
                        for value in sorted(values)
                    )
            return dict(catalog)

    def refresh_extensions(self) -> None:
        """Discard discovery caches so changed project code is scanned again."""
        with self._lock:
            self._extension_cache.clear()
            self.discovery_errors.clear()

    def extension_options(
        self,
        kind: str,
        *,
        preferred_source: str = "workspace",
    ) -> tuple[dict[str, str], ...]:
        """Return raw extension values with source-aware presentation labels."""
        entries = sorted(
            self.extension_catalog().get(kind, ()),
            key=lambda item: (item["source"] != preferred_source, item["origin"], item["value"]),
        )
        unique: dict[str, dict[str, str]] = {}
        for item in entries:
            unique.setdefault(
                item["value"],
                {
                    "value": item["value"],
                    "label": f"{item['origin']} -> {item['value'].rsplit('.', 1)[-1]}",
                },
            )
        return tuple(unique.values())
