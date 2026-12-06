"""Shared pytest fixtures for the silisocs test suite.

The suite historically hand-rolled all scaffolding per file; this is the home for
genuinely shared, non-divergent fixtures.

Deliberate non-goal: the per-test ``LanguageModel`` doubles are NOT consolidated
here. They are purpose-built recording/routing stubs (e.g. ``_RoutingModel`` in
``test_native_runtime_interfaces``) with test-specific return behavior, not one
reusable model — the generic no-op / scripted cases are already served by
``NoLanguageModel`` / ``ScriptedLanguageModel``. Forcing them together would add
indirection without cutting real duplication.
"""

from __future__ import annotations

import os

# Cap implicit BLAS/OpenMP pools BEFORE anything imports numpy: on a many-core
# host each Python process otherwise spawns one BLAS thread per core, and the
# subprocess-driven e2e tests multiply that past per-user task limits (cgroup
# TasksMax / RLIMIT_NPROC), failing random thread-heavy tests with "can't start
# new thread". Nothing in the suite needs BLAS parallelism; `setdefault` keeps
# an explicit environment override in charge. Inherited by runner subprocesses,
# which copy `os.environ`.
for _variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_variable, "2")

import pytest  # noqa: E402

from silisocs.analysis import panel as analysis_panel  # noqa: E402
from silisocs.environments.backends import event_semantics  # noqa: E402
from silisocs.runtime.checkpointing import replay_mappers  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_run_discovery():
    """Drop Studio's memoized run discovery around each test.

    Discovery is memoized for a few seconds so clicking between list pages does
    not re-walk the output tree. Tests write runs and read them back instantly —
    far inside that window — so they get a clean catalog each time.
    """
    from silisocs.studio.catalog import clear_discovery_cache

    clear_discovery_cache()
    try:
        yield
    finally:
        clear_discovery_cache()


@pytest.fixture(autouse=True)
def _isolate_replay_mappers():
    """Snapshot and restore the module-global replay-mapper registry around each test.

    ``register_replay_mapper`` mutates a process-global dict, so a test that
    registers a custom ``backend_type`` would otherwise leak it into later tests.
    Restoring the snapshot can only remove leaked entries — it never changes a
    correct test's behavior — so this is safe to apply suite-wide.
    """
    snapshot = dict(replay_mappers._REPLAY_MAPPERS)
    try:
        yield
    finally:
        replay_mappers._REPLAY_MAPPERS.clear()
        replay_mappers._REPLAY_MAPPERS.update(snapshot)


@pytest.fixture(autouse=True)
def _isolate_panel_registry():
    """Restore the process-global analysis panel registry around each test.

    A test that ``@register_panel``s a throwaway panel (one that raises, to test
    isolation) would otherwise leak it into later tests that open every panel.
    The built-ins register on import, which happens once per process, so they are
    loaded before the snapshot: restoring an earlier one would drop them for good.
    """
    analysis_panel._load_builtins()
    snapshot = dict(analysis_panel._PANELS)
    try:
        yield
    finally:
        analysis_panel._PANELS.clear()
        analysis_panel._PANELS.update(snapshot)


@pytest.fixture(autouse=True)
def _isolate_backend_capability_registries():
    """Restore the process-global semantics registries around each test.

    ``register_event_semantics`` (and the resolution cache) would otherwise leak a
    test's throwaway backend type into later tests.
    """
    snapshots: list[tuple[dict, dict]] = [
        (event_semantics._EVENT_SEMANTICS, dict(event_semantics._EVENT_SEMANTICS)),
        (
            event_semantics._RESOLVED_EVENT_SEMANTICS,
            dict(event_semantics._RESOLVED_EVENT_SEMANTICS),
        ),
    ]
    try:
        yield
    finally:
        for registry, snapshot in snapshots:
            registry.clear()
            registry.update(snapshot)
