"""Exercise CLI workflows against isolated fake external commands."""

import io
import json
import os
import platform
import sys
from pathlib import Path

import pytest

from workshop_local_juju import cli

FAKE_CLI = r"""#!PYTHON
import json, os, sys
from pathlib import Path

path = Path(os.environ["FAKE_STATE"])
state = json.loads(path.read_text())
cmd = [Path(sys.argv[0]).name, *sys.argv[1:]]
if cmd[0] == "sudo":
    cmd = cmd[1:]
state["calls"].append(cmd)
out = ""
code = 0
if cmd[:2] == ["juju", "controllers"]:
    out = json.dumps({"controllers": {"jaas-local": {"uuid": "controller-uuid"}}})
elif cmd[0] == "juju":
    pass
elif cmd[0] == "terraform":
    if cmd[2:4] == ["workspace", "show"]:
        out = "default"
    elif cmd[2] == "output":
        outputs = {"vm_ip": "10.0.0.2", "haproxy_ip": "10.0.0.3", "ports": "80,443",
                   "hostnames": ["app.example.com"],
                   "ca_certificate": "-----BEGIN CERTIFICATE-----\nYQ==\n-----END CERTIFICATE-----"}
        out = json.dumps({k: {"value": v} for k, v in outputs.items()})
    elif cmd[2] == "plan":
        for arg in cmd:
            if arg.startswith("-out="):
                Path(arg[5:]).write_text("saved plan")
    elif cmd[2] == "apply":
        state["applied_contents"] = Path(cmd[-1]).read_text()
elif cmd[0] == "skopeo":
    if cmd[1] == "copy":
        state["pushed"] = True
    elif cmd[-1].startswith("oci-archive:"):
        out = "sha256:same" if "same.rock" in cmd[-1] else "sha256:changed"
    elif "/same:" in cmd[-1]:
        out = "sha256:same"
    elif state.get("pushed"):
        out = "sha256:changed"
    else:
        code = 1
elif cmd[:4] == ["ip", "-j", "-4", "address"]:
    out = json.dumps([{"ifname": "eth0", "addr_info": [{"local": "10.0.0.2"}]}])
elif cmd[0] == "ip":
    pass
elif cmd[:4] == ["nft", "-j", "list", "tables"]:
    table = state.get("table")
    out = json.dumps({"nftables": [] if table is None else [
        {"table": {"family": "ip", "name": "demo_local_access", "comment": table}}]})
elif cmd[:4] == ["nft", "-j", "list", "table"]:
    out = json.dumps({"nftables": [{"table": {"family": "ip", "name": "demo_local_access",
                                              "comment": state["table"]}}]})
elif cmd == ["nft", "-f", "-"]:
    state["rules"] = sys.stdin.read()
else:
    print(f"unexpected command: {cmd}", file=sys.stderr)
    code = 1
path.write_text(json.dumps(state))
print(out)
sys.exit(code)
"""


class Workflow:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.state = tmp_path / "fake-state.json"
        self.state.write_text(json.dumps({"calls": []}))
        self.config = tmp_path / "local-juju.toml"
        self.config.write_text(
            'project = "demo"\n[juju]\nstatus_models = ["app", "monitoring"]\n'
            "[hooks]\npost_status = \"printf '%s %s' "
            '$WORKSHOP_LOCAL_JUJU_CONTROLLER $WORKSHOP_LOCAL_JUJU_PROJECT > hook-result"\n'
            '[[artifacts]]\nname = "same"\nrock = "same.rock"\n'
            '[[artifacts]]\nname = "changed"\nrock = "changed.rock"\n'
        )
        (tmp_path / "same.rock").write_text("same")
        (tmp_path / "changed.rock").write_text("changed")
        self.state_dir = tmp_path / ".local/state/demo-juju"
        self.state_dir.mkdir(parents=True)
        (self.state_dir / "controller").write_text("controller-uuid\n")
        (self.state_dir / "terraform-owner").write_text("unclaimed\n")
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        script = fake_bin / "fake"
        script.write_text(FAKE_CLI.replace("#!PYTHON", f"#!{sys.executable}"))
        script.chmod(0o755)
        for name in ("juju", "terraform", "skopeo", "ip", "nft", "sudo"):
            (fake_bin / name).symlink_to(script)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")
        monkeypatch.setenv("FAKE_STATE", str(self.state))
        monkeypatch.setattr(platform, "machine", lambda: "x86_64")
        for key in os.environ:
            if key.startswith(("TF_", "JUJU_", "WORKSHOP_LOCAL_JUJU_")):
                monkeypatch.delenv(key, raising=False)

    def read(self) -> dict:
        return json.loads(self.state.read_text())

    def update(self, **values: object) -> None:
        self.state.write_text(json.dumps(self.read() | values))

    def run(self, command: str) -> int:
        return cli.main([command, "--config", str(self.config)])

    def claim(self) -> None:
        (self.state_dir / "terraform-owner").write_text("controller-uuid\n")


