"""Silisocs: a configuration-first social simulation framework.

Core abstractions are available directly from the top-level package::

    from silisocs import Agent, LanguageModel, BackendApp, app_action
    from silisocs import ActionSpec, ActionOutput, OutputType
    from silisocs import ProbeBase, RuntimeEngine
    from silisocs import compose_config, run_simulation, load_run

Internal modules can still be imported for advanced use cases, but the
symbols below cover the most common extension points.
"""

import importlib
from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("silisocs")
except PackageNotFoundError:  # pragma: no cover
    __version__ = "0.0.0"


_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    # Programmatic run API
    "compose_config": ("silisocs.runtime.execution.session", "compose_config"),
    "run_simulation": ("silisocs.runtime.execution.session", "run_simulation"),
    "load_run": ("silisocs.evaluations.run_artifact", "load_run"),
    "load_study": ("silisocs.evaluations.run_artifact", "load_study"),
    # Agents
    "Agent": ("silisocs.agents.base_agent", "Agent"),
    # Language models
    "LanguageModel": ("silisocs.runtime.language_models.base", "LanguageModel"),
    "NoLanguageModel": ("silisocs.runtime.language_models.base", "NoLanguageModel"),
    "InvalidResponseError": ("silisocs.runtime.language_models.base", "InvalidResponseError"),
    # Runtime types
    "ActionSpec": ("silisocs.runtime.types", "ActionSpec"),
    "ActionOutput": ("silisocs.runtime.types", "ActionOutput"),
    "OutputType": ("silisocs.runtime.types", "OutputType"),
    "ToolCall": ("silisocs.runtime.types", "ToolCall"),
    # Backends
    "ActionResult": ("silisocs.environments.backends.base", "ActionResult"),
    "BackendApp": ("silisocs.environments.backends.base", "BackendApp"),
    "PlatformBackedSocialApp": (
        "silisocs.environments.backends.social.app",
        "PlatformBackedSocialApp",
    ),
    "SocialBackendApp": ("silisocs.environments.backends.social.app", "SocialBackendApp"),
    "app_action": ("silisocs.environments.backends.base", "app_action"),
    # Engines
    "RuntimeEngine": ("silisocs.simulation_engines.base_engines", "RuntimeEngine"),
    # GM components
    "BaseComponent": ("silisocs.environments.gm.components.base", "BaseComponent"),
    "InitializeComponent": ("silisocs.environments.gm.components.base", "InitializeComponent"),
    "NextActingComponent": ("silisocs.environments.gm.components.base", "NextActingComponent"),
    "ObservationComponent": (
        "silisocs.environments.gm.components.base",
        "ObservationComponent",
    ),
    "ResolveComponent": ("silisocs.environments.gm.components.base", "ResolveComponent"),
    "UpdateComponent": ("silisocs.environments.gm.components.base", "UpdateComponent"),
    # Probes
    "ProbeBase": ("silisocs.evaluations.probes.types", "ProbeBase"),
    # Exceptions
    "SilisocError": ("silisocs.exceptions", "SilisocError"),
    "ConfigurationError": ("silisocs.exceptions", "ConfigurationError"),
    "ComponentError": ("silisocs.exceptions", "ComponentError"),
    "BackendError": ("silisocs.exceptions", "BackendError"),
    "ActionParseError": ("silisocs.exceptions", "ActionParseError"),
    "CheckpointError": ("silisocs.exceptions", "CheckpointError"),
}


def __getattr__(name: str):
    if name in _LAZY_IMPORTS:
        module_path, attr = _LAZY_IMPORTS[name]
        return getattr(importlib.import_module(module_path), attr)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Kept literal so static tools see the public names; must match _LAZY_IMPORTS.
__all__ = [
    "ActionOutput",
    "ActionParseError",
    "ActionResult",
    "ActionSpec",
    "Agent",
    "BackendApp",
    "BackendError",
    "BaseComponent",
    "CheckpointError",
    "ComponentError",
    "ConfigurationError",
    "InitializeComponent",
    "InvalidResponseError",
    "LanguageModel",
    "NextActingComponent",
    "NoLanguageModel",
    "ObservationComponent",
    "OutputType",
    "PlatformBackedSocialApp",
    "ProbeBase",
    "ResolveComponent",
    "RuntimeEngine",
    "SilisocError",
    "SocialBackendApp",
    "ToolCall",
    "UpdateComponent",
    "__version__",
    "app_action",
    "compose_config",
    "load_run",
    "load_study",
    "run_simulation",
]
