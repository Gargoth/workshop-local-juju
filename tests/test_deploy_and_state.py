import hashlib
import os
from pathlib import Path

import pytest

from workshop_local_juju.config import ArtifactConfig, LocalJujuConfig, TerraformConfig
from workshop_local_juju.deploy import resolve_artifacts
from workshop_local_juju.state import (
    LocalJujuError,
    StateLock,
    check_controller,
    check_environment,
    parse_json,
)


def test_parse_json_rejects_malformed_output() -> None:
    with pytest.raises(LocalJujuError, match="test"):
        parse_json("{not-json", context="test")


def test_resolve_artifacts_relative_to_custom_terraform_dir(tmp_path: Path) -> None:
    """Rock tags use file content and charm paths are relative to the configured directory."""
    (tmp_path / "app.charm").write_bytes(b"charm")
    (tmp_path / "app.rock").write_bytes(b"rock")
    config = LocalJujuConfig(
        project="demo",
        root=tmp_path,
        terraform=TerraformConfig(dir="infra/tf"),
        artifacts=(
            ArtifactConfig(name="app", rock="*.rock", charm="app.charm"),
            ArtifactConfig(name="charm", charm="app.charm"),
            ArtifactConfig(name="rock", rock="app.rock"),
        ),
    )
    app, charm, rock = resolve_artifacts(config)
    assert app.rock_path == tmp_path / "app.rock"
    assert app.image_ref == f"localhost:32000/app:sha256-{hashlib.sha256(b'rock').hexdigest()}"
    assert app.charm_rel_path == "../../app.charm"
    assert charm.charm_rel_path == "../../app.charm" and charm.image_ref is None
    assert rock.rock_path == tmp_path / "app.rock" and rock.charm_rel_path is None


@pytest.mark.parametrize("count", [0, 2])
def test_rock_glob_requires_one_file(tmp_path: Path, count: int) -> None:
    """Missing and ambiguous rock globs fail rather than picking an arbitrary artifact."""
    for index in range(count):
        (tmp_path / f"app-{index}.rock").touch()
    config = LocalJujuConfig(
        project="demo", root=tmp_path, artifacts=(ArtifactConfig(name="app", rock="*.rock"),)
    )
    with pytest.raises(LocalJujuError, match="No rock" if count == 0 else "Multiple rock"):
        resolve_artifacts(config)


def test_rock_glob_latest_picks_newest_file(tmp_path: Path) -> None:
    """select='latest' resolves the most recently modified rock when older versions remain."""
    old = tmp_path / "app_0.1_amd64.rock"
    new = tmp_path / "app_0.2_amd64.rock"
    old.write_bytes(b"v1")
    new.write_bytes(b"v2")
    os.utime(old, (1000, 1000))
    os.utime(new, (2000, 2000))
    config = LocalJujuConfig(
        project="demo",
        root=tmp_path,
        artifacts=(ArtifactConfig(name="app", rock="app_*_amd64.rock", select="latest"),),
    )
    (resolved,) = resolve_artifacts(config)
    assert resolved.rock_path == new


@pytest.mark.parametrize(
    "variable",
    [
        "TF_CLI_ARGS",
        "TF_CLI_ARGS_plan",
        "TF_DATA_DIR",
        "JUJU_CONTROLLER_ADDRESSES",
        "TF_VAR_custom_paths",
    ],
)
def test_environment_rejects_state_and_controller_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    """Inherited variables cannot redirect Terraform state or controller access."""
    monkeypatch.setenv(variable, "unexpected")
    config = LocalJujuConfig(
        project="demo", root=tmp_path, terraform=TerraformConfig(charm_paths_var="custom_paths")
    )
    with pytest.raises(LocalJujuError, match=variable):
        check_environment(config)


@pytest.fixture
def controller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalJujuConfig:
    monkeypatch.setenv("HOME", str(tmp_path))
    config = LocalJujuConfig(project="demo", root=tmp_path)
    config.state_dir.mkdir(parents=True)
    (config.state_dir / "controller").write_text("uuid-1\n", encoding="utf-8")
    (config.state_dir / "terraform-owner").write_text("unclaimed\n", encoding="utf-8")
    monkeypatch.setattr("workshop_local_juju.state.live_controller_uuid", lambda _: "uuid-1")
    return config


