import json
import subprocess
from pathlib import Path

import pytest

from workshop_local_juju.bootstrap import (
    _ensure_kubeconfig,
    check_memory,
    parse_meminfo_mb,
    validate_kubeconfig_json,
)
from workshop_local_juju.config import LocalJujuConfig
from workshop_local_juju.state import LocalJujuError


def test_memory_check_and_parsing(tmp_path: Path) -> None:
    """Total memory gates bootstrap and failures explain how to remedy the shortage."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 4194304 kB\nMemAvailable: 1048576 kB\n", encoding="utf-8")
    assert parse_meminfo_mb(meminfo.read_text(encoding="utf-8")) == (4096, 1024)
    check_memory(4096, meminfo_path=meminfo)
    with pytest.raises(LocalJujuError, match=r"4096 MiB.*below.*5000 MiB") as error:
        check_memory(5000, meminfo_path=meminfo)
    assert "resources.min_memory_mb" in str(error.value)
    check_memory(0, meminfo_path=tmp_path / "missing")


@pytest.mark.parametrize(
    ("cluster", "valid"),
    [
        ({"server": "https://10.0.0.1:16443", "certificate-authority-data": "Y2E="}, True),
        ({"server": "https://127.0.0.1:16443", "certificate-authority-data": "Y2E="}, False),
        ({"server": "http://10.0.0.1", "certificate-authority-data": "Y2E="}, False),
        ({"server": "https://10.0.0.1"}, False),
        ({"server": "https://10.0.0.1", "certificate-authority-data": "!bad"}, False),
    ],
)
def test_kubeconfig_endpoint_validation(cluster: dict[str, str], valid: bool) -> None:
    """Only a reachable-style HTTPS IPv4 endpoint with embedded base64 CA is accepted."""
    raw = json.dumps({"clusters": [{"cluster": cluster}]})
    if valid:
        assert validate_kubeconfig_json(raw) == (
            "https://10.0.0.1:16443",
            "10.0.0.1",
            16443,
            "Y2E=",
        )
    else:
        with pytest.raises(LocalJujuError, match="non-loopback"):
            validate_kubeconfig_json(raw)


def test_invalid_new_kubeconfig_is_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    config = LocalJujuConfig(project="demo", root=tmp_path)
    invalid = json.dumps(
        {
            "clusters": [
                {"cluster": {"server": "https://127.0.0.1", "certificate-authority-data": "Y2E="}}
            ]
        }
    )

    def run_cmd(args: list[str]) -> subprocess.CompletedProcess[str]:
        if args == ["sudo", "microk8s", "config"]:
            return subprocess.CompletedProcess(args, 0, stdout="kubeconfig")
        assert config.kubeconfig.is_file()
        return subprocess.CompletedProcess(args, 0, stdout=invalid)

    monkeypatch.setattr("workshop_local_juju.bootstrap.run_cmd", run_cmd)
    with pytest.raises(LocalJujuError, match="non-loopback"):
        _ensure_kubeconfig(config)
    assert not config.kubeconfig.exists()
