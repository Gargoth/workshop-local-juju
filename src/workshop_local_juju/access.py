"""Configure owned nftables ingress forwarding or run an HTTP->HTTPS SNI browser proxy."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import re
import signal
import ssl
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from workshop_local_juju.config import LocalJujuConfig
from workshop_local_juju.state import (
    LocalJujuError,
    StateLock,
    check_controller,
    check_environment,
    parse_json,
    require_bootstrapped,
    run_cmd,
)

_DNS_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
_DNS_NAME_RE = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*")


def validate_address(value: object) -> ipaddress.IPv4Address:
    if not isinstance(value, str):
        raise LocalJujuError(f"invalid IPv4 address: {value!r}")
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError as error:
        raise LocalJujuError(f"invalid IPv4 address: {value!r}") from error
    if address.is_loopback or address.is_multicast or address.is_unspecified or address.is_reserved:
        raise LocalJujuError(f"not a usable ingress IPv4 address: {address}")
    return address


def validate_ports(value: object) -> list[int]:
    if not isinstance(value, str) or not re.fullmatch(r"\d+(?:\s*,\s*\d+)*", value):
        raise LocalJujuError("Terraform ports must be a comma-separated list of TCP ports")
    ports = [int(port) for port in value.split(",")]
    if any(not 1 <= port <= 65535 for port in ports) or len(ports) != len(set(ports)):
        raise LocalJujuError("Terraform ports must be unique TCP ports from 1 to 65535")
    return ports


def validate_hostnames(value: object) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or any(
            not isinstance(host, str) or len(host) > 253 or not _DNS_NAME_RE.fullmatch(host)
            for host in value
        )
    ):
        raise LocalJujuError("Terraform hostnames must be a non-empty list of DNS names")
    return value


def build_nft_rules(
    *,
    table: str,
    owner: str,
    vm_ip: ipaddress.IPv4Address,
    haproxy_ip: ipaddress.IPv4Address,
    ports: list[int],
    exists: bool,
) -> str:
    """Build the atomic nftables forwarding update for validated ingress addresses."""
    port_set = ", ".join(str(port) for port in ports)
    replace = f"delete table ip {table}\n" if exists else ""
    return (
        f'{replace}create table ip {table} {{ comment "{owner}"; }}\n'
        f"add chain ip {table} prerouting "
        "{ type nat hook prerouting priority dstnat; policy accept; }\n"
        f"add chain ip {table} postrouting "
        "{ type nat hook postrouting priority srcnat; policy accept; }\n"
        f"add rule ip {table} prerouting ip daddr {vm_ip} "
        f"tcp dport {{ {port_set} }} dnat to {haproxy_ip}\n"
        f"add rule ip {table} postrouting ct status dnat ct original ip daddr {vm_ip} "
        f"ip daddr {haproxy_ip} tcp dport {{ {port_set} }} masquerade\n"
    )


def find_nft_table(tables: object, table_name: str) -> dict[str, object] | None:
    if not isinstance(tables, dict) or not isinstance(tables.get("nftables"), list):
        raise LocalJujuError("unexpected nftables table listing")
    for item in tables["nftables"]:
        table = item.get("table", {})
        if table.get("family") == "ip" and table.get("name") == table_name:
            return table
    return None


def verify_owned_table(tables: object, table_name: str, owner: str) -> None:
    """Refuse to replace another owner's nftables table."""
    table = find_nft_table(tables, table_name)
    if table is None or table.get("comment") != owner:
        raise LocalJujuError(f"refusing to replace unowned nftables table ip {table_name}")


def rewrite_request_headers(raw_head: bytes, target_host: str) -> bytes:
    """Set Host to the ingress hostname and force Connection: close for clean framing."""
    head, *rest = raw_head.split(b"\r\n")
    drop = (b"host:", b"connection:", b"proxy-connection:")
    out = [head, *(line for line in rest if not line.lower().startswith(drop))]
    out += [f"Host: {target_host}".encode("ascii"), b"Connection: close"]
    return b"\r\n".join(out) + b"\r\n\r\n"


def rewrite_response_headers(raw_head: bytes, target_host: str, proxy_origin: str) -> bytes:
    """Rewrite Location redirects targeting the ingress hostname back to the proxy URL."""
    lines = raw_head.split(b"\r\n")
    out = [lines[0]]
    proxy_parts = urlsplit(proxy_origin)
    for line in lines[1:]:
        lower = line.lower()
        if lower.startswith(b"connection:"):
            continue
        if lower.startswith(b"location:"):
            name, _, value = line.partition(b":")
            location = value.strip().decode("latin-1")
            try:
                parts = urlsplit(location)
                port = parts.port
            except ValueError:
                parts = None
                port = -1
            if (
                parts is not None
                and parts.scheme in ("http", "https")
                and (parts.hostname or "").lower() == target_host.lower()
                and port in (None, 80, 443)
            ):
                location = parts._replace(
                    scheme=proxy_parts.scheme, netloc=proxy_parts.netloc
                ).geturl()
            out.append(name + b": " + location.encode("latin-1"))
            continue
        out.append(line)
    out.append(b"Connection: close")
    return b"\r\n".join(out) + b"\r\n\r\n"


