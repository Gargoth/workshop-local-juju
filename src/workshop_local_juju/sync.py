"""Sync local source directories into running K8s workload containers without rebuilding rocks.

Streams an in-memory tar archive over ``microk8s kubectl exec -i`` stdin to the container's
``python3`` instead of using ``juju scp`` or ``juju ssh``:
- ``juju`` is a strict snap and cannot read project files outside ``$HOME`` (e.g. ``/project``).
- ``juju ssh --container`` wraps commands in ``sh -c``, which fails on ``base: bare`` rocks that
  omit ``/bin/sh``.
- ``base: bare`` Python rocks include ``python3`` but typically omit ``tar`` and ``rsync``.
"""

from __future__ import annotations

import functools
import io
import json
import os
import posixpath
import stat
import subprocess
import tarfile
from pathlib import Path

from workshop_local_juju.config import LocalJujuConfig, SyncTargetConfig
from workshop_local_juju.state import (
    LocalJujuError,
    check_controller,
    check_environment,
    run_cmd,
)

_EXCLUDED_DIRS = frozenset({".git", ".venv", "__pycache__"})
_EXCLUDED_SUFFIXES = (".pyc", ".pyo")


@functools.cache
def _load_extract_script() -> str:
    """Load the stdlib-only container extraction script from the package directory."""
    return Path(__file__).with_name("_extract_sync.py").read_text(encoding="utf-8")


def parse_app_units(raw_json: str, app_name: str) -> list[str]:
    """Return sorted unit names for app_name from ``juju status --format json`` output."""
    try:
        parsed = json.loads(raw_json)
    except ValueError as error:
        raise LocalJujuError("Cannot parse 'juju status --format json' output.") from error
    if not isinstance(parsed, dict):
        raise LocalJujuError("Unexpected 'juju status --format json' payload.")
    applications = parsed.get("applications")
    if not isinstance(applications, dict) or app_name not in applications:
        raise LocalJujuError(f"Application '{app_name}' not found in Juju model.")
    app_data = applications[app_name]
    units = app_data.get("units") if isinstance(app_data, dict) else None
    if not isinstance(units, dict) or not units:
        raise LocalJujuError(f"Application '{app_name}' has no running units.")
    return sorted(units)


def unit_to_pod(unit: str) -> str:
    """Convert a Juju K8s unit name (``app/0``) to its StatefulSet pod name (``app-0``)."""
    app, sep, number = unit.partition("/")
    if not sep or not app or not (number.isascii() and number.isdigit()):
        raise LocalJujuError(f"Unexpected Juju unit name: {unit!r}")
    return f"{app}-{number}"


def build_sync_tar(source_dir: Path) -> bytes:
    """Pack source_dir into an in-memory tar archive with normalized non-root-readable modes."""
    root = source_dir.resolve()
    if not root.is_dir():
        raise LocalJujuError(f"Sync source directory does not exist: {source_dir}")

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for current_root, dirnames, filenames in os.walk(root, followlinks=False):
            # Prune excluded directories in-place so large .git/.venv trees are never walked.
            dirnames[:] = sorted(name for name in dirnames if name not in _EXCLUDED_DIRS)
            current_path = Path(current_root)
            rel_dir = current_path.relative_to(root)

            for dirname in dirnames:
                _add_dir_entry(
                    archive, current_path / dirname, (rel_dir / dirname).as_posix(), root
                )

            for filename in sorted(filenames):
                if filename == ".git" or filename.endswith(_EXCLUDED_SUFFIXES):
                    continue
                _add_file_entry(
                    archive, current_path / filename, (rel_dir / filename).as_posix(), root
                )

    return buffer.getvalue()


def _add_dir_entry(archive: tarfile.TarFile, dir_path: Path, rel_path: str, root: Path) -> None:
    """Add a directory (or validated directory symlink) to the sync tar archive."""
    if dir_path.is_symlink():
        _add_validated_symlink(archive, dir_path, rel_path, root)
        return
    info = tarfile.TarInfo(name=rel_path)
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    archive.addfile(info)


def _add_file_entry(archive: tarfile.TarFile, file_path: Path, rel_path: str, root: Path) -> None:
    """Add a regular file (or validated symlink) with non-root-readable permissions."""
    if file_path.is_symlink():
        _add_validated_symlink(archive, file_path, rel_path, root)
        return
    file_stat = file_path.lstat()
    if not stat.S_ISREG(file_stat.st_mode):
        raise LocalJujuError(f"Unsupported non-regular file in sync source: {file_path}")
    info = tarfile.TarInfo(name=rel_path)
    info.size = file_stat.st_size
    info.mtime = int(file_stat.st_mtime)
    # Normalize modes so host umask (0o077 in cli.py) never makes files unreadable to _daemon_.
    info.mode = 0o755 if (file_stat.st_mode & stat.S_IXUSR) else 0o644
    with file_path.open("rb") as handle:
        archive.addfile(info, handle)