@pytest.fixture
def workflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Workflow:
    return Workflow(tmp_path, monkeypatch)


def test_plan_claims_unclaimed_controller_without_skopeo(workflow: Workflow) -> None:
    """Planning claims a fresh controller without publishing rocks."""
    assert workflow.run("plan") == 0
    assert (workflow.state_dir / "terraform-owner").read_text().strip() == "controller-uuid"
    assert not any(c[0] == "skopeo" for c in workflow.read()["calls"])


def test_plan_refuses_leftover_tfstate_on_unclaimed_controller(workflow: Workflow) -> None:
    """A new controller cannot claim leftover Terraform state."""
    (workflow.root / "terraform.tfstate").write_text("existing")
    assert workflow.run("plan") == 1
    assert (workflow.state_dir / "terraform-owner").read_text().strip() == "unclaimed"
    assert (workflow.root / "terraform.tfstate").read_text() == "existing"


def test_deploy_cancel_deletes_saved_plan(
    workflow: Workflow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Canceling deployment removes the saved plan and performs no upload or apply."""
    monkeypatch.setattr(sys, "stdin", io.StringIO("no\n"))
    assert workflow.run("deploy") == 1
    calls = workflow.read()["calls"]
    assert not any(c[0] == "skopeo" or c[0] == "terraform" and c[2] == "apply" for c in calls)
    assert not list(workflow.state_dir.glob("terraform-plan.*"))


def test_deploy_confirms_pushes_changed_rock_and_applies_saved_plan(
    workflow: Workflow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Confirmation publishes only changed rocks and applies exactly the saved plan."""
    monkeypatch.setattr(sys, "stdin", io.StringIO("yes\n"))
    assert workflow.run("deploy") == 0
    state = workflow.read()
    calls = state["calls"]
    copies = [c for c in calls if c[:2] == ["skopeo", "copy"]]
    assert len(copies) == 1 and copies[0][-2] == f"oci-archive:{workflow.root / 'changed.rock'}"
    plan = next(c for c in calls if c[0] == "terraform" and c[2] == "plan")
    apply = next(c for c in calls if c[0] == "terraform" and c[2] == "apply")
    assert apply[-1] == next(arg[5:] for arg in plan if arg.startswith("-out="))
    assert state["applied_contents"] == "saved plan"
    assert not list(workflow.state_dir.glob("terraform-plan.*"))


def test_status_runs_models_and_post_status_hook(
    workflow: Workflow, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Status runs configured models and hook, but rejects controller overrides."""
    workflow.claim()
    assert workflow.run("status") == 0
    calls = workflow.read()["calls"]
    assert ["juju", "models", "-c", "jaas-local"] in calls
    for model in ("app", "monitoring"):
        assert ["juju", "status", "-m", f"jaas-local:{model}"] in calls
    assert (workflow.root / "hook-result").read_text() == "jaas-local demo"
    monkeypatch.setenv("JUJU_CONTROLLER_ADDRESSES", "foreign:17070")
    assert workflow.run("status") == 1
    assert "JUJU_CONTROLLER_ADDRESSES" in capsys.readouterr().err
    assert workflow.read()["calls"] == calls
    monkeypatch.delenv("JUJU_CONTROLLER_ADDRESSES")
    workflow.config.write_text('project = "demo"\n[hooks]\npost_status = "exit 7"\n')
    assert workflow.run("status") == 1
    assert "exit 7" in capsys.readouterr().err


@pytest.mark.parametrize("table", [None, "demo local juju access", "foreign owner"])
def test_access_applies_owned_nftables_and_refuses_unowned(
    workflow: Workflow, monkeypatch: pytest.MonkeyPatch, table: str | None
) -> None:
    """Access creates or replaces only its own nftables table."""
    workflow.claim()
    (workflow.root / "terraform.tfstate").write_text("{}")
    workflow.update(table=table)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    original_read_text = Path.read_text

    def read_text(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if str(path) == "/proc/sys/net/ipv4/ip_forward":
            return "1"
        return original_read_text(path, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert workflow.run("access") == (1 if table == "foreign owner" else 0)
    state = workflow.read()
    if table == "foreign owner":
        assert ["nft", "-f", "-"] not in state["calls"]
    else:
        assert ["nft", "-f", "-"] in state["calls"]
        assert 'comment "demo local juju access"' in state["rules"]
        assert ("delete table ip demo_local_access" in state["rules"]) == (table is not None)