async def _proxy_connection(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    upstream_host: str,
    upstream_port: int,
    target_host: str,
    proxy_origin: str,
    ssl_ctx: ssl.SSLContext,
) -> None:
    """Forward one HTTP/1.1 connection to HAProxy over TLS, rewriting Host/Location headers."""
    upstream_writer: asyncio.StreamWriter | None = None
    sent_headers = False
    try:
        raw = await asyncio.wait_for(client_reader.readuntil(b"\r\n\r\n"), timeout=15)
        req_head = rewrite_request_headers(raw[:-4], target_host)
        upstream_reader, upstream_writer = await asyncio.wait_for(
            asyncio.open_connection(
                upstream_host, upstream_port, ssl=ssl_ctx, server_hostname=target_host
            ),
            timeout=15,
        )
        upstream_writer.write(req_head)
        await upstream_writer.drain()

        async def _pipe_request_body() -> None:
            try:
                while chunk := await client_reader.read(65536):
                    upstream_writer.write(chunk)
                    await upstream_writer.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                if upstream_writer.can_write_eof():
                    upstream_writer.write_eof()

        body_task = asyncio.create_task(_pipe_request_body())
        try:
            resp_raw = await asyncio.wait_for(upstream_reader.readuntil(b"\r\n\r\n"), timeout=30)
            client_writer.write(rewrite_response_headers(resp_raw[:-4], target_host, proxy_origin))
            await client_writer.drain()
            sent_headers = True
            while chunk := await upstream_reader.read(65536):
                client_writer.write(chunk)
                await client_writer.drain()
        finally:
            body_task.cancel()
            await asyncio.gather(body_task, return_exceptions=True)
    except (
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
        TimeoutError,
        ConnectionError,
        ssl.SSLError,
        OSError,
    ) as error:
        print(f"proxy ({target_host}): {error}", file=sys.stderr, flush=True)
        if not sent_headers and not client_writer.is_closing():
            client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
            with contextlib.suppress(OSError):
                await client_writer.drain()
    finally:
        writers = [w for w in (client_writer, upstream_writer) if w is not None]
        for writer in writers:
            writer.close()
        for writer in writers:
            with contextlib.suppress(OSError):
                await writer.wait_closed()


async def serve_proxy(
    bind_host: str,
    upstream_host: str,
    upstream_port: int,
    hostnames: list[str],
    ca_pem: str,
    base_port: int,
) -> None:
    """Bind one local HTTP port per ingress hostname and proxy to HAProxy over HTTPS."""
    if base_port < 1 or base_port + len(hostnames) - 1 > 65535:
        raise LocalJujuError(f"proxy port range starting at {base_port} exceeds TCP port bounds")
    ssl_ctx = ssl.create_default_context(cadata=ca_pem)
    servers: list[asyncio.Server] = []
    active_tasks: set[asyncio.Task[None]] = set()
    loop = asyncio.get_running_loop()
    registered_signals: list[signal.Signals] = []
    print("Browser proxy listening (press Ctrl-C to stop):", flush=True)
    try:
        for index, hostname in enumerate(hostnames):
            port = base_port + index
            origin = f"http://{bind_host}:{port}"

            async def _handler(
                r: asyncio.StreamReader,
                w: asyncio.StreamWriter,
                host: str = hostname,
                origin: str = origin,
            ) -> None:
                task = asyncio.current_task()
                if task is not None:
                    active_tasks.add(task)
                    task.add_done_callback(active_tasks.discard)
                await _proxy_connection(r, w, upstream_host, upstream_port, host, origin, ssl_ctx)

            servers.append(await asyncio.start_server(_handler, bind_host, port))
            print(f"  {origin}/  ->  https://{hostname}/", flush=True)

        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
            registered_signals.append(sig)
        await stop.wait()
    finally:
        for sig in registered_signals:
            loop.remove_signal_handler(sig)
        for server in servers:
            server.close()
        # Python 3.12's Server.wait_closed() blocks until active handlers finish.
        for task in list(active_tasks):
            task.cancel()
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
        await asyncio.gather(*(server.wait_closed() for server in servers), return_exceptions=True)


