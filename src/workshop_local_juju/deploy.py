"""Artifact resolution, Terraform plan/apply, and skopeo rock publishing."""

from __future__ import annotations

import glob
import hashlib
import json
import os
import platform
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from workshop_local_juju.config import ArtifactConfig, LocalJujuConfig
from workshop_local_juju.state import (
    LocalJujuError,
    StateLock,
    check_controller,
    check_environment,
    require_bootstrapped,
    run_cmd,
)


@dataclass(frozen=True)
class ResolvedArtifact:
    """Concrete local paths and content-addressed image tag for one configured artifact."""

    name: str
    rock_path: Path | None
    image_ref: str | None
    charm_rel_path: str | None


def _resolve_single_path(
    root: Path, pattern: str, kind: str, name: str, *, select: str = "single"
) -> Path:
    if any(ch in pattern for ch in "*?["):
        matches = sorted(Path(p) for p in glob.glob(str(root / pattern)))
        files = [path for path in matches if path.is_file()]
        if not files:
            raise LocalJujuError(f"No {kind} file matched '{pattern}' for artifact '{name}'.")
        if len(files) > 1:
            if select == "latest":
                return max(files, key=lambda path: path.stat().st_mtime_ns)
            listing = ", ".join(str(path.relative_to(root)) for path in files)
            raise LocalJujuError(
                f"Multiple {kind} files matched '{pattern}' for artifact '{name}': {listing}"
            )
        return files[0]
    candidate = root / pattern
    if not candidate.is_file():
        raise LocalJujuError(f"Missing {kind} file '{pattern}' for artifact '{name}'.")
    return candidate


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_artifacts(config: LocalJujuConfig) -> list[ResolvedArtifact]:
    """Resolve configured local rocks and charms into concrete paths and sha256 image tags."""
    resolved: list[ResolvedArtifact] = []
    for artifact in config.artifacts:
        resolved.append(_resolve_one(config, artifact))
    return resolved


def _resolve_one(config: LocalJujuConfig, artifact: ArtifactConfig) -> ResolvedArtifact:
    rock_path: Path | None = None
    image_ref: str | None = None
    charm_rel_path: str | None = None

    if artifact.rock is not None:
        rock_path = _resolve_single_path(
            config.root, artifact.rock, "rock", artifact.name, select=artifact.select
        )
        image_ref = (
            f"{config.registry.address}/{artifact.image_name}:sha256-{_sha256_file(rock_path)}"
        )

    if artifact.charm is not None:
        charm_path = _resolve_single_path(
            config.root, artifact.charm, "charm", artifact.name, select=artifact.select
        )
        charm_rel_path = os.path.relpath(charm_path, config.terraform_dir)

    return ResolvedArtifact(
        name=artifact.name,
        rock_path=rock_path,
        image_ref=image_ref,
        charm_rel_path=charm_rel_path,
    )


def _terraform_var_args(config: LocalJujuConfig, artifacts: list[ResolvedArtifact]) -> list[str]:
    charm_vars = {a.name: a.charm_rel_path for a in artifacts if a.charm_rel_path is not None}
    image_vars = {a.name: a.image_ref for a in artifacts if a.image_ref is not None}
    args: list[str] = []
    if charm_vars:
        args.append(f"-var={config.terraform.charm_paths_var}={json.dumps(charm_vars)}")
    if image_vars:
        args.append(f"-var={config.terraform.charm_resources_var}={json.dumps(image_vars)}")
    return args


def _prepare(config: LocalJujuConfig) -> list[ResolvedArtifact]:
    check_environment(config)
    if config.artifacts and platform.machine() != "x86_64":
        raise LocalJujuError(
            "Local charm and rock artifacts require an amd64 (x86_64) environment."
        )
    require_bootstrapped(config)
    artifacts = resolve_artifacts(config)
    check_controller(config, claim=True)
    run_cmd(
        ["terraform", f"-chdir={config.terraform_dir}", "init", "-input=false"],
        cwd=config.root,
        capture=False,
    )
    workspace = run_cmd(
        ["terraform", f"-chdir={config.terraform_dir}", "workspace", "show"], cwd=config.root
    ).stdout.strip()
    if workspace != config.terraform.workspace:
        raise LocalJujuError(
            f"Only the '{config.terraform.workspace}' Terraform workspace is supported "
            f"(current: '{workspace}')."
        )
    return artifacts