def _add_validated_symlink(
    archive: tarfile.TarFile, link_path: Path, rel_path: str, root: Path
) -> None:
    """Validate a symlink stays within root and add it to the archive.

    Rejects absolute links, lexical ``..`` escapes, and loops up front so container extraction with
    ``filter="data"`` cannot fail after clearing ``remote_dir``.
    """
    linkname = os.readlink(link_path)
    if os.path.isabs(linkname):
        raise LocalJujuError(f"Symlink must be relative within sync source: {link_path}")
    lexical_target = posixpath.normpath(posixpath.join(posixpath.dirname(rel_path), linkname))
    if lexical_target == ".." or lexical_target.startswith("../"):
        raise LocalJujuError(f"Symlink escapes sync source directory: {link_path}")
    try:
        resolved_target = link_path.resolve()
    except RuntimeError as error:
        raise LocalJujuError(f"Symlink loop in sync source: {link_path}") from error
    if not resolved_target.is_relative_to(root):
        raise LocalJujuError(f"Symlink escapes sync source directory: {link_path}")
    info = tarfile.TarInfo(name=rel_path)
    info.type = tarfile.SYMTYPE
    info.linkname = linkname
    archive.addfile(info)


def _select_target(config: LocalJujuConfig, target_name: str) -> SyncTargetConfig:
    """Look up a named [[sync]] target in config or raise LocalJujuError with available names."""
    for target in config.sync:
        if target.name == target_name:
            return target
    if not config.sync:
        raise LocalJujuError("No [[sync]] targets configured in local-juju.toml.")
    available = ", ".join(target.name for target in config.sync)
    raise LocalJujuError(f"Unknown sync target {target_name!r}; available: {available}")


def _replace_remote_dir_from_tar(
    *, model: str, pod: str, container: str, remote_dir: str, tar_bytes: bytes
) -> None:
    """Stream tar_bytes into a workload container and replace remote_dir contents in-place.

    Runs ``microk8s kubectl exec -i`` with stdin attached to the container's ``python3 -c``,
    passing ``_extract_sync.py`` as code and ``remote_dir`` as ``sys.argv[1]``.
    """
    cmd = [
        "microk8s",
        "kubectl",
        "-n",
        model,
        "exec",
        "-i",
        pod,
        "-c",
        container,
        "--",
        "python3",
        "-c",
        _load_extract_script(),
        remote_dir,
    ]
    try:
        result = subprocess.run(cmd, input=tar_bytes, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise LocalJujuError(f"Failed to sync files to {pod}: {error}") from error
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or b"").decode("utf-8", errors="replace").strip()
        suffix = f": {detail}" if detail else f" (exit {result.returncode})"
        raise LocalJujuError(f"Failed to sync files to {pod}{suffix}")


def _restart_pebble_service(*, model: str, pod: str, container: str, service: str) -> None:
    """Restart a Pebble service inside a workload container using Juju's injected Pebble binary."""
    run_cmd(
        [
            "microk8s",
            "kubectl",
            "-n",
            model,
            "exec",
            pod,
            "-c",
            container,
            "--",
            "/charm/bin/pebble",
            "restart",
            service,
        ]
    )


def run_sync(config: LocalJujuConfig, target_name: str, *, restart: bool = True) -> None:
    """Sync a configured [[sync]] target into its running K8s workload container(s)."""
    target = _select_target(config, target_name)
    project_root = config.root.resolve()
    source_dir = (project_root / target.source).resolve()
    if not source_dir.is_relative_to(project_root):
        raise LocalJujuError(f"Sync source escapes project root: {target.source}")

    tar_bytes = build_sync_tar(source_dir)

    check_environment(config)
    check_controller(config, claim=False)
    qualified_model = f"{config.juju.controller}:{target.model}"
    status_raw = run_cmd(
        ["juju", "status", "-m", qualified_model, target.app_name, "--format", "json"]
    ).stdout
    units = parse_app_units(status_raw, target.app_name)

    for unit in units:
        pod = unit_to_pod(unit)
        print(
            f"Syncing {target.source} -> {unit}:{target.remote_dir} (container {target.container})"
        )
        _replace_remote_dir_from_tar(
            model=target.model,
            pod=pod,
            container=target.container,
            remote_dir=target.remote_dir,
            tar_bytes=tar_bytes,
        )
        if restart and target.service:
            print(f"Restarting Pebble service '{target.service}' on {unit}")
            _restart_pebble_service(
                model=target.model,
                pod=pod,
                container=target.container,
                service=target.service,
            )
