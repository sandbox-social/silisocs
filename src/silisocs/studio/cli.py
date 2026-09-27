"""Console entry point for Silisocs Studio."""

from __future__ import annotations

import argparse
import socket


def main() -> int:
    """Launch the local Studio server."""
    parser = argparse.ArgumentParser(description="Launch Silisocs Studio")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address")
    parser.add_argument(
        "--allow-host",
        action="append",
        default=[],
        help="Extra host name browsers may use to reach Studio (repeatable)",
    )
    parser.add_argument("--port", type=int, default=8765, help="HTTP port")
    parser.add_argument(
        "--output-root",
        default="outputs",
        help="Directory whose run artifacts Studio indexes and launches into",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Where Studio keeps its job queue and workspace state (default: <repo-root>/.silisocs)",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Project checkout holding scenarios/ and experiments/ (default: current directory)",
    )
    parser.add_argument(
        "--scenario-repo",
        action="append",
        default=[],
        help="Trusted repository containing scenarios/ and optional silisocs-studio.yaml",
    )
    parser.add_argument(
        "--max-concurrent-runs",
        type=int,
        default=1,
        help="How many launched runs may execute at once (others queue)",
    )
    args = parser.parse_args()
    try:
        import uvicorn
    except ImportError:
        print('silisocs-studio requires: pip install "silisocs[studio]"')
        return 1
    from silisocs.studio.app import create_app

    wildcard = args.host in {"0.0.0.0", "::"}
    allowed = [args.host, *args.allow_host]
    if wildcard:  # reachable by this machine's own names
        allowed += [socket.gethostname(), socket.getfqdn()]
    app = create_app(
        args.output_root,
        state_dir=args.state_dir,
        repo_root=args.repo_root,
        max_concurrent_runs=args.max_concurrent_runs,
        scenario_repositories=tuple(args.scenario_repo),
        allowed_hosts=allowed,
    )
    shown = "127.0.0.1" if wildcard else args.host
    shown = f"[{shown}]" if ":" in shown else shown
    print(
        f"Silisocs Studio: http://{shown}:{args.port}/?token={app.state.studio.auth_token}",
        flush=True,
    )
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
