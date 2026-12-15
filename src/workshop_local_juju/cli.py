"""CLI entrypoint for workshop-local-juju."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from pathlib import Path

from workshop_local_juju.access import run_access
from workshop_local_juju.bootstrap import run_bootstrap
from workshop_local_juju.config import (
    DEFAULT_CONFIG_FILE,
    ConfigError,
    LocalJujuConfig,
    load_config,
)
from workshop_local_juju.deploy import run_deploy, run_plan
from workshop_local_juju.stage_charm import stage_and_deploy_charm
from workshop_local_juju.state import LocalJujuError
from workshop_local_juju.status import run_status
from workshop_local_juju.sync import run_sync

_CommandHandler = Callable[[argparse.Namespace], int]


def _with_config(
    action: Callable[[LocalJujuConfig, argparse.Namespace], None],
) -> _CommandHandler:
    """Wrap a config-backed subcommand action into a uniform int-returning CLI handler."""

    def _handler(args: argparse.Namespace) -> int:
        action(load_config(args.config), args)
        return 0

    return _handler


def _handle_bootstrap(config: LocalJujuConfig, args: argparse.Namespace) -> None:
    run_bootstrap(
        config,
        min_memory_mb=args.min_memory_mb,
        controller_constraints=args.controller_constraints,
        controller_memory_limit=args.controller_memory_limit,
        wait_timeout_seconds=args.wait_timeout,
        skip_memory_check=args.skip_memory_check,
    )


def _handle_stage_charm(args: argparse.Namespace) -> int:
    return stage_and_deploy_charm(
        charm_path=args.charm,
        app_name=args.app,
        model=args.model,
        resources=args.resource,
        units=args.units,
        prefix=args.prefix,
    )


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config",
        type=Path,
        default=Path(DEFAULT_CONFIG_FILE),
        help=f"Path to TOML configuration file (default: {DEFAULT_CONFIG_FILE}).",
    )

    parser = argparse.ArgumentParser(
        prog="workshop-local-juju",
        description="Unopinionated local Juju + MicroK8s + Terraform Workshop CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    boot = sub.add_parser(
        "bootstrap", parents=[common], help="Bootstrap LXD, MicroK8s, MetalLB, Juju."
    )
    boot.add_argument("--min-memory-mb", type=int, default=None)
    boot.add_argument("--controller-constraints", type=str, default=None)
    boot.add_argument("--controller-memory-limit", type=str, default=None)
    boot.add_argument("--wait-timeout", type=int, default=None)
    boot.add_argument("--skip-memory-check", action="store_true")
    boot.set_defaults(handler=_with_config(_handle_bootstrap))

    plan = sub.add_parser(
        "plan", parents=[common], help="Preview Terraform changes without pushing rocks."
    )
    plan.set_defaults(handler=_with_config(lambda config, _: run_plan(config)))

    deploy = sub.add_parser(
        "deploy", parents=[common], help="Confirm plan, push rocks, and apply Terraform."
    )
    deploy.set_defaults(handler=_with_config(lambda config, _: run_deploy(config)))

    status = sub.add_parser(
        "status", parents=[common], help="Show Juju models, statuses, and post-status hook."
    )
    status.set_defaults(handler=_with_config(lambda config, _: run_status(config)))

    acc = sub.add_parser(
        "access", parents=[common], help="Configure nftables forwarding or run --proxy."
    )
    acc.add_argument("--proxy", action="store_true", help="Run HTTP->HTTPS browser proxy.")
    acc.set_defaults(
        handler=_with_config(lambda config, args: run_access(config, proxy=args.proxy))
    )

    stage = sub.add_parser(
        "stage-charm",
        help="Stage a local .charm under $HOME and run juju deploy or refresh.",
    )
    stage.add_argument("--charm", type=Path, required=True)
    stage.add_argument("--app", required=True)
    stage.add_argument("--model", required=True)
    stage.add_argument("--resource", action="append", default=[])
    stage.add_argument("--units", type=int, default=None)
    stage.add_argument("--prefix", default="local-juju")
    stage.set_defaults(handler=_handle_stage_charm)

    sync_cmd = sub.add_parser(
        "sync",
        parents=[common],
        help="Sync local source code into a running K8s workload container and restart Pebble.",
    )
    sync_cmd.add_argument("target", help="Target name from [[sync]] in local-juju.toml.")
    sync_cmd.add_argument(
        "--no-restart",
        action="store_true",
        help="Copy files without restarting the configured Pebble service.",
    )
    sync_cmd.set_defaults(
        handler=_with_config(
            lambda config, args: run_sync(config, args.target, restart=not args.no_restart)
        )
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    args = _build_parser().parse_args(argv)
    try:
        handler: _CommandHandler = args.handler
        return handler(args)
    except (ConfigError, LocalJujuError, OSError) as error:
        print(f"{args.command}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
