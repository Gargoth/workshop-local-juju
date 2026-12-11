from pathlib import Path

import pytest

from workshop_local_juju.config import ConfigError, load_config


def test_minimal_config_needs_no_project_layout(tmp_path: Path) -> None:
    """A project without artifacts needs no conventional directories."""
    path = tmp_path / "local-juju.toml"
    path.write_text('project = "demo"\n', encoding="utf-8")
    config = load_config(path)
    assert config.root == tmp_path
    assert config.terraform_dir == tmp_path
    assert config.artifacts == ()


def test_custom_configuration_and_resource_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Custom output names and resource settings survive loading, with env taking precedence."""
    path = tmp_path / "local-juju.toml"
    path.write_text(
        """
project = "demo"
[terraform]
dir = "infra/tf"
[access.outputs]
vm_ip = "guest_address"
haproxy_ip = "ingress_address"
ports = "tcp_ports"
hostnames = "dns_names"
ca_certificate = "root_ca"
[resources]
min_memory_mb = 5000
controller_constraints = "cores=2"
controller_memory_limit = "2GiB"
wait_timeout_seconds = 120
addons = ["registry"]
""",
        encoding="utf-8",
    )
    config = load_config(path)
    assert config.terraform_dir == tmp_path / "infra/tf"
    outputs = config.resolved_access.outputs
    assert (
        outputs.vm_ip,
        outputs.haproxy_ip,
        outputs.ports,
        outputs.hostnames,
        outputs.ca_certificate,
    ) == ("guest_address", "ingress_address", "tcp_ports", "dns_names", "root_ca")
    assert (
        config.resources.min_memory_mb,
        config.resources.controller_constraints,
        config.resources.controller_memory_limit,
        config.resources.wait_timeout_seconds,
        config.resources.addons,
    ) == (5000, "cores=2", "2GiB", 120, ("registry",))
    for key, value in {
        "MIN_MEMORY_MB": "2048",
        "CONTROLLER_CONSTRAINTS": "cores=4",
        "CONTROLLER_MEMORY_LIMIT": "50%",
        "WAIT_TIMEOUT": "90",
    }.items():
        monkeypatch.setenv(f"WORKSHOP_LOCAL_JUJU_{key}", value)
    resources = load_config(path).resources
    assert (
        resources.min_memory_mb,
        resources.controller_constraints,
        resources.controller_memory_limit,
        resources.wait_timeout_seconds,
    ) == (2048, "cores=4", "50%", 90)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ('project = "demo"\ntypo = 1', "Unknown keys"),
        ('project = "demo"\n[resources]\ntypo = 1', "Unknown keys"),
        ('project = "Bad_Name"', "Invalid project"),
        (
            'project = "demo"\n[[artifacts]]\nname = "a"\ncharm = "a.charm"\n'
            '[[artifacts]]\nname = "a"\nrock = "a.rock"',
            "Duplicate artifact",
        ),
        ('project = "demo"\n[[artifacts]]\nname = "a"\ncharm = "/a.charm"', "relative"),
        ('project = "demo"\n[[artifacts]]\nname = "a"\nrock = "/a.rock"', "relative"),
        ('project = "demo"\n[terraform]\ndir = "/infra"', "relative"),
        (
            'project = "demo"\n[resources]\ncontroller_memory_limit = "nope"',
            "controller_memory_limit",
        ),
        ('project = "demo"\n[metallb]\nsha256 = "bad"', "sha256"),
    ],
)
def test_invalid_config_fails_closed(tmp_path: Path, content: str, message: str) -> None:
    """Invalid or unrecognized settings cannot silently alter deployments."""
    path = tmp_path / "local-juju.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        load_config(path)
