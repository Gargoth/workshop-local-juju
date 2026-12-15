"""Stage a local .charm under $HOME so the confined Juju snap can deploy or refresh it."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from workshop_local_juju.state import LocalJujuError

_PREFIX_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")


def stage_and_deploy_charm(
    *,
    charm_path: Path,
    app_name: str,
    model: str,
    resources: list[str],
    units: int | None = None,
    prefix: str = "local-juju",
) -> int:
    """Copy charm_path into $HOME, run juju deploy or refresh, and always clean up."""
    if not _PREFIX_RE.fullmatch(prefix):
        raise LocalJujuError(f"Invalid staging prefix: {prefix!r}")
    staging_dir = Path(tempfile.mkdtemp(prefix=f"{prefix}-charm.", dir=Path.home()))
    exit_code = 0
    try:
        staged_charm = staging_dir / charm_path.name
        shutil.copy2(charm_path, staged_charm)

        status_proc = subprocess.run(
            ["juju", "status", "-m", model, "--format", "json"],
            text=True,
            capture_output=True,
            check=False,
        )
        if status_proc.returncode != 0:
            if status_proc.stderr:
                sys.stderr.write(status_proc.stderr)
            exit_code = status_proc.returncode
            return exit_code

        parsed = json.loads(status_proc.stdout)
        apps = (parsed.get("applications") or {}) if isinstance(parsed, dict) else {}
        resource_args: list[str] = []
        for item in resources:
            resource_args.extend(["--resource", item])

        if app_name in apps:
            cmd = [
                "juju",
                "refresh",
                app_name,
                "-m",
                model,
                "--path",
                str(staged_charm),
                *resource_args,
            ]
        else:
            cmd = [
                "juju",
                "deploy",
                str(staged_charm),
                app_name,
                "-m",
                model,
                *resource_args,
            ]
            if units is not None:
                cmd.extend(["--num-units", str(units)])

        deploy_proc = subprocess.run(cmd, check=False)
        exit_code = deploy_proc.returncode
    except (OSError, ValueError) as error:
        raise LocalJujuError(f"stage-charm failed: {error}") from error
    finally:
        try:
            shutil.rmtree(staging_dir)
        except OSError as error:
            print(f"stage-charm: cleanup failed for {staging_dir}: {error}", file=sys.stderr)
            if exit_code == 0:
                exit_code = 1
    return exit_code
