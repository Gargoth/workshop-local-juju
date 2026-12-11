"""Exercise bootstrap through the CLI against an isolated fake guest."""

import hashlib
import io
import json
import os
import sys
from pathlib import Path

import pytest

from workshop_local_juju import bootstrap, cli
from workshop_local_juju.config import DEFAULT_ADDONS

MANIFEST = b"kind: List\nitems: []\n"

FAKE_CLI = r"""#!PYTHON
import json, os, re, sys
from pathlib import Path

path = Path(os.environ["FAKE_STATE"])
state = json.loads(path.read_text())
cmd = [Path(sys.argv[0]).name, *sys.argv[1:]]
if cmd[0] == "sudo":
    cmd = cmd[1:]
state["calls"].append(cmd)
out = ""
code = 0
if cmd == ["id", "-un"]:
    out = "workshop"
elif cmd == ["id", "-nG"]:
    out = "workshop lxd"
elif cmd[0] == "systemd-detect-virt" or cmd[:2] == ["lxd", "waitready"]:
    pass
elif cmd == ["lxc", "network", "show", "lxdbr0"]:
    code = 0 if state.get("bridge") else 1
elif cmd[:3] in (["lxc", "storage", "list"], ["lxc", "network", "list"]):
    out = "[]"
elif cmd[:2] == ["lxc", "list"]:
    out = json.dumps([{"name": "foreign"}] if state.get("foreign") == "lxd_instance" else [])
elif cmd == ["lxd", "init", "--preseed"]:
    preseed = sys.stdin.read()
    address = re.search(r'ipv4.address: "([^"]+)"', preseed).group(1)
    dhcp = re.search(r'ipv4.dhcp.ranges: "([^"]+)"', preseed).group(1)
    owner = re.search(r'user.demo-owner: "([^"]+)"', preseed).group(1)
    state["bridge"] = {"name": "lxdbr0", "type": "bridge", "managed": True,
        "config": {"ipv4.address": address, "ipv4.nat": "true", "ipv4.dhcp": "true",
                   "ipv4.dhcp.ranges": dhcp, "ipv6.address": "none", "user.demo-owner": owner}}
elif cmd == ["lxc", "query", "/1.0/networks/lxdbr0"]:
    out = json.dumps(state["bridge"])
elif cmd[:3] == ["lxc", "config", "set"]:
    pass
elif cmd[0] == "ip":
    out = "[]"
elif cmd[0] == "cat":
    out = "--service-cluster-ip-range=10.152.183.0/24"
elif cmd[:3] == ["microk8s", "status", "--addon"]:
    if state.get("failures", 0):
        state["failures"] -= 1
        code = 1
    else:
        out = "enabled" if cmd[3] == "dns" or cmd[3] in state["addons"] else "disabled"
elif cmd[:2] == ["microk8s", "enable"]:
    state["addons"].append(cmd[2])
elif cmd[:2] == ["microk8s", "status"]:
    pass
elif cmd == ["microk8s", "config"]:
    out = "kubeconfig"
elif cmd[:2] == ["microk8s", "kubectl"]:
    if "ippools.crd.projectcalico.org" in cmd:
        out = json.dumps({"items": [{"spec": {"cidr": "10.1.0.0/16"}}]})
    elif "view" in cmd:
        out = json.dumps({"clusters": [{"cluster": {"server": "https://10.0.0.2:16443",
                                                   "certificate-authority-data": "Y2E="}}]})
    elif any(x.startswith(("ipaddresspool/", "l2advertisement/")) for x in cmd):
        if state.get("foreign") == "foreign_metallb":
            out = json.dumps({"metadata": {"annotations": {"local-juju/owner": "foreign"}}})
        elif state.get("metallb"):
            out = json.dumps({"metadata": {"annotations": {
                "local-juju/owner": state["bridge"]["config"]["user.demo-owner"]}}})
    elif "apply" in cmd and "-" in cmd:
        state["metallb"] = json.loads(sys.stdin.read())
elif cmd[:2] == ["juju", "controllers"]:
    present = state.get("controller") or state.get("foreign") == "foreign_controller"
    controllers = {"jaas-local": {"uuid": "controller-uuid"}} if present else {}
    out = json.dumps({"controllers": controllers})
elif cmd[:2] == ["juju", "bootstrap"]:
    state["controller"] = True
elif cmd[:2] == ["juju", "status"] and "--format=json" in cmd:
    out = json.dumps({"machines": {"0": {"instance-id": "juju-machine-0"}}})
elif cmd[:2] == ["juju", "clouds"]:
    target = "client" if "--client" in cmd else "controller"
    out = json.dumps({"mk8s": {}} if target in state["clouds"] else {})
elif cmd[:2] == ["juju", "add-k8s"]:
    state["clouds"].append("client" if "--client" in cmd else "controller")
elif cmd[:2] == ["juju", "show-cloud"]:
    out = json.dumps([{"endpoint": "https://10.0.0.2:16443", "regions": {"localhost": {}}}])
elif cmd[:2] == ["juju", "credentials"]:
    out = json.dumps({"controller-credentials": {"mk8s": {"cloud-credentials": {"mk8s": {}}}}})
elif cmd[:2] in (["juju", "switch"], ["juju", "status"], ["juju", "ssh"]):
    pass
else:
    print(f"unexpected command: {cmd}", file=sys.stderr)
    code = 1
path.write_text(json.dumps(state))
print(out)
sys.exit(code)
"""


