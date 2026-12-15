"""Guard the CLI, local-juju.toml, WORKSHOP_LOCAL_JUJU_* environment variables,
workshop/juju-tools/ SDK layout, and zero runtime dependencies used by consumers.

These checks are additive-only: new commands and optional flags or keys are allowed.
Removing or renaming frozen items, changing defaults, or requiring new arguments
on existing commands must fail. Prefer a deprecation window for breaking changes;
otherwise update this file in the same PR and document consumer migration steps.
"""

import os
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

from workshop_local_juju import cli
from workshop_local_juju.config import load_config

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def clear_local_juju_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in tuple(os.environ):
        if name.startswith("WORKSHOP_LOCAL_JUJU_"):
            monkeypatch.delenv(name)


def assert_fields(actual: Any, expected: dict[str, Any]) -> None:
    """Check frozen fields without forbidding new optional fields."""
    for key, value in expected.items():
        field = actual[key] if isinstance(actual, dict) else getattr(actual, key)
        if isinstance(value, dict):
            assert_fields(field, value)
        elif isinstance(value, list):
            assert list(field) == value
        else:
            assert type(field) is type(value)
            assert field == value


def test_package_contract() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["dependencies"] == []
    assert project["scripts"]["workshop-local-juju"] == "workshop_local_juju.cli:main"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            ["bootstrap"],
            {
                "command": "bootstrap",
                "config": Path("local-juju.toml"),
                "min_memory_mb": None,
                "controller_constraints": None,
                "controller_memory_limit": None,
                "wait_timeout": None,
                "skip_memory_check": False,
            },
        ),
        *[
            ([command], {"command": command, "config": Path("local-juju.toml")})
            for command in ("plan", "deploy", "status")
        ],
        (
            ["access"],
            {"command": "access", "config": Path("local-juju.toml"), "proxy": False},
        ),
        (
            ["sync", "web"],
            {
                "command": "sync",
                "config": Path("local-juju.toml"),
                "target": "web",
                "no_restart": False,
            },
        ),
        (
            ["stage-charm", "--charm", "a.charm", "--app", "web", "--model", "app"],
            {
                "command": "stage-charm",
                "charm": Path("a.charm"),
                "app": "web",
                "model": "app",
                "resource": [],
                "units": None,
                "prefix": "local-juju",
            },
        ),
    ],
)
def test_cli_required_arguments_and_defaults(args: list[str], expected: dict[str, Any]) -> None:
    parsed = cli._build_parser().parse_args(args)
    assert_fields(parsed, expected)
    if "resource" in expected:
        assert type(parsed.resource) is list


@pytest.mark.parametrize("command", ["bootstrap", "plan", "deploy", "status", "access", "sync"])
def test_cli_config_flag(command: str) -> None:
    args = [command, "--config", "custom.toml"]
    if command == "sync":
        args.append("web")
    assert_fields(cli._build_parser().parse_args(args), {"config": Path("custom.toml")})


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            [
                "bootstrap",
                "--min-memory-mb",
                "2048",
                "--controller-constraints",
                "cores=2",
                "--controller-memory-limit",
                "2GiB",
                "--wait-timeout",
                "90",
                "--skip-memory-check",
            ],
            {
                "min_memory_mb": 2048,
                "controller_constraints": "cores=2",
                "controller_memory_limit": "2GiB",
                "wait_timeout": 90,
                "skip_memory_check": True,
            },
        ),
        (["access", "--proxy"], {"proxy": True}),
        (["sync", "web", "--no-restart"], {"no_restart": True}),
        (
            [
                "stage-charm",
                "--charm",
                "a.charm",
                "--app",
                "web",
                "--model",
                "app",
                "--resource",
                "first=one",
                "--resource",
                "second=two",
                "--units",
                "2",
                "--prefix",
                "custom",
            ],
            {"resource": ["first=one", "second=two"], "units": 2, "prefix": "custom"},
        ),
    ],
)
def test_cli_optional_flags(args: list[str], expected: dict[str, Any]) -> None:
    parsed = cli._build_parser().parse_args(args)
    assert_fields(parsed, expected)
    if "resource" in expected:
        assert type(parsed.resource) is list