def _load_validated_outputs(
    config: LocalJujuConfig,
) -> tuple[ipaddress.IPv4Address, ipaddress.IPv4Address, list[int], list[str], str]:
    raw = run_cmd(
        ["terraform", f"-chdir={config.terraform_dir}", "output", "-json"],
        cwd=config.root,
    ).stdout
    all_outputs = parse_json(raw, context="terraform output")
    if not isinstance(all_outputs, dict):
        raise LocalJujuError("Unexpected Terraform output JSON.")

    def _get(name: str) -> object:
        entry = all_outputs.get(name)
        if not isinstance(entry, dict) or "value" not in entry:
            raise LocalJujuError(f"Missing Terraform output '{name}'.")
        return entry["value"]

    outputs = config.resolved_access.outputs
    vm_value = _get(outputs.vm_ip)
    haproxy_value = _get(outputs.haproxy_ip)
    if not vm_value or not haproxy_value:
        raise LocalJujuError(
            f"Terraform {outputs.vm_ip} or {outputs.haproxy_ip} is empty; "
            "wait for Juju units to settle and rerun Terraform apply, then run access again"
        )
    vm_ip = validate_address(vm_value)
    haproxy_ip = validate_address(haproxy_value)
    ports = validate_ports(_get(outputs.ports))
    hostnames = validate_hostnames(_get(outputs.hostnames))
    certificate = _get(outputs.ca_certificate)
    try:
        if not isinstance(certificate, str) or not ssl.PEM_cert_to_DER_cert(certificate):
            raise ValueError("missing certificate")
    except (TypeError, ValueError) as error:
        raise LocalJujuError(
            "Terraform CA certificate is invalid or not ready; wait for certificates to settle "
            "and rerun Terraform apply, then run access again"
        ) from error
    return vm_ip, haproxy_ip, ports, hostnames, certificate


def run_access(config: LocalJujuConfig, *, proxy: bool = False) -> None:
    """Validate Terraform outputs and either apply nftables forwarding or run --proxy."""
    check_environment(config)
    require_bootstrapped(config)
    lock = StateLock(
        config.state_dir / "lock", busy_message="Another local Juju action is running."
    )
    lock.acquire()
    try:
        check_controller(config, claim=False)
        if not config.terraform_state_path.is_file():
            raise LocalJujuError(
                "Missing Terraform state; run 'workshop run juju -- deploy' first."
            )
        vm_ip, haproxy_ip, ports, hostnames, certificate = _load_validated_outputs(config)
        addresses = parse_json(
            run_cmd(["ip", "-j", "-4", "address", "show"]).stdout, context="ip address"
        )
        local_addresses = {
            info["local"] for iface in addresses for info in iface.get("addr_info", [])
        }
        if str(vm_ip) not in local_addresses or vm_ip == haproxy_ip:
            raise LocalJujuError(
                "Terraform vm_ip must be a guest interface address distinct from haproxy_ip; "
                "rerun apply"
            )
        run_cmd(["ip", "-4", "route", "get", str(haproxy_ip)])

        access_cfg = config.resolved_access
        if proxy:
            if 443 not in ports:
                raise LocalJujuError(
                    "Terraform ports must include 443 to run the HTTPS browser proxy"
                )
            # Release the flock before serving so long-running --proxy does not block deploy/status.
            lock.release()
            asyncio.run(
                serve_proxy(
                    str(vm_ip),
                    str(haproxy_ip),
                    443,
                    hostnames,
                    certificate,
                    access_cfg.proxy_base_port,
                )
            )
            return

        if Path("/proc/sys/net/ipv4/ip_forward").read_text(encoding="utf-8").strip() != "1":
            raise LocalJujuError(
                "IPv4 forwarding is disabled in this guest; enable it before running access"
            )

        nft = ("nft",) if os.geteuid() == 0 else ("sudo", "nft")
        table = access_cfg.nft_table
        owner = config.nft_owner_comment
        exists = (
            find_nft_table(
                parse_json(run_cmd([*nft, "-j", "list", "tables"]).stdout, context="nftables"),
                table,
            )
            is not None
        )
        if exists:
            verify_owned_table(
                parse_json(
                    run_cmd([*nft, "-j", "list", "table", "ip", table]).stdout,
                    context="nftables",
                ),
                table,
                owner,
            )
        rules = build_nft_rules(
            table=table,
            owner=owner,
            vm_ip=vm_ip,
            haproxy_ip=haproxy_ip,
            ports=ports,
            exists=exists,
        )
        result = subprocess.run(
            [*nft, "-f", "-"], input=rules, text=True, capture_output=True, check=False
        )
        if result.returncode != 0:
            raise LocalJujuError(f"could not apply ingress nftables rules: {result.stderr.strip()}")

        print(
            f"Forwarding {vm_ip} TCP {', '.join(map(str, ports))} to {haproxy_ip}.\n"
            "Guest rules are not persistent; rerun `workshop run juju -- access` after a guest\n"
            "restart or Terraform apply.\n"
            "For browser access without host DNS or CA changes, run:\n"
            "  workshop run juju -- access --proxy\n"
            "From the host, retrieve the CA without changing host trust settings:\n"
            f"  workshop exec -I juju -- terraform -chdir={config.terraform.dir} "
            f"output -raw {access_cfg.outputs.ca_certificate} > local-ingress-ca.pem"
        )
        if 443 in ports:
            print("Then access an ingress hostname, preserving TLS SNI and the Host header:")
            for host in hostnames:
                print(
                    f"  curl --resolve {host}:443:{vm_ip} "
                    f"--cacert local-ingress-ca.pem https://{host}/"
                )
        print(
            "The guest IP must be reachable from the host; existing firewall rules may block it.\n"
            "The forwarded ports are also reachable by other clients that can reach the guest IP."
        )
    finally:
        lock.release()