@pytest.mark.parametrize("filename", ["terraform.tfstate", "terraform.tfstate.backup"])
def test_fresh_controller_rejects_leftover_state(
    controller: LocalJujuConfig, filename: str
) -> None:
    """An unclaimed controller cannot take over an older Terraform state file."""
    (controller.terraform_dir / filename).touch()
    with pytest.raises(LocalJujuError, match="leftover Terraform state"):
        check_controller(controller, claim=True)
    assert (controller.state_dir / "terraform-owner").read_text(encoding="utf-8") == "unclaimed\n"


def test_claim_controller_writes_private_record(controller: LocalJujuConfig) -> None:
    """Claiming records the live controller UUID in a private, fully replaced file."""
    record = controller.state_dir / "terraform-owner"
    with pytest.raises(LocalJujuError, match="not been claimed"):
        check_controller(controller)
    original_inode = record.stat().st_ino
    assert check_controller(controller, claim=True) == "uuid-1"
    assert record.read_text(encoding="utf-8") == "uuid-1\n"
    assert record.stat().st_ino != original_inode
    assert record.stat().st_mode & 0o777 == 0o600
    assert list(controller.state_dir.glob("terraform-owner.*")) == []


@pytest.mark.parametrize("filename", ["controller", "terraform-owner"])
def test_controller_rejects_uuid_mismatch(controller: LocalJujuConfig, filename: str) -> None:
    """Both bootstrap and Terraform ownership must match the live UUID."""
    (controller.state_dir / "terraform-owner").write_text("uuid-1\n", encoding="utf-8")
    (controller.state_dir / filename).write_text("different\n", encoding="utf-8")
    with pytest.raises(LocalJujuError, match="differs|different controller"):
        check_controller(controller, claim=True)


def test_rock_glob_handles_recursive_bracket_root_and_parent_matches(tmp_path: Path) -> None:
    """Globs recurse with **, survive brackets in root, and format .. multi-matches cleanly."""
    root = tmp_path / "repo[1]"
    nested = root / "a" / "b"
    nested.mkdir(parents=True)
    rock = nested / "app.rock"
    rock.write_bytes(b"rock")
    config = LocalJujuConfig(
        project="demo",
        root=root,
        artifacts=(ArtifactConfig(name="app", rock="**/*.rock"),),
    )
    assert resolve_artifacts(config)[0].rock_path == rock

    (tmp_path / "one.rock").write_bytes(b"1")
    (tmp_path / "two.rock").write_bytes(b"2")
    parent_cfg = LocalJujuConfig(
        project="demo",
        root=root,
        artifacts=(ArtifactConfig(name="app", rock="../*.rock"),),
    )
    with pytest.raises(LocalJujuError, match="Multiple rock"):
        resolve_artifacts(parent_cfg)


def test_fresh_controller_rejects_non_default_workspace_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leftover state under terraform.tfstate.d/<workspace> blocks claiming a new controller."""
    monkeypatch.setenv("HOME", str(tmp_path))
    config = LocalJujuConfig(
        project="demo", root=tmp_path, terraform=TerraformConfig(workspace="staging")
    )
    config.state_dir.mkdir(parents=True)
    (config.state_dir / "controller").write_text("uuid-1\n", encoding="utf-8")
    (config.state_dir / "terraform-owner").write_text("unclaimed\n", encoding="utf-8")
    monkeypatch.setattr("workshop_local_juju.state.live_controller_uuid", lambda _: "uuid-1")
    config.terraform_state_path.parent.mkdir(parents=True)
    config.terraform_state_path.touch()
    with pytest.raises(LocalJujuError, match="leftover Terraform state"):
        check_controller(config, claim=True)


def test_state_lock_is_nonblocking_and_releasable(tmp_path: Path) -> None:
    """Only one action can hold the state lock, and release permits another."""
    first = StateLock(tmp_path / "lock", busy_message="busy")
    second = StateLock(tmp_path / "lock", busy_message="busy")
    with first, pytest.raises(LocalJujuError, match="busy"):
        second.acquire()
    with second:
        pass