def _publish_rock(rock_path: Path, image_ref: str) -> None:
    local_digest = run_cmd(
        ["skopeo", "inspect", "--format", "{{.Digest}}", f"oci-archive:{rock_path}"]
    ).stdout.strip()
    if not local_digest.startswith("sha256:"):
        raise LocalJujuError(f"Cannot determine image digest for {rock_path}.")

    remote = subprocess.run(
        [
            "skopeo",
            "inspect",
            "--tls-verify=false",
            "--format",
            "{{.Digest}}",
            f"docker://{image_ref}",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    remote_digest = remote.stdout.strip() if remote.returncode == 0 else ""
    if remote_digest != local_digest:
        run_cmd(
            [
                "skopeo",
                "copy",
                "--insecure-policy",
                "--dest-tls-verify=false",
                f"oci-archive:{rock_path}",
                f"docker://{image_ref}",
            ],
            capture=False,
        )
        verified = run_cmd(
            [
                "skopeo",
                "inspect",
                "--tls-verify=false",
                "--format",
                "{{.Digest}}",
                f"docker://{image_ref}",
            ]
        ).stdout.strip()
        if verified != local_digest:
            raise LocalJujuError(f"Registry image does not match {rock_path}.")


def run_plan(config: LocalJujuConfig) -> None:
    """Validate artifacts/ownership and preview Terraform changes without uploading rocks."""
    require_bootstrapped(config)
    with StateLock(config.state_dir / "lock", busy_message="Another local Juju action is running."):
        artifacts = _prepare(config)
        run_cmd(
            [
                "terraform",
                f"-chdir={config.terraform_dir}",
                "plan",
                *_terraform_var_args(config, artifacts),
            ],
            cwd=config.root,
            capture=False,
        )


def run_deploy(config: LocalJujuConfig) -> None:
    """Plan, prompt for confirmation, push changed rocks, and apply the exact saved plan."""
    require_bootstrapped(config)
    with StateLock(config.state_dir / "lock", busy_message="Another local Juju action is running."):
        artifacts = _prepare(config)
        fd, plan_name = tempfile.mkstemp(prefix="terraform-plan.", dir=config.state_dir)
        os.close(fd)
        plan_file = Path(plan_name)

        def _handle_term(_signum: int, _frame: object) -> None:
            raise SystemExit(143)

        prev_sigterm = signal.signal(signal.SIGTERM, _handle_term)
        try:
            run_cmd(
                [
                    "terraform",
                    f"-chdir={config.terraform_dir}",
                    "plan",
                    "-input=false",
                    f"-out={plan_file}",
                    *_terraform_var_args(config, artifacts),
                ],
                cwd=config.root,
                capture=False,
            )
            sys.stdout.write("Apply this plan? Type yes to confirm: ")
            sys.stdout.flush()
            answer = sys.stdin.readline()
            if answer.rstrip("\r\n") != "yes":
                raise LocalJujuError("Deployment cancelled.")

            for artifact in artifacts:
                if artifact.rock_path is not None and artifact.image_ref is not None:
                    _publish_rock(artifact.rock_path, artifact.image_ref)

            run_cmd(
                [
                    "terraform",
                    f"-chdir={config.terraform_dir}",
                    "apply",
                    "-input=false",
                    str(plan_file),
                ],
                cwd=config.root,
                capture=False,
            )
        finally:
            signal.signal(signal.SIGTERM, prev_sigterm)
            plan_file.unlink(missing_ok=True)
