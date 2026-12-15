"""Pure selection and drift verification for the private LXD bridge subnet."""

from __future__ import annotations

import ipaddress
import secrets
import shlex

from workshop_local_juju.state import LocalJujuError, parse_json

_POOL = ipaddress.IPv4Network("172.16.0.0/12")


def _conflicts(
    raw_routes: str, raw_addresses: str, raw_pools: str, api_args: str, *, bridge: bool
) -> list[ipaddress.IPv4Network]:
    """Collect IPv4 guest routes, interface subnets, Calico pod pools, and k8s service CIDRs."""
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for route in parse_json(raw_routes, context="guest route"):
        if route.get("dst", "default") == "default" or (bridge and route.get("dev") == "lxdbr0"):
            continue
        networks.append(ipaddress.ip_network(route["dst"], strict=False))
    for interface in parse_json(raw_addresses, context="guest interface"):
        if bridge and interface["ifname"] == "lxdbr0":
            continue
        networks.extend(
            ipaddress.ip_interface(f"{info['local']}/{info['prefixlen']}").network
            for info in interface.get("addr_info", [])
        )
    pools = parse_json(raw_pools, context="Calico IPPool")["items"]
    if not pools:
        raise LocalJujuError("Cannot verify the Calico pod address pools")
    networks.extend(ipaddress.ip_network(pool["spec"]["cidr"], strict=False) for pool in pools)
    args = shlex.split(api_args, comments=True)
    service_ranges = [
        arg.split("=", 1)[1] for arg in args if arg.startswith("--service-cluster-ip-range=")
    ]
    if len(service_ranges) != 1:
        raise LocalJujuError("Cannot verify the Kubernetes service address range")
    networks.extend(
        ipaddress.ip_network(value, strict=False) for value in service_ranges[0].split(",")
    )
    return [net for net in networks if isinstance(net, ipaddress.IPv4Network)]


def select_bridge_subnet(raw_routes: str, raw_addresses: str, raw_pools: str, api_args: str) -> str:
    """Pick a random /24 in 172.16.0.0/12 that does not overlap visible guest or cluster CIDRs."""
    conflicts = _conflicts(raw_routes, raw_addresses, raw_pools, api_args, bridge=False)
    start = secrets.randbelow(4096)
    for offset in range(4096):
        candidate = ipaddress.IPv4Network(
            (int(_POOL.network_address) + ((start + offset) % 4096) * 256, 24)
        )
        if not any(candidate.overlaps(other) for other in conflicts):
            return f"{candidate.network_address + 1}/24"
    raise LocalJujuError(
        "No /24 avoids visible guest and Kubernetes networks; no network was created"
    )


def verify_bridge(
    *,
    owner: str,
    raw_network: str,
    raw_routes: str,
    raw_addresses: str,
    raw_pools: str,
    api_args: str,
    stored_address: str,
    stored_range: str,
    project: str,
) -> None:
    """Verify that lxdbr0 is owned by this project, unchanged, and non-overlapping."""
    owner_key = f"user.{project}-owner"
    bridge = parse_json(raw_network, context="LXD bridge")
    if (
        bridge.get("name") != "lxdbr0"
        or bridge.get("type") != "bridge"
        or not bridge.get("managed")
    ):
        raise LocalJujuError("LXD bridge is not the expected managed bridge")
    config = bridge.get("config") or {}
    try:
        address = ipaddress.IPv4Interface(config.get("ipv4.address", ""))
    except ValueError as error:
        raise LocalJujuError("LXD bridge ownership or generated IPv4 subnet is invalid") from error
    network = address.network
    if (
        config.get(owner_key) != owner
        or network.prefixlen != 24
        or address.ip != network.network_address + 1
        or not network.subnet_of(_POOL)
        or str(address) != stored_address
    ):
        raise LocalJujuError("LXD bridge ownership or generated IPv4 subnet is invalid")
    dhcp = f"{network.network_address + 2}-{network.network_address + 199}"
    vip = f"{network.network_address + 200}-{network.network_address + 254}"
    if stored_range != vip:
        raise LocalJujuError("Stored MetalLB range does not match the bridge reservation")
    expected = {
        "ipv4.address": str(address),
        "ipv4.nat": "true",
        "ipv4.dhcp": "true",
        "ipv4.dhcp.ranges": dhcp,
        "ipv6.address": "none",
        owner_key: owner,
    }
    if config != expected:
        raise LocalJujuError("LXD bridge configuration was changed; refusing to modify it")
    conflicts = _conflicts(raw_routes, raw_addresses, raw_pools, api_args, bridge=True)
    if any(network.overlaps(other) for other in conflicts):
        raise LocalJujuError("LXD bridge subnet overlaps another guest route or Kubernetes network")
