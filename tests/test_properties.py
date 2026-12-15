import ipaddress
import json
import string
from pathlib import PurePosixPath

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from workshop_local_juju import access, config, network
from workshop_local_juju.state import LocalJujuError

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
cidrs = st.one_of(
    st.tuples(st.ip_addresses(v=4), st.integers(0, 32)).map(
        lambda value: ipaddress.ip_network(value, strict=False)
    ),
    st.tuples(st.ip_addresses(v=6), st.integers(0, 128)).map(
        lambda value: ipaddress.ip_network(value, strict=False)
    ),
    st.tuples(st.integers(0, 2**20 - 1), st.integers(12, 32)).map(
        lambda value: ipaddress.ip_network(
            (int(ipaddress.IPv4Address("172.16.0.0")) + value[0], value[1]), strict=False
        )
    ),
    st.just(ipaddress.ip_network("172.16.0.0/12")),
)


@settings(max_examples=50, deadline=None)
@example(
    routes=[ipaddress.ip_network("172.16.0.0/12")],
    addresses=[],
    pools=[ipaddress.ip_network("10.0.0.0/8")],
    services=[ipaddress.ip_network("::/0")],
)
@given(
    routes=st.lists(cidrs, max_size=5),
    addresses=st.lists(cidrs, max_size=5),
    pools=st.lists(cidrs, min_size=1, max_size=5),
    services=st.lists(cidrs, min_size=1, max_size=5),
)
def test_bridge_selection_avoids_conflicts_and_verifies(
    routes: list[IPNetwork],
    addresses: list[IPNetwork],
    pools: list[IPNetwork],
    services: list[IPNetwork],
) -> None:
    raw_routes = json.dumps([{"dst": str(cidr)} for cidr in routes])
    raw_addresses = json.dumps(
        [
            {
                "ifname": "eth0",
                "addr_info": [
                    {"local": str(cidr.network_address), "prefixlen": cidr.prefixlen}
                    for cidr in addresses
                ],
            }
        ]
    )
    raw_pools = json.dumps({"items": [{"spec": {"cidr": str(cidr)}} for cidr in pools]})
    api_args = "--service-cluster-ip-range=" + ",".join(map(str, services))
    conflicts = [cidr for cidr in routes + addresses + pools + services if cidr.version == 4]
    pool = ipaddress.IPv4Network("172.16.0.0/12")

    try:
        address = network.select_bridge_subnet(raw_routes, raw_addresses, raw_pools, api_args)
    except LocalJujuError:
        assert all(
            any(candidate.overlaps(other) for other in conflicts)
            for candidate in pool.subnets(new_prefix=24)
        )
        return

    interface = ipaddress.IPv4Interface(address)
    subnet = interface.network
    assert subnet.prefixlen == 24 and subnet.subnet_of(pool)
    assert interface.ip == subnet.network_address + 1
    assert not any(subnet.overlaps(other) for other in conflicts)
    bridge = {
        "name": "lxdbr0",
        "type": "bridge",
        "managed": True,
        "config": {
            "ipv4.address": address,
            "ipv4.nat": "true",
            "ipv4.dhcp": "true",
            "ipv4.dhcp.ranges": f"{subnet.network_address + 2}-{subnet.network_address + 199}",
            "ipv6.address": "none",
            "user.demo-owner": "token",
        },
    }
    network.verify_bridge(
        owner="token",
        project="demo",
        raw_network=json.dumps(bridge),
        raw_routes=raw_routes,
        raw_addresses=raw_addresses,
        raw_pools=raw_pools,
        api_args=api_args,
        stored_address=address,
        stored_range=f"{subnet.network_address + 200}-{subnet.network_address + 254}",
    )


field_values = st.text(alphabet=string.printable[:95] + "\t", max_size=30)
other_headers = st.tuples(
    st.text(
        alphabet=string.ascii_letters + string.digits + "!#$%&'*+-.^_`|~",
        min_size=1,
        max_size=20,
    ).filter(
        lambda name: name.lower() not in {"host", "connection", "proxy-connection", "location"}
    ),
    field_values,
)
request_headers = st.one_of(
    other_headers,
    st.tuples(
        st.sampled_from(
            [
                "Host",
                "HOST",
                "hOsT",
                "Connection",
                "cOnNeCtIoN",
                "Proxy-Connection",
                "pRoXy-CoNnEcTiOn",
            ]
        ),
        field_values,
    ),
)
request_lines = st.tuples(
    st.sampled_from(["GET", "POST", "PUT", "DELETE", "OPTIONS"]),
    st.text(alphabet=string.ascii_letters + string.digits + "-_", max_size=20),
    st.sampled_from(["HTTP/1.0", "HTTP/1.1"]),
).map(lambda parts: f"{parts[0]} /{parts[1]} {parts[2]}")


@settings(max_examples=50)
@example(
    request_line="GET / HTTP/1.1",
    headers=[
        ("hOsT", "old"),
        ("cOnNeCtIoN", "keep-alive"),
        ("pRoXy-CoNnEcTiOn", "keep-alive"),
        ("X-Test", "value"),
    ],
)
@given(request_line=request_lines, headers=st.lists(request_headers, max_size=20))
def test_request_headers_keep_only_unrelated_headers(
    request_line: str, headers: list[tuple[str, str]]
) -> None:
    lines = [request_line, *(f"{name}: {value}" for name, value in headers)]
    result = access.rewrite_request_headers("\r\n".join(lines).encode("ascii"), "app.test")
    expected = [
        request_line,
        *(
            f"{name}: {value}"
            for name, value in headers
            if name.lower() not in {"host", "connection", "proxy-connection"}
        ),
        "Host: app.test",
        "Connection: close",
    ]
    assert result == ("\r\n".join(expected) + "\r\n\r\n").encode("ascii")


