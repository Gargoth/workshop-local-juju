import json

import pytest

from workshop_local_juju.network import select_bridge_subnet, verify_bridge
from workshop_local_juju.state import LocalJujuError


def _pools(cidr: str = "10.1.0.0/16") -> str:
    return json.dumps({"items": [{"spec": {"cidr": cidr}}]})


def test_select_skips_all_conflict_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """Selection starts randomly and skips routes, interface, pod, and service networks."""
    monkeypatch.setattr("workshop_local_juju.network.secrets.randbelow", lambda _: 0)
    routes = json.dumps([{"dst": "172.16.0.0/24"}])
    addresses = json.dumps(
        [{"ifname": "eth0", "addr_info": [{"local": "172.16.1.4", "prefixlen": 24}]}]
    )
    assert (
        select_bridge_subnet(
            routes, addresses, _pools("172.16.2.0/24"), "--service-cluster-ip-range=172.16.3.0/24"
        )
        == "172.16.4.1/24"
    )
    monkeypatch.setattr("workshop_local_juju.network.secrets.randbelow", lambda _: 9)
    assert (
        select_bridge_subnet("[]", "[]", _pools(), "--service-cluster-ip-range=10.2.0.0/16")
        == "172.16.9.1/24"
    )


def test_select_rejects_exhausted_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """No bridge is chosen when all private candidates overlap."""
    monkeypatch.setattr("workshop_local_juju.network.secrets.randbelow", lambda _: 0)
    with pytest.raises(LocalJujuError, match="No /24"):
        select_bridge_subnet(
            '[{"dst":"172.16.0.0/12"}]', "[]", _pools(), "--service-cluster-ip-range=10.2.0.0/16"
        )


@pytest.mark.parametrize(
    ("pools", "args", "message"),
    [
        ('{"items": []}', "--service-cluster-ip-range=10.2.0.0/16", "Calico"),
        (_pools(), "", "service address range"),
        (
            _pools(),
            "--service-cluster-ip-range=10.2.0.0/16 --service-cluster-ip-range=10.3.0.0/16",
            "service address range",
        ),
    ],
)
def test_select_requires_unambiguous_cluster_networks(pools: str, args: str, message: str) -> None:
    """Missing cluster information prevents potentially conflicting allocation."""
    with pytest.raises(LocalJujuError, match=message):
        select_bridge_subnet("[]", "[]", pools, args)


def _bridge_args() -> dict[str, str]:
    return {
        "owner": "token",
        "project": "demo",
        "stored_address": "172.16.0.1/24",
        "stored_range": "172.16.0.200-172.16.0.254",
        "raw_routes": "[]",
        "raw_addresses": "[]",
        "raw_pools": _pools(),
        "api_args": "--service-cluster-ip-range=10.2.0.0/16",
        "raw_network": json.dumps(
            {
                "name": "lxdbr0",
                "type": "bridge",
                "managed": True,
                "config": {
                    "ipv4.address": "172.16.0.1/24",
                    "ipv4.nat": "true",
                    "ipv4.dhcp": "true",
                    "ipv4.dhcp.ranges": "172.16.0.2-172.16.0.199",
                    "ipv6.address": "none",
                    "user.demo-owner": "token",
                },
            }
        ),
    }


def test_verify_bridge_accepts_owned_unchanged_network() -> None:
    """An owned bridge ignores its own interface and route when checking overlap."""
    args = _bridge_args()
    args["raw_routes"] = '[{"dst":"172.16.0.0/24","dev":"lxdbr0"}]'
    args["raw_addresses"] = (
        '[{"ifname":"lxdbr0","addr_info":[{"local":"172.16.0.1","prefixlen":24}]}]'
    )
    verify_bridge(**args)


@pytest.mark.parametrize("drift", ["unmanaged", "owner", "config", "overlap", "range"])
def test_verify_bridge_rejects_drift(drift: str) -> None:
    """A changed, foreign, or overlapping bridge is never adopted."""
    args = _bridge_args()
    bridge = json.loads(args["raw_network"])
    if drift == "unmanaged":
        bridge["managed"] = False
    elif drift == "owner":
        bridge["config"]["user.demo-owner"] = "foreign"
    elif drift == "config":
        bridge["config"]["ipv4.nat"] = "false"
    elif drift == "overlap":
        args["raw_routes"] = '[{"dst":"172.16.0.0/24","dev":"eth0"}]'
    else:
        args["stored_range"] = "172.16.0.201-172.16.0.254"
    args["raw_network"] = json.dumps(bridge)
    with pytest.raises(LocalJujuError):
        verify_bridge(**args)
