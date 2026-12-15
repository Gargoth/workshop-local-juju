"""Idempotent, fail-closed bootstrap for a local Juju + MicroK8s Workshop VM."""

from __future__ import annotations

import base64
import hashlib
import http.client
import ipaddress
import json
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from workshop_local_juju.config import LocalJujuConfig, ResourceConfig
from workshop_local_juju.network import select_bridge_subnet, verify_bridge
from workshop_local_juju.state import (
    LocalJujuError,
    StateLock,
    atomic_write,
    parse_json,
    run_cmd,
    sha256_file,
)

_ADDON_WORKLOADS: dict[str, tuple[str, ...]] = {
    "dns": ("deployment/coredns", "-n", "kube-system"),
    "hostpath-storage": ("deployment/hostpath-provisioner", "-n", "kube-system"),
    "metrics-server": ("deployment/metrics-server", "-n", "kube-system"),
    "registry": ("deployment/registry", "-n", "container-registry"),
    "ingress": ("daemonset/nginx-ingress-microk8s-controller", "-n", "ingress"),
}


def parse_meminfo_mb(raw_meminfo: str) -> tuple[int, int]:
    """Return (total_mb, available_mb) parsed from /proc/meminfo text."""
    values_kb: dict[str, int] = {}
    for line in raw_meminfo.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        if parts and parts[0].isdigit():
            values_kb[key] = int(parts[0])
    if "MemTotal" not in values_kb:
        raise LocalJujuError("Could not read MemTotal from /proc/meminfo.")
    total_mb = values_kb["MemTotal"] // 1024
    available_mb = values_kb.get("MemAvailable", values_kb["MemTotal"]) // 1024
    return total_mb, available_mb


def check_memory(min_memory_mb: int, *, meminfo_path: Path = Path("/proc/meminfo")) -> None:
    """Fail fast if the VM has less total RAM than resources.min_memory_mb."""
    if min_memory_mb <= 0:
        return
    try:
        total_mb, available_mb = parse_meminfo_mb(meminfo_path.read_text(encoding="utf-8"))
    except OSError as error:
        raise LocalJujuError(f"Could not inspect guest memory ({meminfo_path}): {error}") from error
    if total_mb < min_memory_mb:
        raise LocalJujuError(
            f"Guest has {total_mb} MiB total RAM ({available_mb} MiB available), "
            f"which is below the configured minimum of {min_memory_mb} MiB.\n"
            "Increase 'memory:' in .workshop/juju.yaml, or lower resources.min_memory_mb in "
            "local-juju.toml / WORKSHOP_LOCAL_JUJU_MIN_MEMORY_MB / --skip-memory-check."
        )


def _check_guest_guards() -> None:
    user = run_cmd(["id", "-un"]).stdout.strip()
    virt = subprocess.run(
        ["systemd-detect-virt", "--vm", "--quiet"], capture_output=True, check=False
    )
    if user != "workshop" or virt.returncode != 0:
        raise LocalJujuError("Run bootstrap as the workshop user inside the juju Workshop VM.")
    groups = run_cmd(["id", "-nG"]).stdout.split()
    if "lxd" not in groups:
        raise LocalJujuError(
            "The workshop session is not in the lxd group; start a new workshop session."
        )


