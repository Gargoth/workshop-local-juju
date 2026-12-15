"""Shared error type, subprocess helpers, locking, environment hygiene, and controller ownership."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import IO, Any

from workshop_local_juju.config import LocalJujuConfig

_UUID_RE = re.compile(r"^[a-zA-Z0-9-]+$")
_BLOCKED_EXACT_ENV = (
    "TF_DATA_DIR",
    "TF_WORKSPACE",
    "JUJU_CONTROLLER_ADDRESSES",
    "JUJU_USERNAME",
    "JUJU_PASSWORD",
    "JUJU_CA_CERT",
    "JUJU_CLIENT_ID",
    "JUJU_CLIENT_SECRET",
)


class LocalJujuError(RuntimeError):
    """Expected operational or validation error surfaced cleanly to stderr."""


def run_cmd(
    args: list[str] | tuple[str, ...],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    capture: bool = True,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run an external command and raise LocalJujuError on non-zero exit."""
    try:
        result = subprocess.run(
            args,
            cwd=cwd,
            env=env,
            input=input_text,
            text=True,
            capture_output=capture,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise LocalJujuError(f"{' '.join(args)} failed: {error}") from error
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() if capture else ""
        suffix = f": {detail}" if detail else f" (exit {result.returncode})"
        raise LocalJujuError(f"{' '.join(args)} failed{suffix}")
    return result


def sha256_file(path: Path) -> str:
    """Return the hex SHA256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def parse_json(raw: str, *, context: str) -> Any:
    """Parse JSON from an external command, raising LocalJujuError on malformed output."""
    try:
        return json.loads(raw)
    except ValueError as error:
        raise LocalJujuError(f"Cannot parse {context} JSON output.") from error


def atomic_write(path: Path, content: str | bytes) -> None:
    """Atomically write a private file in its parent directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        if isinstance(content, bytes):
            with os.fdopen(fd, "wb") as handle:
                os.chmod(tmp_path, 0o600)
                handle.write(content)
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                os.chmod(tmp_path, 0o600)
                handle.write(content)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


class StateLock:
    """Non-blocking exclusive flock on the guest state directory."""

    def __init__(self, lock_path: Path, *, busy_message: str) -> None:
        self._lock_path = lock_path
        self._busy_message = busy_message
        self._handle: IO[str] | None = None

    def acquire(self) -> StateLock:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = self._lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            handle.close()
            raise LocalJujuError(self._busy_message) from error
        self._handle = handle
        return self

    def release(self) -> None:
        if self._handle is not None:
            try:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            finally:
                self._handle.close()
                self._handle = None

    def __enter__(self) -> StateLock:
        return self.acquire()

    def __exit__(self, *_: object) -> None:
        self.release()


def check_environment(config: LocalJujuConfig) -> None:
    """Reject inherited TF_*/JUJU_* variables that would bypass local controller or state."""
    blocked = [
        *(key for key in os.environ if key.startswith("TF_CLI_ARGS") and os.environ[key]),
        *_BLOCKED_EXACT_ENV,
        f"TF_VAR_{config.terraform.charm_paths_var}",
        f"TF_VAR_{config.terraform.charm_resources_var}",
    ]
    for variable in blocked:
        if os.environ.get(variable):
            raise LocalJujuError(f"Unset {variable} before running this action.")


def require_bootstrapped(config: LocalJujuConfig) -> None:
    if not (config.state_dir / "controller").is_file():
        raise LocalJujuError("Run 'workshop run juju -- bootstrap' before continuing.")


def live_controller_uuid(config: LocalJujuConfig) -> str:
    """Query Juju for the configured controller's UUID and export JUJU_CONTROLLER."""
    require_bootstrapped(config)
    os.environ["JUJU_CONTROLLER"] = config.juju.controller
    raw = run_cmd(["juju", "controllers", "--format", "json"]).stdout
    try:
        controllers = json.loads(raw).get("controllers") or {}
        uuid = controllers.get(config.juju.controller, {}).get("uuid")
    except (ValueError, AttributeError) as error:
        raise LocalJujuError("Cannot parse 'juju controllers --format json' output.") from error
    if not isinstance(uuid, str) or not _UUID_RE.fullmatch(uuid):
        raise LocalJujuError("Cannot determine the current Juju controller UUID.")
    return uuid


def check_controller(config: LocalJujuConfig, *, claim: bool = False) -> str:
    """Verify the live controller matches bootstrap and owns this checkout's Terraform state."""
    controller_uuid = live_controller_uuid(config)
    recorded = (config.state_dir / "controller").read_text(encoding="utf-8").strip()
    if recorded != controller_uuid:
        raise LocalJujuError(
            "Juju controller UUID differs from bootstrap record "
            f"({config.state_dir / 'controller'})."
        )

    owner_record = config.state_dir / "terraform-owner"
    if not owner_record.is_file():
        raise LocalJujuError(
            f"Missing Terraform ownership record ({owner_record}); "
            "inspect the controller before retrying."
        )

    owner = owner_record.read_text(encoding="utf-8").strip()
    if owner == "unclaimed":
        if not claim:
            raise LocalJujuError(
                "This controller has not been claimed yet; run plan or deploy first."
            )
        tf_state = config.terraform_state_path
        leftover = [
            path
            for path in (tf_state, tf_state.with_name("terraform.tfstate.backup"))
            if path.exists()
        ]
        if leftover:
            listing = "\n".join(f"  {path}" for path in leftover)
            raise LocalJujuError(
                "Fresh controller found leftover Terraform state from an earlier deployment:\n"
                f"{listing}\n"
                "If you recreated the juju VM and want a clean deploy, remove those files and "
                "rerun.\n"
                "Otherwise, inspect them before continuing."
            )
        atomic_write(owner_record, f"{controller_uuid}\n")
        owner = controller_uuid

    if owner != controller_uuid:
        raise LocalJujuError(
            f"Terraform ownership ({owner_record}) belongs to a different controller; "
            "inspect before continuing."
        )
    return controller_uuid
