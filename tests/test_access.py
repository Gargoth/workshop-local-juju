import asyncio
import ipaddress
import shutil
import socket
import ssl
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from workshop_local_juju.access import (
    build_nft_rules,
    rewrite_request_headers,
    rewrite_response_headers,
    serve_proxy,
    validate_address,
    validate_hostnames,
    validate_ports,
    verify_owned_table,
)
from workshop_local_juju.state import LocalJujuError


@pytest.mark.parametrize("value", [None, "127.0.0.1", "0.0.0.0", "224.0.0.1", "not-an-ip"])
def test_address_rejects_unusable_ingress(value: object) -> None:
    """Forwarding refuses unusable or malformed IPv4 addresses."""
    with pytest.raises(LocalJujuError):
        validate_address(value)


def test_valid_access_outputs() -> None:
    """Valid ingress addresses, TCP ports, and hostnames are retained."""
    assert validate_address("10.0.0.10") == ipaddress.IPv4Address("10.0.0.10")
    assert validate_ports("80, 443") == [80, 443]
    assert validate_hostnames(["app.example.test", "other-host"]) == [
        "app.example.test",
        "other-host",
    ]


@pytest.mark.parametrize("value", [None, "", "0", "65536", "80,80", "80,tcp", [80]])
def test_ports_reject_invalid_or_duplicate_values(value: object) -> None:
    """Port lists must be unique, in-range TCP port numbers."""
    with pytest.raises(LocalJujuError):
        validate_ports(value)


@pytest.mark.parametrize("value", [None, [], ["bad host"], ["-bad.example"], ["host."], "host"])
def test_hostnames_reject_invalid_values(value: object) -> None:
    """Ingress hostnames must be a nonempty list of DNS names."""
    with pytest.raises(LocalJujuError):
        validate_hostnames(value)


def test_nft_rules_and_ownership() -> None:
    """Only an owned table may be replaced, with forwarding scoped to the guest and ports."""
    rules = build_nft_rules(
        table="demo",
        owner="owned",
        vm_ip=ipaddress.IPv4Address("10.0.0.2"),
        haproxy_ip=ipaddress.IPv4Address("10.0.0.3"),
        ports=[80, 443],
        exists=True,
    )
    assert rules.startswith('delete table ip demo\ncreate table ip demo { comment "owned"; }\n')
    assert "ip daddr 10.0.0.2 tcp dport { 80, 443 } dnat to 10.0.0.3" in rules
    assert "ct original ip daddr 10.0.0.2 ip daddr 10.0.0.3" in rules
    verify_owned_table(
        {"nftables": [{"table": {"family": "ip", "name": "demo", "comment": "owned"}}]},
        "demo",
        "owned",
    )
    for comment in ("foreign", None):
        with pytest.raises(LocalJujuError, match="unowned"):
            verify_owned_table(
                {"nftables": [{"table": {"family": "ip", "name": "demo", "comment": comment}}]},
                "demo",
                "owned",
            )
    with pytest.raises(LocalJujuError, match="unowned"):
        verify_owned_table({"nftables": []}, "demo", "owned")


def test_rewrite_http_headers() -> None:
    """Proxy sets the target Host and only rewrites redirects to that host on standard ports."""
    request = rewrite_request_headers(
        b"GET / HTTP/1.1\r\nHost: local\r\nConnection: keep-alive\r\nX-Test: yes", "app.test"
    )
    assert (
        request == b"GET / HTTP/1.1\r\nX-Test: yes\r\nHost: app.test\r\nConnection: close\r\n\r\n"
    )
    for location, expected in [
        ("https://APP.test:443/path?q=1#frag", "http://127.0.0.1:8080/path?q=1#frag"),
        ("https://other.test/path", "https://other.test/path"),
        ("https://app.test:bad/path", "https://app.test:bad/path"),
        ("https://app.test:8443/path", "https://app.test:8443/path"),
    ]:
        raw = f"HTTP/1.1 302 Found\r\nLocation: {location}".encode()
        assert f"Location: {expected}\r\n".encode() in rewrite_response_headers(
            raw, "app.test", "http://127.0.0.1:8080"
        )


def test_rewrite_preserves_malformed_location() -> None:
    raw = b"HTTP/1.1 302 Found\r\nLocation: http://[bad/path"
    assert b"Location: http://[bad/path\r\n" in rewrite_response_headers(
        raw, "app.test", "http://127.0.0.1:8080"
    )


@pytest.mark.skipif(
    shutil.which("openssl") is None, reason="openssl is required to generate test certificates"
)
def test_proxy_verifies_tls_sni_host_and_redirects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real TLS upstream requires its trusted CA and receives the target SNI and Host."""
    # Arrange
    for name in ("server", "other"):
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-keyout",
                str(tmp_path / f"{name}.key"),
                "-out",
                str(tmp_path / f"{name}.pem"),
                "-subj",
                "/CN=app.test",
                "-addext",
                "subjectAltName=DNS:app.test",
            ],
            check=True,
            capture_output=True,
        )

    async def exercise() -> None:
        seen_sni: list[str | None] = []
        seen_requests: list[bytes] = []
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(tmp_path / "server.pem", tmp_path / "server.key")
        tls.set_servername_callback(lambda _sock, name, _ctx: seen_sni.append(name))

        async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            seen_requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(
                b"HTTP/1.1 302 Found\r\nLocation: https://app.test/next?q=1\r\n"
                b"Content-Length: 0\r\n\r\n"
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0, ssl=tls)
        upstream_port = server.sockets[0].getsockname()[1]
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "add_signal_handler", lambda *_args: None)

        async def request(ca_name: str) -> tuple[bytes, int]:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            ready = asyncio.Event()
            start_server = asyncio.start_server

            async def start_and_signal(
                handler: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
                host: str,
                port: int,
            ) -> asyncio.Server:
                proxy_server = await start_server(handler, host, port)
                ready.set()
                return proxy_server

            monkeypatch.setattr(asyncio, "start_server", start_and_signal)
            task = asyncio.create_task(
                serve_proxy(
                    "127.0.0.1",
                    "127.0.0.1",
                    upstream_port,
                    ["app.test"],
                    (tmp_path / ca_name).read_text(),
                    port,
                )
            )
            try:
                await asyncio.wait_for(ready.wait(), 5)
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(b"GET / HTTP/1.1\r\nHost: local\r\n\r\n")
                await writer.drain()
                response = await asyncio.wait_for(reader.read(), 5)
                writer.close()
                await writer.wait_closed()
                return response, port
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                monkeypatch.setattr(asyncio, "start_server", start_server)

        try:
            # Act and assert: trusted CA reaches the upstream; another CA is rejected.
            response, port = await request("server.pem")
            assert f"Location: http://127.0.0.1:{port}/next?q=1".encode() in response
            assert seen_sni == ["app.test"]
            assert b"Host: app.test\r\n" in seen_requests[0]
            response, _ = await request("other.pem")
            assert response.startswith(b"HTTP/1.1 502 Bad Gateway")
            assert len(seen_requests) == 1
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(exercise())
