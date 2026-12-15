"""Sync local source directories into running K8s workload containers without rebuilding rocks.

Streams an in-memory tar archive over ``microk8s kubectl exec -i`` stdin to the container's
``python3`` instead of using ``juju scp`` or ``juju ssh``:
- ``juju`` is a strict snap and cannot read project files outside ``$HOME`` (e.g. ``/project``).
- ``juju ssh --container`` wraps commands in ``sh -c``, which fails on ``base: bare`` rocks that
  omit ``/bin/sh``.
- ``base: bare`` Python rocks include ``python3`` but typically omit ``tar`` and ``rsync``.
"""

from __future__ import annotations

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

# Clear contents of remote_dir in-place rather than replacing the directory itself so Kubernetes
# volume mountpoints stay intact and existing non-root Pebble service ownership is preserved.
_EXTRACT_SCRIPT = """
import os, shutil, sys, tarfile
dest = sys.argv[1]
uid = gid = 0
if os.path.exists(dest):
    st = os.stat(dest)
    uid, gid = st.st_uid, st.st_gid
    for entry in os.scandir(dest):
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path)
        else:
            os.unlink(entry.path)
else:
    os.makedirs(dest, mode=0o755, exist_ok=True)
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
    archive.extractall(dest, filter="data")
if uid or gid:
    for root, dirs, files in os.walk(dest):
        for name in (*dirs, *files):
            try:
                os.lchown(os.path.join(root, name), uid, gid)
            except PermissionError:
                pass
""".strip()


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
    app, sep, number = unit.rpartition("/")
    if not sep or not app or not number.isdigit():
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
            dirnames[:] = sorted(name for name in dirnames if name not in _EXCLUDED_DIRS)
            current_path = Path(current_root)
            rel_dir = current_path.relative_to(root)

            for dirname in dirnames:
                dir_path = current_path / dirname
                rel_path = (rel_dir / dirname).as_posix()
                if dir_path.is_symlink():
                    _add_validated_symlink(archive, dir_path, rel_path, root)
                    continue
                info = tarfile.TarInfo(name=rel_path)
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                archive.addfile(info)

            for filename in sorted(filenames):
                if filename == ".git" or filename.endswith(_EXCLUDED_SUFFIXES):
                    continue
                file_path = current_path / filename
                rel_path = (rel_dir / filename).as_posix()
                if file_path.is_symlink():
                    _add_validated_symlink(archive, file_path, rel_path, root)
                    continue
                file_stat = file_path.lstat()
                if not stat.S_ISREG(file_stat.st_mode):
                    raise LocalJujuError(
                        f"Unsupported non-regular file in sync source: {file_path}"
                    )
                info = tarfile.TarInfo(name=rel_path)
                info.size = file_stat.st_size
                info.mtime = int(file_stat.st_mtime)
                info.mode = 0o755 if (file_stat.st_mode & stat.S_IXUSR) else 0o644
                with file_path.open("rb") as handle:
                    archive.addfile(info, handle)

    return buffer.getvalue()


def _add_validated_symlink(
    archive: tarfile.TarFile, link_path: Path, rel_path: str, root: Path
) -> None:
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
    for target in config.sync:
        if target.name == target_name:
            return target
    if not config.sync:
        raise LocalJujuError("No [[sync]] targets configured in local-juju.toml.")
    available = ", ".join(target.name for target in config.sync)
    raise LocalJujuError(f"Unknown sync target {target_name!r}; available: {available}")


def _extract_in_container(
    *, model: str, pod: str, container: str, remote_dir: str, tar_bytes: bytes
) -> None:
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
        _EXTRACT_SCRIPT,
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
        _extract_in_container(
            model=target.model,
            pod=pod,
            container=target.container,
            remote_dir=target.remote_dir,
            tar_bytes=tar_bytes,
        )
        if restart and target.service:
            print(f"Restarting Pebble service '{target.service}' on {unit}")
            run_cmd(
                [
                    "microk8s",
                    "kubectl",
                    "-n",
                    target.model,
                    "exec",
                    pod,
                    "-c",
                    target.container,
                    "--",
                    "/charm/bin/pebble",
                    "restart",
                    target.service,
                ]
            )