def test_minimal_configuration_defaults(tmp_path: Path) -> None:
    path = tmp_path / "local-juju.toml"
    path.write_text('project = "demo"\n', encoding="utf-8")
    config = load_config(path)
    assert_fields(
        config,
        {
            "project": "demo",
            "root": tmp_path,
            "juju": {"controller": "jaas-local", "cloud": "mk8s", "status_models": []},
            "terraform": {
                "dir": ".",
                "workspace": "default",
                "charm_paths_var": "charm_paths",
                "charm_resources_var": "charm_resources",
            },
            "registry": {"address": "localhost:32000"},
            "metallb": {
                "version": "v0.14.9",
                "url": "https://raw.githubusercontent.com/metallb/metallb/v0.14.9"
                "/config/manifests/metallb-native.yaml",
                "sha256": "951065e85692aa106f1bb5d5a487d9306154923a794ab1d82122881cbaf588e4",
            },
            "resources": {
                "min_memory_mb": 4096,
                "controller_constraints": "",
                "controller_memory_limit": "",
                "wait_timeout_seconds": 600,
                "addons": ["hostpath-storage", "rbac", "metrics-server", "registry", "ingress"],
            },
            "resolved_access": {
                "nft_table": "demo_local_access",
                "proxy_base_port": 8080,
                "outputs": {
                    "vm_ip": "vm_ip",
                    "haproxy_ip": "haproxy_ip",
                    "ports": "ports",
                    "hostnames": "hostnames",
                    "ca_certificate": "ca_certificate",
                },
            },
            "hooks": {"post_status": None},
            "artifacts": [],
            "sync": [],
        },
    )


def test_readme_configuration_example(tmp_path: Path) -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = re.search(r"(?ms)^## Configuration\b[^\n]*\n(.*?)(?=^## |\Z)", readme)
    assert section is not None
    block = re.search(r"(?ms)^```toml\s*\n(.*?)^```\s*$", section.group(1))
    assert block is not None
    example = block.group(1)
    path = tmp_path / "local-juju.toml"
    path.write_text(example, encoding="utf-8")
    config = load_config(path)
    expected = {
        "project": "my-app",
        "juju": {"controller": "jaas-local", "cloud": "mk8s", "status_models": ["app"]},
        "terraform": {
            "dir": "infra/terraform",
            "workspace": "default",
            "charm_paths_var": "charm_paths",
            "charm_resources_var": "charm_resources",
        },
        "registry": {"address": "localhost:32000"},
        "metallb": {"version": "v0.14.9"},
        "resources": {
            "min_memory_mb": 4096,
            "controller_constraints": "mem=1024M",
            "controller_memory_limit": "2GiB",
            "wait_timeout_seconds": 600,
            "addons": ["hostpath-storage", "rbac", "metrics-server", "registry", "ingress"],
        },
        "access": {
            "nft_table": "my_app_local_access",
            "proxy_base_port": 8080,
            "outputs": {
                "vm_ip": "vm_ip",
                "haproxy_ip": "haproxy_ip",
                "ports": "ports",
                "hostnames": "hostnames",
                "ca_certificate": "ca_certificate",
            },
        },
        "hooks": {"post_status": "python3 scripts/check_stack.py"},
    }
    assert_fields(tomllib.loads(example), expected)
    assert_fields(config, expected)
    for section_name, item in {
        "artifacts": {
            "name": "web",
            "rock": "build/my-web_*_amd64.rock",
            "charm": "build/my-web_amd64.charm",
            "image": "my-web",
            "select": "single",
        },
        "sync": {
            "name": "web",
            "model": "app",
            "app": "web",
            "container": "app",
            "source": "services/web/my_web",
            "remote_dir": "/app/my_web",
            "service": "fastapi",
        },
    }.items():
        assert_fields(tomllib.loads(example)[section_name][0], item)
        assert_fields(getattr(config, section_name)[0], item)


def test_resource_environment_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "local-juju.toml"
    path.write_text('project = "demo"\n', encoding="utf-8")
    for name, value in {
        "MIN_MEMORY_MB": "2048",
        "CONTROLLER_CONSTRAINTS": "cores=2",
        "CONTROLLER_MEMORY_LIMIT": "2GiB",
        "WAIT_TIMEOUT": "90",
    }.items():
        monkeypatch.setenv(f"WORKSHOP_LOCAL_JUJU_{name}", value)
    assert_fields(
        load_config(path).resources,
        {
            "min_memory_mb": 2048,
            "controller_constraints": "cores=2",
            "controller_memory_limit": "2GiB",
            "wait_timeout_seconds": 90,
        },
    )


def test_workshop_sdk_layout() -> None:
    sdk = ROOT / "workshop/juju-tools"
    assert re.search(r"(?m)^name:\s*juju-tools\s*$", (sdk / "sdk.yaml").read_text(encoding="utf-8"))
    hook = sdk / "hooks/setup-base"
    assert hook.is_file()
    assert os.access(hook, os.X_OK)
    script = hook.read_text(encoding="utf-8")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    major = project["version"].split(".")[0]
    assert re.search(
        rf'(?m)^WORKSHOP_LOCAL_JUJU_REF="\$\{{WORKSHOP_LOCAL_JUJU_REF:-v{re.escape(major)}\}}"$',
        script,
    )
    assert re.search(
        r"(?s)pip3 install\b.*?git\+https://github\.com/canonical/"
        r"workshop-local-juju\.git@\$\{WORKSHOP_LOCAL_JUJU_REF\}",
        script,
    )
