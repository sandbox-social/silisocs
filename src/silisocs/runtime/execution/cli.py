"""The ``silisocs`` command line: subcommand dispatch and the Hydra entrypoint.

:func:`cli_main` is the console-script entry point. It handles the helper
subcommands (``doctor``, ``tutorial``, ``new-scenario``, ``new-study``) and the
help screens itself, and hands everything else to :func:`main`, the
:func:`hydra.main` app that composes the ``experiment`` config and runs it via
:func:`silisocs.runtime.execution.session.run_simulation`.

The CLI accepts a ``--config-path`` allowing external scenario directories to
override package defaults. Use repeated ``--overlay-config-path`` flags to
layer additional override trees.
"""

import os
import sys
from collections.abc import Sequence
from typing import NamedTuple

import hydra
from omegaconf import DictConfig

from silisocs.exceptions import ConfigurationError
from silisocs.runtime.configuration.external import (
    inject_external_config_path,
    register_search_path_plugin,
)
from silisocs.runtime.execution.session import CONF_DIR, run_simulation


@hydra.main(version_base=None, config_path=str(CONF_DIR), config_name="experiment")
def main(cfg: DictConfig):
    """Hydra entrypoint for running an experiment (see :func:`run_simulation`)."""
    try:
        run_simulation(cfg)
    except ConfigurationError as exc:  # incl. ConfigValidationError and strict-param errors
        if os.environ.get("HYDRA_FULL_ERROR") == "1":
            raise
        # Rejected user input, not a crash: Hydra would bury the (deliberately
        # actionable) message under a stack trace. SystemExit passes through
        # Hydra's error reporting untouched.
        print(str(exc), file=sys.stderr)
        sys.exit(1)


def _inject_external_config_path() -> None:
    """Run external config preprocessing before Hydra composes config."""
    inject_external_config_path()


def _register_search_path_plugin() -> None:
    """Register the Hydra search-path plugin."""
    register_search_path_plugin()


class _Subcommand(NamedTuple):
    """One ``silisocs <name>`` subcommand as the help screens describe it."""

    usage: str
    summary: str
    details: str
    # Name of the single optional positional argument, "" when the subcommand
    # takes flags instead (those are parsed by Typer, not here).
    positional: str = ""


_SUBCOMMANDS: dict[str, _Subcommand] = {
    "doctor": _Subcommand(
        usage="silisocs doctor [OUTPUT_DIR]",
        summary="environment health checks (no API key needed)",
        details=(
            "Reports Python/silisocs versions, which optional extras are installed,\n"
            "which provider credentials are set, and whether runs can be written to\n"
            "disk. OUTPUT_DIR is the directory to test for writability (default: a\n"
            "temporary directory). Exits non-zero when a required check fails."
        ),
        positional="OUTPUT_DIR",
    ),
    "tutorial": _Subcommand(
        usage="silisocs tutorial [OUTPUT_DIR]",
        summary="guided scripted demo run + artifact tour",
        details=(
            "Runs a small deterministic simulation on the scripted model provider (no\n"
            "API key needed), then walks through the artifacts it produced.\n"
            "OUTPUT_DIR is where the demo run is written\n"
            "(default: ./outputs/tutorial/<timestamp>)."
        ),
        positional="OUTPUT_DIR",
    ),
    "new-scenario": _Subcommand(
        usage="silisocs new-scenario --from-spec-json JSON [--output-dir DIR]",
        summary="scaffold a scenario config directory",
        details="Writes and validates scenarios/<name>/conf/ from a ScenarioSpec JSON blob.",
    ),
    "new-study": _Subcommand(
        usage="silisocs new-study --from-spec-json JSON [--output-dir DIR]",
        summary="scaffold a study directory",
        details="Writes and validates a study.yaml plan from a StudySpec JSON blob.",
    ),
}

_HELP_FLAGS = ("-h", "--help")


def _print_help() -> None:
    """Print the top-level help screen (subcommands + companion commands)."""
    subcommands = "\n".join(f"  {name:<13} {spec.summary}" for name, spec in _SUBCOMMANDS.items())
    print(
        f"""\
silisocs — native social simulation framework

Usage:
  silisocs [key=value ...]        run a simulation (Hydra config overrides)
  silisocs <subcommand> [args]    run a helper command

First run (no API key needed):
  silisocs tutorial

Subcommands:
{subcommands}
  help          print this screen

Companion commands installed alongside silisocs:
  silisocs-studio           visual workspace: build, launch, inspect, analyse runs
  silisocs-study            run and manage multi-run studies
  silisocs-report           render an analysis report from a finished run
  silisocs-config-dry-run   compose a config and report problems without running

Seeing the composed config:
  silisocs --cfg job [key=value ...]        print the fully composed config
  silisocs --config-path <dir> --cfg job    ...for an external scenario directory

Run `silisocs <subcommand> --help` for one subcommand, or `silisocs --hydra-help`
for Hydra's own flags (multirun, sweeps, launchers)."""
    )


def _print_subcommand_help(name: str) -> None:
    """Print usage + description for a single subcommand."""
    spec = _SUBCOMMANDS[name]
    headline = spec.summary[:1].upper() + spec.summary[1:]
    print(f"usage: {spec.usage}\n\n{headline}.\n\n{spec.details}")


def _optional_path_argument(name: str, args: Sequence[str]) -> str | None:
    """Return the lone optional positional for ``name``, rejecting flag-shaped input."""
    spec = _SUBCOMMANDS[name]
    if not args:
        return None
    if args[0].startswith("-"):
        raise SystemExit(
            f"silisocs {name}: unrecognised option {args[0]!r}; this subcommand takes "
            f"an optional {spec.positional} path.\nusage: {spec.usage}"
        )
    if len(args) > 1:
        raise SystemExit(
            f"silisocs {name}: unexpected extra argument {args[1]!r}.\nusage: {spec.usage}"
        )
    return args[0]


def cli_main() -> None:
    """CLI entry point: dispatch subcommands, else preprocess flags and run Hydra main."""
    args = sys.argv[1:]
    command = args[0] if args else ""
    rest = args[1:]

    # Hydra owns --help, which would otherwise hide everything below it.
    if command in (*_HELP_FLAGS, "help"):
        _print_help()
        return

    if command in ("doctor", "tutorial"):
        if any(arg in _HELP_FLAGS for arg in rest):
            _print_subcommand_help(command)
            return
        target = _optional_path_argument(command, rest)
        if command == "doctor":
            from silisocs.runtime.doctor import run_doctor

            sys.exit(run_doctor(target))
        from silisocs.runtime.tutorial import run_tutorial

        sys.exit(run_tutorial(target))

    if command in ("new-scenario", "new-study"):
        # Typer owns these subcommands' help (it lists their options); only the
        # short flag it does not accept is normalised here.
        sys.argv = [sys.argv[0], *("--help" if arg == "-h" else arg for arg in args)]
        from silisocs.scenario_gen.cli import scenario_gen_cli

        scenario_gen_cli()
        return

    _inject_external_config_path()
    _register_search_path_plugin()
    main()


if __name__ == "__main__":
    cli_main()
