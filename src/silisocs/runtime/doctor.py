"""``silisocs doctor`` — environment health checks before an expensive run.

Reports Python/package versions, which optional extras are importable, which
provider API keys are set (never their values), and output-directory
writability. Missing extras and keys are warnings — only broken required
checks (Python version, writable output) fail the command.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import os
import shutil
import sys
import tempfile
from pathlib import Path

from silisocs.runtime.language_models.catalog import OPENAI_COMPATIBLE_PRESETS

_MIN_PYTHON = (3, 11)

# extra name -> (import names to probe, what the extra unlocks)
_EXTRAS = {
    "studio": (("fastapi", "jinja2", "uvicorn"), "Studio visual workspace"),
    "analysis": (("matplotlib", "pandas"), "evaluation plots, reports, and pandas exports"),
    "mastodon": (("mastodon",), "live Mastodon backend"),
    "concordia": (("concordia",), "Concordia compatibility bridge"),
}


def _importable(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def _provider_key_envs() -> dict[str, str]:
    """Map each provider to its API-key env var (from the OpenAI-compatible presets)."""
    envs = {"openai": "OPENAI_API_KEY"}
    for provider, (_base, key_env) in sorted(OPENAI_COMPATIBLE_PRESETS.items()):
        if key_env:
            envs[provider] = key_env
    return envs


def run_doctor(output_dir: str | Path | None = None) -> int:
    """Print environment health checks; return 0 unless a required check fails."""
    print("silisocs doctor\n")
    failures = _check_core()
    _check_extras()
    _check_harnesses()
    _check_provider_keys()
    failures += _check_output_dir(output_dir)

    print("\nNext steps:")
    print("  - validate a config without running: silisocs-config-dry-run")
    print("  - launch Studio: silisocs-studio")

    if failures:
        print(f"\n{failures} required check(s) failed.")
    else:
        print("\nAll required checks passed.")
    return 1 if failures else 0


def _line(ok: bool | None, text: str) -> None:
    """Print one check result: ``True`` passed, ``None`` a warning, ``False`` failed."""
    symbol = "✓" if ok else ("!" if ok is None else "✗")
    print(f"  {symbol} {text}")


def _check_core() -> int:
    """Report the Python and silisocs versions; return the number of failed checks."""
    print("Core:")
    python_ok = sys.version_info >= _MIN_PYTHON
    _line(
        python_ok,
        f"Python {sys.version.split()[0]} (requires >= {'.'.join(map(str, _MIN_PYTHON))})",
    )
    try:
        version = importlib.metadata.version("silisocs")
        _line(True, f"silisocs {version}")
    except Exception:
        _line(None, "silisocs version unknown (not installed as a package?)")
    return 0 if python_ok else 1


def _check_extras() -> None:
    """Report which optional extras are installed (warnings only)."""
    print("\nOptional extras:")
    for extra, (modules, unlocks) in _EXTRAS.items():
        installed = all(_importable(module) for module in modules)
        if installed:
            _line(True, f"{extra}: installed — {unlocks}")
        else:
            _line(None, f'{extra}: not installed — {unlocks}. pip install "silisocs[{extra}]"')


def _check_harnesses() -> None:
    """Report which agent harnesses are available (warnings only)."""
    print("\nHarness agents (real agent harnesses as silisocs agents):")
    hermes_ok = _importable("run_agent")
    if hermes_ok:
        _line(True, "hermes: run_agent importable — HermesAgent ready")
    else:
        _line(
            None,
            "hermes: not importable — `pip install hermes-agent` to enable HermesAgent. "
            "See docs/harness_agents.md",
        )
    for cli, agent in (("claude", "ClaudeCodeAgent"), ("codex", "CodexAgent")):
        found = shutil.which(cli)
        _line(
            True if found else None,
            f"{cli}: CLI {'found' if found else 'not found'} — "
            f"{agent} {'ready (needs a logged-in CLI)' if found else 'unavailable'}",
        )
    sandboxes = {name: shutil.which(name) for name in ("bwrap", "srt", "docker")}
    found_sandboxes = sorted(name for name, path in sandboxes.items() if path)
    _line(
        True if found_sandboxes else None,
        "sandbox: "
        + (
            f"{', '.join(found_sandboxes)} available for CLI harness agents (params.sandbox)"
            if found_sandboxes
            else "none of bwrap / srt / docker found — CLI harness agents run unsandboxed"
        ),
    )
    node_bin = shutil.which("node")
    openclaw_bin = shutil.which("openclaw")
    _line(True if node_bin else None, f"openclaw: node {'found' if node_bin else 'not found'}")
    _line(
        True if openclaw_bin else None,
        f"openclaw: binary {'found' if openclaw_bin else 'not found'} "
        "(only needed for OpenClaw harness agents)",
    )


def _check_provider_keys() -> None:
    """Report which provider API keys are set, never their values (warnings only)."""
    print("\nModel provider API keys (set/unset only; values never shown):")
    any_key = False
    for provider, env_name in _provider_key_envs().items():
        is_set = bool(os.environ.get(env_name))
        any_key = any_key or is_set
        _line(True if is_set else None, f"{provider}: {env_name} {'set' if is_set else 'unset'}")
    if not any_key:
        # NOT sim.llm.disabled: the no-op model returns no tool calls, and the
        # packaged sim.tool_calling.mode is `single`, so that flag fails every
        # agent turn (and now fails at build). `scripted` answers tool calls.
        print(
            "  ! no provider key set — runs need one, or sim.llm.provider=scripted "
            "(offline deterministic model) / a local api_base"
        )


def _check_output_dir(output_dir: str | Path | None) -> int:
    """Check runs can be written under ``output_dir``; return the number of failed checks."""
    print("\nOutput directory:")
    target = Path(output_dir) if output_dir else Path.cwd() / "outputs"
    probe_dir = (
        target if target.is_dir() else target.parent if target.parent.is_dir() else Path.cwd()
    )
    try:
        with tempfile.NamedTemporaryFile(dir=probe_dir, prefix=".silisocs-doctor-"):
            pass
        _line(True, f"writable: {probe_dir}")
    except OSError as error:
        _line(False, f"not writable: {probe_dir} ({error})")
        return 1
    return 0