class FakeGuest:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.state = tmp_path / "fake-state.json"
        self.state.write_text(json.dumps({"calls": [], "addons": [], "clouds": []}))
        self.config = tmp_path / "local-juju.toml"
        self.config.write_text(
            'project = "demo"\n[resources]\nmin_memory_mb = 1\n'
            'controller_constraints = "mem=1024M"\ncontroller_memory_limit = "2GiB"\n'
            f'[metallb]\nsha256 = "{hashlib.sha256(MANIFEST).hexdigest()}"\n'
        )
        self.state_dir = tmp_path / ".local/state/demo-juju"
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        script = fake_bin / "fake"
        script.write_text(FAKE_CLI.replace("#!PYTHON", f"#!{sys.executable}"))
        script.chmod(0o755)
        for name in ("id", "systemd-detect-virt", "sudo", "juju", "ip"):
            (fake_bin / name).symlink_to(script)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")
        monkeypatch.setenv("FAKE_STATE", str(self.state))
        monkeypatch.setattr(bootstrap.time, "sleep", lambda _: None)
        monkeypatch.setattr(
            bootstrap.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(MANIFEST)
        )

    def read(self) -> dict:
        return json.loads(self.state.read_text())

    def update(self, **values: object) -> None:
        self.state.write_text(json.dumps(self.read() | values))

    def run(self) -> int:
        return cli.main(["bootstrap", "--config", str(self.config)])


@pytest.fixture
def guest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGuest:
    return FakeGuest(tmp_path, monkeypatch)


def test_fresh_bootstrap_and_idempotent_rerun(guest: FakeGuest) -> None:
    """A fresh guest is initialized once and subsequent runs preserve ownership."""
    assert guest.run() == guest.run() == 0
    state = guest.read()
    calls = state["calls"]
    assert calls.count(["lxd", "init", "--preseed"]) == 1
    assert (
        calls.count(
            ["juju", "bootstrap", "localhost", "jaas-local", "--bootstrap-constraints", "mem=1024M"]
        )
        == 1
    )
    assert ["lxc", "config", "set", "juju-machine-0", "limits.memory", "2GiB"] in calls
    assert [c[2] for c in calls if c[:2] == ["microk8s", "enable"]] == list(DEFAULT_ADDONS)
    assert (guest.state_dir / "controller").read_text().strip() == "controller-uuid"
    assert (guest.state_dir / "terraform-owner").read_text().strip() == "unclaimed"
    assert calls.count(["juju", "switch", "jaas-local:controller"]) == 2
    assert state["clouds"] == ["client", "controller"]


def test_bootstrap_retries_transient_addon_status_failures(guest: FakeGuest) -> None:
    """Transient addon status failures do not abort bootstrap."""
    guest.update(failures=3)
    assert guest.run() == 0
    assert guest.read()["calls"].count(["microk8s", "status", "--addon", "dns"]) == 4


@pytest.mark.parametrize("foreign", ["lxd_instance", "foreign_controller", "foreign_metallb"])
def test_bootstrap_refuses_foreign_state(
    guest: FakeGuest, foreign: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bootstrap refuses existing resources it cannot prove it owns."""
    guest.update(foreign=foreign)
    assert guest.run() == 1
    assert "refusing" in capsys.readouterr().err
    state = guest.read()
    if foreign == "lxd_instance":
        assert ["lxd", "init", "--preseed"] not in state["calls"]
    elif foreign == "foreign_controller":
        assert not (guest.state_dir / "controller").exists()
        assert not any(c[:2] == ["juju", "bootstrap"] for c in state["calls"])
    else:
        assert not state.get("metallb")


def test_check_memory_rejects_insufficient_guest(tmp_path: Path) -> None:
    """The minimum memory check uses total guest memory, not available memory."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 1048576 kB\nMemAvailable: 524288 kB\n")
    bootstrap.check_memory(1024, meminfo_path=meminfo)
    with pytest.raises(bootstrap.LocalJujuError, match="below the configured minimum"):
        bootstrap.check_memory(1025, meminfo_path=meminfo)