def _kubectl(*args: str, input_text: str | None = None, retries: int = 10) -> str:
    last_error = ""
    for attempt in range(1, retries + 1):
        result = subprocess.run(
            ["sudo", "microk8s", "kubectl", *args, "--request-timeout=10s"],
            input=input_text,
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return result.stdout
        last_error = (result.stderr or result.stdout or "").strip()
        if attempt < retries:
            time.sleep(2)
    raise LocalJujuError(f"microk8s kubectl {' '.join(args)} failed: {last_error}")


def _wait_ready(timeout_seconds: int) -> None:
    deadline = time.monotonic() + timeout_seconds
    for attempt in range(1, 16):
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            break
        result = subprocess.run(
            ["sudo", "microk8s", "status", "--wait-ready", "--timeout", str(remaining)],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return
        if attempt < 15:
            time.sleep(2)
    raise LocalJujuError("MicroK8s did not become ready; inspect 'sudo microk8s status'.")


def _addon_status(addon: str) -> str:
    for attempt in range(1, 16):
        result = subprocess.run(
            ["sudo", "microk8s", "status", "--addon", addon],
            text=True,
            capture_output=True,
            check=False,
        )
        output = result.stdout.strip()
        if result.returncode == 0 and output in {"enabled", "disabled"}:
            return output
        if attempt < 15:
            time.sleep(2)
    raise LocalJujuError(
        f"Could not query MicroK8s addon '{addon}'; inspect 'sudo microk8s status'."
    )


def _enable_addon(addon: str, timeout_seconds: int) -> None:
    for attempt in range(1, 4):
        result = subprocess.run(
            ["sudo", "microk8s", "enable", addon], text=True, capture_output=True, check=False
        )
        if result.returncode == 0:
            return
        if attempt < 3:
            _wait_ready(timeout_seconds)
    raise LocalJujuError(
        f"Could not enable MicroK8s addon '{addon}'; inspect 'sudo microk8s status'."
    )


def _pod_pools(timeout_seconds: int) -> str:
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            raw = _kubectl("get", "ippools.crd.projectcalico.org", "-o", "json", retries=1)
            if json.loads(raw).get("items"):
                return raw
        except (LocalJujuError, ValueError):
            pass
        if time.monotonic() >= deadline:
            break
        time.sleep(2)
    raise LocalJujuError(
        "Calico pod address pools did not become available; "
        "inspect 'sudo microk8s kubectl get ippools.crd.projectcalico.org'."
    )


def _collect_network_inputs(timeout_seconds: int) -> tuple[str, str, str, str]:
    routes = run_cmd(["ip", "-j", "-4", "route", "show", "table", "all"]).stdout
    addresses = run_cmd(["ip", "-j", "-4", "address", "show"]).stdout
    pod_pools = _pod_pools(timeout_seconds)
    api_args = run_cmd(["sudo", "cat", "/var/snap/microk8s/current/args/kube-apiserver"]).stdout
    return routes, addresses, pod_pools, api_args


def _ensure_lxd_bridge(config: LocalJujuConfig, timeout_seconds: int) -> tuple[str, str, str]:
    """Initialize a fresh owned lxdbr0 bridge if absent, then verify ownership and non-overlap."""
    state = config.state_dir
    show = subprocess.run(
        ["sudo", "lxc", "network", "show", "lxdbr0"], capture_output=True, check=False
    )
    if show.returncode != 0:
        storages = parse_json(
            run_cmd(["sudo", "lxc", "storage", "list", "--format=json"]).stdout,
            context="lxc storage list",
        )
        networks = parse_json(
            run_cmd(["sudo", "lxc", "network", "list", "--format=json"]).stdout,
            context="lxc network list",
        )
        instances = parse_json(
            run_cmd(["sudo", "lxc", "list", "--all-projects", "--format=json"]).stdout,
            context="lxc list",
        )
        if storages or any(net.get("managed") for net in networks) or instances:
            raise LocalJujuError(
                "LXD is not fresh; refusing to modify existing pools, networks, or instances."
            )
        routes, addresses, pod_pools, api_args = _collect_network_inputs(timeout_seconds)
        bridge_address = select_bridge_subnet(routes, addresses, pod_pools, api_args)
        print(
            "The selected bridge subnet avoids visible guest routes, "
            "not hidden host or VPN routes.",
            file=sys.stderr,
        )
        prefix = bridge_address.rsplit(".", 1)[0]
        dhcp_range = f"{prefix}.2-{prefix}.199"
        vip_range = f"{prefix}.200-{prefix}.254"
        owner = secrets.token_hex(16)
        atomic_write(state / "lxd-owner", f"{owner}\n")
        atomic_write(state / "bridge-address", f"{bridge_address}\n")
        atomic_write(state / "metallb-range", f"{vip_range}\n")

        preseed = (
            "storage_pools:\n"
            "- name: default\n"
            "  driver: dir\n"
            "networks:\n"
            "- name: lxdbr0\n"
            "  type: bridge\n"
            "  config:\n"
            f'    ipv4.address: "{bridge_address}"\n'
            '    ipv4.nat: "true"\n'
            '    ipv4.dhcp: "true"\n'
            f'    ipv4.dhcp.ranges: "{dhcp_range}"\n'
            "    ipv6.address: none\n"
            f'    user.{config.project}-owner: "{owner}"\n'
            "profiles:\n"
            "- name: default\n"
            "  devices:\n"
            "    root:\n"
            "      type: disk\n"
            "      path: /\n"
            "      pool: default\n"
            "    eth0:\n"
            "      type: nic\n"
            "      network: lxdbr0\n"
            "      name: eth0\n"
        )
        run_cmd(["sudo", "lxd", "init", "--preseed"], input_text=preseed)
        _wait_ready(timeout_seconds)

    owner_file = state / "lxd-owner"
    addr_file = state / "bridge-address"
    range_file = state / "metallb-range"
    if not (owner_file.is_file() and addr_file.is_file() and range_file.is_file()):
        raise LocalJujuError(
            f"lxdbr0 exists without ownership records in {state}; inspect LXD before retrying."
        )
    owner = owner_file.read_text(encoding="utf-8").strip()
    bridge_address = addr_file.read_text(encoding="utf-8").strip()
    vip_range = range_file.read_text(encoding="utf-8").strip()
    raw_network = run_cmd(["sudo", "lxc", "query", "/1.0/networks/lxdbr0"]).stdout
    routes, addresses, pod_pools, api_args = _collect_network_inputs(timeout_seconds)
    verify_bridge(
        owner=owner,
        raw_network=raw_network,
        raw_routes=routes,
        raw_addresses=addresses,
        raw_pools=pod_pools,
        api_args=api_args,
        stored_address=bridge_address,
        stored_range=vip_range,
        project=config.project,
    )
    return owner, bridge_address, vip_range


def _enable_addons_sequentially(resources: ResourceConfig) -> None:
    if _addon_status("dns") != "enabled":
        raise LocalJujuError("MicroK8s dns addon is not enabled; inspect 'sudo microk8s status'.")
    for addon in resources.addons:
        if _addon_status(addon) == "disabled":
            _enable_addon(addon, resources.wait_timeout_seconds)
            _wait_ready(resources.wait_timeout_seconds)
        workload = _ADDON_WORKLOADS.get(addon)
        if workload is not None:
            run_cmd(
                [
                    "sudo",
                    "microk8s",
                    "kubectl",
                    "rollout",
                    "status",
                    *workload,
                    f"--timeout={resources.wait_timeout_seconds}s",
                ]
            )
    # Always verify CoreDNS rollout as well.
    run_cmd(
        [
            "sudo",
            "microk8s",
            "kubectl",
            "rollout",
            "status",
            *_ADDON_WORKLOADS["dns"],
            f"--timeout={resources.wait_timeout_seconds}s",
        ]
    )


def _ensure_metallb_manifest(config: LocalJujuConfig) -> Path:
    """Download the pinned MetalLB manifest if missing and verify its SHA256 digest."""
    manifest = config.state_dir / f"metallb-{config.metallb.version}.yaml"
    expected_sha = config.metallb.sha256.lower()
    if not manifest.is_file():
        try:
            with urllib.request.urlopen(config.metallb.url, timeout=30) as response:
                data = response.read()
        except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
            raise LocalJujuError(
                f"Failed to download MetalLB manifest from {config.metallb.url}: {error}"
            ) from error
        if hashlib.sha256(data).hexdigest() != expected_sha:
            raise LocalJujuError("Downloaded MetalLB manifest checksum mismatch.")
        atomic_write(manifest, data)

    if sha256_file(manifest) != expected_sha:
        raise LocalJujuError(
            f"MetalLB manifest checksum mismatch: {manifest}; remove or inspect it before retrying."
        )
    return manifest


def _ensure_metallb(config: LocalJujuConfig, owner: str, vip_range: str, timeout: int) -> None:
    """Apply MetalLB, wait for rollouts, verify pool ownership, and bind L2 to lxdbr0."""
    manifest = _ensure_metallb_manifest(config)

    _kubectl("apply", "-f", str(manifest))
    run_cmd(
        [
            "sudo",
            "microk8s",
            "kubectl",
            "wait",
            "--for=condition=Established",
            "--timeout=120s",
            "crd/ipaddresspools.metallb.io",
            "crd/l2advertisements.metallb.io",
        ]
    )
    run_cmd(
        [
            "sudo",
            "microk8s",
            "kubectl",
            "rollout",
            "status",
            "deployment/controller",
            "-n",
            "metallb-system",
            f"--timeout={timeout}s",
        ]
    )
    run_cmd(
        [
            "sudo",
            "microk8s",
            "kubectl",
            "rollout",
            "status",
            "daemonset/speaker",
            "-n",
            "metallb-system",
            f"--timeout={timeout}s",
        ]
    )

    for resource in ("ipaddresspool", "l2advertisement"):
        raw = _kubectl(
            "get",
            f"{resource}/{config.project}",
            "-n",
            "metallb-system",
            "-o",
            "json",
            "--ignore-not-found",
        ).strip()
        if raw:
            existing_owner = (
                parse_json(raw, context=f"MetalLB {resource}")
                .get("metadata", {})
                .get("annotations", {})
                .get("local-juju/owner")
            )
            if existing_owner != owner:
                raise LocalJujuError(
                    f"MetalLB {resource}/{config.project} does not match "
                    f"{config.state_dir / 'lxd-owner'}; refusing to overwrite it."
                )

    metallb_config = json.dumps(
        {
            "apiVersion": "v1",
            "kind": "List",
            "items": [
                {
                    "apiVersion": "metallb.io/v1beta1",
                    "kind": "IPAddressPool",
                    "metadata": {
                        "name": config.project,
                        "namespace": "metallb-system",
                        "annotations": {"local-juju/owner": owner},
                    },
                    "spec": {"addresses": [vip_range]},
                },
                {
                    "apiVersion": "metallb.io/v1beta1",
                    "kind": "L2Advertisement",
                    "metadata": {
                        "name": config.project,
                        "namespace": "metallb-system",
                        "annotations": {"local-juju/owner": owner},
                    },
                    "spec": {"ipAddressPools": [config.project], "interfaces": ["lxdbr0"]},
                },
            ],
        }
    )
    _kubectl("apply", "-f", "-", input_text=metallb_config, retries=30)


def validate_kubeconfig_json(kube_json: str) -> tuple[str, str, int, str]:
    """Validate kubeconfig advertises a non-loopback IPv4 HTTPS endpoint with embedded CA."""
    try:
        cluster = json.loads(kube_json)["clusters"][0]["cluster"]
        server = cluster["server"]
        ep = urlsplit(server)
        host = ipaddress.IPv4Address(ep.hostname)
        ca = cluster["certificate-authority-data"]
        base64.b64decode(ca, validate=True)
        if ep.scheme != "https" or host.is_loopback or host.is_unspecified or not ca:
            raise ValueError("invalid endpoint")
        return server, str(host), ep.port or 443, ca
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise LocalJujuError(
            "MicroK8s kubeconfig must advertise a non-loopback IPv4 HTTPS endpoint "
            "with an embedded CA"
        ) from error


def _ensure_kubeconfig(config: LocalJujuConfig) -> tuple[str, str, int, str]:
    kubeconfig = config.kubeconfig
    created = not kubeconfig.is_file()
    if created:
        atomic_write(kubeconfig, run_cmd(["sudo", "microk8s", "config"]).stdout)
    try:
        kube_json = run_cmd(
            [
                "sudo",
                "microk8s",
                "kubectl",
                "--kubeconfig",
                str(kubeconfig),
                "config",
                "view",
                "--raw",
                "--minify",
                "-o",
                "json",
            ]
        ).stdout
        endpoint, api_host, api_port, ca_data = validate_kubeconfig_json(kube_json)
    except BaseException:
        if created:
            kubeconfig.unlink(missing_ok=True)
        raise
    _kubectl("--kubeconfig", str(kubeconfig), "get", "nodes")
    return endpoint, api_host, api_port, ca_data


def _apply_controller_memory_limit(controller: str, limit: str) -> None:
    if not limit:
        return
    status = parse_json(
        run_cmd(["juju", "status", "-m", f"{controller}:controller", "--format=json"]).stdout,
        context="juju status",
    )
    instance_id = ((status.get("machines") or {}).get("0") or {}).get("instance-id")
    if isinstance(instance_id, str) and instance_id:
        run_cmd(["sudo", "lxc", "config", "set", instance_id, "limits.memory", limit])


def _ensure_controller(config: LocalJujuConfig, resources: ResourceConfig) -> None:
    """Bootstrap or verify the owned localhost Juju controller and apply its memory limit."""
    controller = config.juju.controller
    state = config.state_dir
    controller_file = state / "controller"
    owner_file = state / "terraform-owner"

    controllers = parse_json(
        run_cmd(["juju", "controllers", "--format=json"]).stdout, context="juju controllers"
    )
    controller_uuid = (controllers.get("controllers") or {}).get(controller, {}).get("uuid")
    if not controller_uuid:
        if controller_file.is_file():
            raise LocalJujuError(
                f"Recorded controller is missing from Juju; inspect 'juju controllers' "
                f"and {controller_file}."
            )
        bootstrap_cmd = ["juju", "bootstrap", "localhost", controller]
        if resources.controller_constraints:
            bootstrap_cmd.extend(["--bootstrap-constraints", resources.controller_constraints])
        run_cmd(bootstrap_cmd, capture=False)
        controllers = parse_json(
            run_cmd(["juju", "controllers", "--format=json"]).stdout, context="juju controllers"
        )
        controller_uuid = (controllers.get("controllers") or {}).get(controller, {}).get("uuid")
        if not controller_uuid:
            raise LocalJujuError(f"Could not read UUID for newly bootstrapped '{controller}'.")
        atomic_write(controller_file, f"{controller_uuid}\n")
        if not owner_file.is_file():
            atomic_write(owner_file, "unclaimed\n")
    else:
        if (
            not controller_file.is_file()
            or controller_file.read_text(encoding="utf-8").strip() != controller_uuid
        ):
            raise LocalJujuError(
                f"Controller '{controller}' does not match {controller_file}; refusing to adopt it."
            )

    _apply_controller_memory_limit(controller, resources.controller_memory_limit)
    run_cmd(["juju", "switch", f"{controller}:controller"])
    run_cmd(["juju", "status", "-m", f"{controller}:controller"])


def _register_k8s_cloud(
    config: LocalJujuConfig,
    resources: ResourceConfig,
    endpoint: str,
    api_host: str,
    api_port: int,
    ca_data: str,
) -> None:
    """Probe MicroK8s TLS from controller machine 0 and register/verify the K8s cloud."""
    controller = config.juju.controller
    cloud = config.juju.cloud

    tls_probe = (
        "import base64, socket, ssl, sys\n"
        "host, port, ca_data = sys.argv[1:]\n"
        "ctx = ssl.create_default_context(cadata=base64.b64decode(ca_data).decode())\n"
        "with socket.create_connection((host, int(port)), timeout=10) as conn:\n"
        "    with ctx.wrap_socket(conn, server_hostname=host):\n"
        "        pass\n"
    )
    probe = subprocess.run(
        [
            "juju",
            "ssh",
            "-m",
            f"{controller}:controller",
            "0",
            f"python3 - {api_host} {api_port} {ca_data}",
        ],
        input=tls_probe,
        text=True,
        capture_output=True,
        check=False,
    )
    if probe.returncode != 0:
        detail = probe.stderr.strip()
        suffix = f": {detail}" if detail else ""
        raise LocalJujuError(
            f"Controller cannot reach and verify the MicroK8s API at {endpoint}{suffix}."
        )

    kubeconfig_text = config.kubeconfig.read_text(encoding="utf-8")
    storage_args = (
        ["--storage", "microk8s-hostpath"] if "hostpath-storage" in resources.addons else []
    )
    for target in ("client", "controller"):
        target_args = ["--client"] if target == "client" else ["--controller", controller]
        clouds = (
            parse_json(
                run_cmd(["juju", "clouds", *target_args, "--all", "--format=json"]).stdout,
                context="juju clouds",
            )
            or {}
        )
        if cloud not in clouds:
            run_cmd(
                ["juju", "add-k8s", cloud, *target_args, *storage_args],
                input_text=kubeconfig_text,
            )
        shown = parse_json(
            run_cmd(["juju", "show-cloud", cloud, *target_args, "--format=json"]).stdout,
            context="juju show-cloud",
        )
        cloud_info = shown[0] if isinstance(shown, list) and shown else {}
        endpoint_ok = cloud_info.get("endpoint") == endpoint
        region_ok = target == "client" or "localhost" in (cloud_info.get("regions") or {})
        if not (endpoint_ok and region_ok):
            raise LocalJujuError(
                f"Cloud '{cloud}' on {target} does not match {endpoint} "
                "(and localhost region on controller)."
            )

    creds = parse_json(
        run_cmd(["juju", "credentials", cloud, "--controller", controller, "--format=json"]).stdout,
        context="juju credentials",
    )
    cloud_creds = ((creds.get("controller-credentials") or {}).get(cloud) or {}).get(
        "cloud-credentials"
    ) or {}
    if cloud not in cloud_creds:
        raise LocalJujuError(f"Controller has no '{cloud}' credential required by Terraform.")


def run_bootstrap(
    config: LocalJujuConfig,
    *,
    min_memory_mb: int | None = None,
    controller_constraints: str | None = None,
    controller_memory_limit: str | None = None,
    wait_timeout_seconds: int | None = None,
    skip_memory_check: bool = False,
) -> None:
    """Bootstrap LXD, MicroK8s, MetalLB, and Juju inside the Workshop VM."""
    _check_guest_guards()
    resources = ResourceConfig(
        min_memory_mb=0
        if skip_memory_check
        else (config.resources.min_memory_mb if min_memory_mb is None else min_memory_mb),
        controller_constraints=(
            config.resources.controller_constraints
            if controller_constraints is None
            else controller_constraints
        ),
        controller_memory_limit=(
            config.resources.controller_memory_limit
            if controller_memory_limit is None
            else controller_memory_limit
        ),
        wait_timeout_seconds=(
            config.resources.wait_timeout_seconds
            if wait_timeout_seconds is None
            else wait_timeout_seconds
        ),
        addons=config.resources.addons,
    )
    check_memory(resources.min_memory_mb)

    with StateLock(config.state_dir / "lock", busy_message="Bootstrap is already running."):
        _wait_ready(resources.wait_timeout_seconds)
        run_cmd(["sudo", "lxd", "waitready", "--timeout=120"])
        owner, _bridge_address, vip_range = _ensure_lxd_bridge(
            config, resources.wait_timeout_seconds
        )
        _enable_addons_sequentially(resources)
        _ensure_metallb(config, owner, vip_range, resources.wait_timeout_seconds)
        endpoint, api_host, api_port, ca_data = _ensure_kubeconfig(config)
        _ensure_controller(config, resources)
        _register_k8s_cloud(config, resources, endpoint, api_host, api_port, ca_data)
        print("Juju bootstrap complete. Terraform creates the application models.")
