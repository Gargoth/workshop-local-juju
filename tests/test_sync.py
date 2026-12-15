import io
import json
import os
import stat
import subprocess
import sys
import tarfile
from dataclasses import replace
from pathlib import Path

import pytest

from workshop_local_juju.config import LocalJujuConfig, load_config
from workshop_local_juju.state import LocalJujuError
from workshop_local_juju.sync import (
    _load_extract_script,
    build_sync_tar,
    parse_app_units,
    run_sync,
    unit_to_pod,
)


def test_parse_app_units_sorts_names() -> None:
    raw = json.dumps({"applications": {"app": {"units": {"app/2": {}, "app/0": {}}}}})
    assert parse_app_units(raw, "app") == ["app/0", "app/2"]


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ('{"applications": {}}', "not found"),
        ('{"applications": {"app": {"units": null}}}', "no running units"),
        ('{"applications": {"app": {"units": {}}}}', "no running units"),
        ("not json", "Cannot parse"),
    ],
)
def test_parse_app_units_rejects_missing_or_invalid_data(raw: str, message: str) -> None:
    with pytest.raises(LocalJujuError, match=message):
        parse_app_units(raw, "app")


def test_unit_to_pod() -> None:
    assert unit_to_pod("app/0") == "app-0"


@pytest.mark.parametrize("unit", ["app", "/0", "app/", "app/x", "a/b/0", "app/²"])
def test_unit_to_pod_rejects_malformed_names(unit: str) -> None:
    with pytest.raises(LocalJujuError, match="Unexpected Juju unit name"):
        unit_to_pod(unit)


def test_build_sync_tar_filters_files_and_normalizes_modes(tmp_path: Path) -> None:
    for dirname in (".git", ".venv", "__pycache__"):
        (tmp_path / dirname).mkdir()
        (tmp_path / dirname / "excluded").write_text("no", encoding="utf-8")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "module.py").write_text("code", encoding="utf-8")
    (nested / "module.pyc").write_text("cache", encoding="utf-8")
    (nested / ".git").write_text("gitdir: elsewhere", encoding="utf-8")
    (tmp_path / "run").write_text("run", encoding="utf-8")
    (tmp_path / "run").chmod(0o755)
    (tmp_path / "private").write_text("readable", encoding="utf-8")
    (tmp_path / "private").chmod(0o600)
    (tmp_path / "link").symlink_to("nested/module.py")
    (tmp_path / "dirlink").symlink_to("nested", target_is_directory=True)

    with tarfile.open(fileobj=io.BytesIO(build_sync_tar(tmp_path))) as archive:
        assert set(archive.getnames()) == {
            "nested",
            "nested/module.py",
            "link",
            "dirlink",
            "private",
            "run",
        }
        nested_file = archive.extractfile("nested/module.py")
        assert nested_file is not None
        assert nested_file.read() == b"code"
        assert archive.getmember("run").mode == 0o755
        assert archive.getmember("private").mode == 0o644
        assert archive.getmember("link").issym()
        assert archive.getmember("link").linkname == "nested/module.py"
        assert archive.getmember("dirlink").issym()
        assert archive.getmember("dirlink").linkname == "nested"


@pytest.mark.parametrize("target", ["../outside", "../source/nested.py", "/abs/path"])
def test_build_sync_tar_rejects_unsafe_symlinks(tmp_path: Path, target: str) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "nested.py").write_text("ok", encoding="utf-8")
    link_target = str(source / "nested.py") if target == "/abs/path" else target
    (source / "link").symlink_to(link_target)
    with pytest.raises(LocalJujuError, match="Symlink"):
        build_sync_tar(source)


def test_build_sync_tar_rejects_symlink_loop(tmp_path: Path) -> None:
    (tmp_path / "a").symlink_to("b")
    (tmp_path / "b").symlink_to("a")
    with pytest.raises(LocalJujuError, match="Symlink loop"):
        build_sync_tar(tmp_path)