@st.composite
def locations(draw: st.DrawFn) -> tuple[str, str]:
    path = draw(st.text(alphabet=string.ascii_letters + string.digits + "-_", max_size=12))
    suffix = f"/{path}?q=1#fragment"
    kind = draw(
        st.sampled_from(
            ["matching", "nondefault", "other", "relative", "malformed", "other-scheme"]
        )
    )
    if kind == "relative":
        return suffix, suffix
    if kind == "malformed":
        value = draw(
            st.sampled_from(
                ["http://[bad/path", "https://app.test:bad/path", "http://app.test:99999/path"]
            )
        )
        return value, value
    scheme = draw(st.sampled_from(["http", "https"])) if kind != "other-scheme" else "ftp"
    host = "other.test" if kind == "other" else draw(st.sampled_from(["app.test", "APP.TEST"]))
    port = (
        draw(st.sampled_from(["", ":80", ":443"]))
        if kind != "nondefault"
        else draw(st.sampled_from([":1", ":8080", ":8443"]))
    )
    value = f"{scheme}://{host}{port}{suffix}"
    return value, f"http://127.0.0.1:8080{suffix}" if kind == "matching" else value


@settings(max_examples=50)
@example(
    status=302,
    headers=[
        (
            "Location: http://app.test/path?q=1#fragment",
            "Location: http://127.0.0.1:8080/path?q=1#fragment",
        ),
        ("Location: https://app.test:80/path", "Location: http://127.0.0.1:8080/path"),
        ("Location: https://app.test:443/path", "Location: http://127.0.0.1:8080/path"),
        ("Location: http://app.test:8080/path", "Location: http://app.test:8080/path"),
        ("Location: http://other.test/path", "Location: http://other.test/path"),
        ("Location: /path", "Location: /path"),
        ("Location: http://[bad/path", "Location: http://[bad/path"),
        ("cOnNeCtIoN: keep-alive", None),
    ],
)
@given(
    status=st.integers(100, 599),
    headers=st.lists(
        st.one_of(
            other_headers.map(lambda item: (f"{item[0]}: {item[1]}", f"{item[0]}: {item[1]}")),
            st.tuples(st.sampled_from(["Location", "lOcAtIoN"]), locations()).map(
                lambda item: (f"{item[0]}: {item[1][0]}", f"{item[0]}: {item[1][1]}")
            ),
            st.tuples(st.sampled_from(["Connection", "cOnNeCtIoN"]), field_values).map(
                lambda item: (f"{item[0]}: {item[1]}", None)
            ),
        ),
        max_size=20,
    ),
)
def test_response_headers_rewrite_only_matching_locations(
    status: int, headers: list[tuple[str, str | None]]
) -> None:
    status_line = f"HTTP/1.1 {status} Status"
    raw = "\r\n".join([status_line, *(line for line, _ in headers)]).encode("ascii")
    result = access.rewrite_response_headers(raw, "app.test", "http://127.0.0.1:8080")
    expected = [
        status_line,
        *(line for _, line in headers if line is not None),
        "Connection: close",
    ]
    assert result == ("\r\n".join(expected) + "\r\n\r\n").encode("ascii")


@settings(max_examples=50)
@given(st.from_regex(config._PROJECT_RE, fullmatch=True))
def test_default_nft_table_is_valid_for_any_project(project: str) -> None:
    assert config._NFT_TABLE_RE.fullmatch(config._default_nft_table(project))


segments = st.text(
    alphabet=st.characters(blacklist_characters="/\0", blacklist_categories=("Cs",)),
    min_size=1,
    max_size=12,
).filter(lambda s: s not in {".", ".."})


def sync_target(path: str) -> config.SyncTargetConfig:
    return config.SyncTargetConfig(
        name="web", model="dev", container="app", source="src", remote_dir=path
    )


@settings(max_examples=50)
@given(
    parts=st.lists(segments, min_size=2, max_size=6),
    separator=st.sampled_from(["/", "//", "/./"]),
    suffix=st.sampled_from(["", "/", "/."]),
)
def test_remote_dir_normalization_is_safe_and_idempotent(
    parts: list[str], separator: str, suffix: str
) -> None:
    normalized = sync_target("/" + separator.join(parts) + suffix).remote_dir
    assert normalized.startswith("/") and not normalized.startswith("//")
    assert len(PurePosixPath(normalized).parts) >= 3
    assert sync_target(normalized).remote_dir == normalized


@settings(max_examples=50)
@given(
    path=st.one_of(
        st.lists(segments, min_size=2, max_size=5).map(lambda parts: "//" + "/".join(parts)),
        st.lists(segments, min_size=1, max_size=5).map("/".join),
        st.lists(segments, max_size=4).map(lambda parts: "/" + "/".join([*parts, "..", "target"])),
        st.one_of(st.just("/"), segments.map(lambda part: "/" + part)),
    )
)
def test_remote_dir_rejects_unsafe_paths(path: str) -> None:
    with pytest.raises(config.ConfigError):
        sync_target(path)
