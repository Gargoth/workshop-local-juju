"""Display Juju model status and run any optional project-owned post-status hook."""

from __future__ import annotations

import os
import subprocess

from workshop_local_juju.config import LocalJujuConfig
from workshop_local_juju.state import LocalJujuError, check_controller, check_environment, run_cmd


def run_status(config: LocalJujuConfig) -> None:
    """Show Juju models, configured model statuses, and run hooks.post_status if defined."""
    check_environment(config)
    check_controller(config, claim=False)
    controller = config.juju.controller
    run_cmd(["juju", "models", "-c", controller], cwd=config.root, capture=False)
    for model in config.juju.status_models:
        run_cmd(["juju", "status", "-m", f"{controller}:{model}"], cwd=config.root, capture=False)

    if config.hooks.post_status:
        hook_env = {
            **os.environ,
            "WORKSHOP_LOCAL_JUJU_CONTROLLER": controller,
            "WORKSHOP_LOCAL_JUJU_PROJECT": config.project,
        }
        result = subprocess.run(
            config.hooks.post_status,
            shell=True,
            cwd=config.root,
            env=hook_env,
            check=False,
        )
        if result.returncode != 0:
            raise LocalJujuError(f"hooks.post_status failed (exit {result.returncode})")