def test_extract_script_replaces_contents_without_replacing_directory(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_text("new", encoding="utf-8")
    (source / "file").chmod(0o600)
    dest = tmp_path / "dest"
    (dest / "stale-dir").mkdir(parents=True)
    (dest / "stale-dir" / "file").write_text("old", encoding="utf-8")
    (dest / "stale-file").write_text("old", encoding="utf-8")
    inode = dest.stat().st_ino

    result = subprocess.run(
        [sys.executable, "-c", _load_extract_script(), str(dest)],
        input=build_sync_tar(source),
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr.decode()
    assert dest.stat().st_ino == inode
    assert {item.name for item in dest.iterdir()} == {"file"}
    assert (dest / "file").read_text(encoding="utf-8") == "new"
    assert stat.S_IMODE((dest / "file").stat().st_mode) & 0o044 == 0o044


def test_extract_script_rejects_escaping_tar_member(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo("../escape")
        info.size = 3
        archive.addfile(info, io.BytesIO(b"bad"))
    result = subprocess.run(
        [sys.executable, "-c", _load_extract_script(), str(tmp_path / "dest")],
        input=buffer.getvalue(),
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert not (tmp_path / "escape").exists()


def make_sync_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalJujuConfig:
    for key in list(os.environ):
        if key.startswith(("TF_", "JUJU_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("JUJU_CONTROLLER", "original")
    config_path = tmp_path / "local-juju.toml"
    config_path.write_text(
        'project = "demo"\n[[sync]]\nname = "web"\nmodel = "dev"\n'
        'app = "app"\ncontainer = "workload"\nsource = "src"\n'
        'remote_dir = "/app/pkg"\nservice = "server"\n',
        encoding="utf-8",
    )
    config = load_config(config_path)
    config.state_dir.mkdir(parents=True)
    (config.state_dir / "controller").write_text("uuid-1", encoding="utf-8")
    (config.state_dir / "terraform-owner").write_text("uuid-1", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "module.py").write_text("new code", encoding="utf-8")

    juju = tmp_path / "juju"
    juju.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if sys.argv[1] == 'controllers':\n"
        "    print(json.dumps({'controllers': {'jaas-local': {'uuid': 'uuid-1'}}}))\n"
        "elif sys.argv[1] == 'status':\n"
        "    print(json.dumps({'applications': {'app': {'units': {'app/1': {}, 'app/0': {}}}}}))\n"
        "else:\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    juju.chmod(0o755)
    microk8s = tmp_path / "microk8s"
    microk8s.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, subprocess, sys\n"
        "args = sys.argv[1:]\n"
        "if os.environ.get('SYNC_FAIL'):\n"
        "    print('container unavailable', file=sys.stderr)\n"
        "    sys.exit(7)\n"
        "pod = args[args.index('exec') + (2 if '-i' in args else 1)]\n"
        "command = args[args.index('--') + 1:]\n"
        "if command[0] == 'python3':\n"
        "    dest = pathlib.Path(os.environ['HOME'], pod)\n"
        "    sys.exit(subprocess.run([sys.executable, '-c', command[2], str(dest)], "
        "input=sys.stdin.buffer.read()).returncode)\n"
        "if command == ['/charm/bin/pebble', 'restart', 'server']:\n"
        "    with pathlib.Path(os.environ['HOME'], 'restarts').open('a') as log:\n"
        "        log.write(pod + '\\n')\n"
        "else:\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    microk8s.chmod(0o755)
    return config


def test_sync_streams_to_each_unit_and_no_restart_skips_pebble(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange
    config = make_sync_environment(tmp_path, monkeypatch)
    for pod in ("app-0", "app-1"):
        (tmp_path / pod).mkdir()
        (tmp_path / pod / "stale").write_text("old", encoding="utf-8")

    # Act: sync with the default restart behavior.
    run_sync(config, "web")
    # Assert
    for pod in ("app-0", "app-1"):
        assert (tmp_path / pod / "module.py").read_text(encoding="utf-8") == "new code"
        assert not (tmp_path / pod / "stale").exists()
    assert (tmp_path / "restarts").read_text(encoding="utf-8").splitlines() == ["app-0", "app-1"]

    # Arrange
    (tmp_path / "src" / "module.py").write_text("updated", encoding="utf-8")
    # Act: sync via the CLI without restarting.
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "workshop_local_juju.cli",
            "sync",
            "--config",
            str(tmp_path / "local-juju.toml"),
            "web",
            "--no-restart",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    # Assert
    assert result.returncode == 0, result.stderr
    for pod in ("app-0", "app-1"):
        assert (tmp_path / pod / "module.py").read_text(encoding="utf-8") == "updated"
    assert (tmp_path / "restarts").read_text(encoding="utf-8").splitlines() == ["app-0", "app-1"]


def test_sync_rejects_unknown_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = make_sync_environment(tmp_path, monkeypatch)
    with pytest.raises(LocalJujuError, match="Unknown sync target"):
        run_sync(config, "missing")


def test_sync_without_service_skips_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_sync_environment(tmp_path, monkeypatch)
    config = replace(config, sync=(replace(config.sync[0], service=None),))
    run_sync(config, "web")
    for pod in ("app-0", "app-1"):
        assert (tmp_path / pod / "module.py").read_text(encoding="utf-8") == "new code"
    assert not (tmp_path / "restarts").exists()


def test_sync_surfaces_microk8s_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = make_sync_environment(tmp_path, monkeypatch)
    monkeypatch.setenv("SYNC_FAIL", "1")
    with pytest.raises(
        LocalJujuError, match="Failed to sync files to app-0: container unavailable"
    ):
        run_sync(config, "web")
