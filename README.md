# workshop-local-juju

Unopinionated, stdlib-only Python 3.12 CLI and Workshop SDK for bootstrapping and deploying local Juju + MicroK8s + Terraform stacks inside an isolated Workshop VM.

## What it provides

- **Reusable Workshop SDK** (`workshop/juju-tools/`): disables background `apt-daily*` / `snap refresh`, installs pinned `lxd` (`6/stable`), `microk8s` (`1.32/stable`), `juju` (`3.6/stable`), `terraform`, `skopeo`, `nftables`, and installs `workshop-local-juju`.
- **`bootstrap`**: checks guest memory, selects a collision-free `/24` in `172.16.0.0/12` for `lxdbr0` (`.2–.199` DHCP, `.200–.254` MetalLB), enables configured MicroK8s addons one-by-one, installs pinned SHA256-verified MetalLB bound strictly to `interfaces: ["lxdbr0"]`, validates a non-loopback kubeconfig, bootstraps a `localhost` Juju controller with optional memory constraints/limits, and registers the `mk8s` cloud.
- **`plan` / `deploy`**: locks guest state (`flock`), blocks `TF_*`/`JUJU_*` overrides, binds `terraform.tfstate` to the bootstrapped controller UUID, hashes local `.rock` files into `sha256-<hash>` tags, prompts for `yes`, pushes only changed rocks via `skopeo`, and applies the exact saved plan.
- **`status`**: prints `juju models`, configured model statuses, and runs an optional project-owned `hooks.post_status` command.
- **`access` / `access --proxy`**: configures owned, non-persistent `nftables` forwarding for `curl --resolve`, or releases the lock and serves a local HTTP→HTTPS SNI/CA-verified browser proxy without modifying host DNS or CA trust.
- **`stage-charm`**: stages a local `.charm` under `$HOME` (for Juju's confined snap), runs `juju deploy` or `juju refresh`, and cleans up while preserving exit codes.
- **`sync`**: manually pushes a local source directory into a running K8s workload container (streaming via `microk8s kubectl exec` to avoid `juju` snap confinement and `sh`-less bare rocks) and restarts its Pebble service without rebuilding rocks.

## Configuration (`local-juju.toml`)

No directory layout (`services/`, `terraform/`, etc.) is assumed. Put a `local-juju.toml` at your repository root (or pass `--config path/to/file.toml`):

```toml
project = "my-app"

[juju]
controller = "jaas-local"
cloud = "mk8s"
status_models = ["app"]

[terraform]
dir = "infra/terraform"
workspace = "default"
charm_paths_var = "charm_paths"
charm_resources_var = "charm_resources"

[registry]
address = "localhost:32000"

[metallb]
version = "v0.14.9"
# url = "https://..."                   # optional override (requires sha256)
# sha256 = "<64-char hex digest>"       # required if version or url is changed

[resources]
min_memory_mb = 4096
controller_constraints = "mem=1024M"
controller_memory_limit = "2GiB"
wait_timeout_seconds = 600
addons = ["hostpath-storage", "rbac", "metrics-server", "registry", "ingress"]

[access]
nft_table = "my_app_local_access"
proxy_base_port = 8080

[access.outputs]
vm_ip = "vm_ip"
haproxy_ip = "haproxy_ip"
ports = "ports"
hostnames = "hostnames"
ca_certificate = "ca_certificate"

[hooks]
post_status = "python3 scripts/check_stack.py"

[[artifacts]]
name = "web"
rock = "build/my-web_*_amd64.rock"      # exact path or glob
charm = "build/my-web_amd64.charm"
image = "my-web"                        # optional, defaults to name
select = "single"                       # "single" (default) or "latest" (newest mtime)

[[sync]]
name = "web"                            # target name passed to `workshop-local-juju sync <name>`
model = "app"                           # Juju model (and K8s namespace) where the app runs
app = "web"                             # optional, defaults to name
container = "app"                       # workload container name inside the pod
source = "services/web/my_web"          # relative to repo root
remote_dir = "/app/my_web"              # absolute path (>=2 levels below '/')
service = "fastapi"                     # optional Pebble service to restart after sync
```

## Resource limits & low-memory machines

If `bootstrap` runs low on RAM:
1. Adjust VM sizing in your repo's `.workshop/juju.yaml` (`cpus`, `memory`, `disk`).
2. Tune `[resources]` in `local-juju.toml`, or override per-run via environment variables or CLI flags:
   - `WORKSHOP_LOCAL_JUJU_MIN_MEMORY_MB` / `--min-memory-mb` (or `--skip-memory-check`)
   - `WORKSHOP_LOCAL_JUJU_CONTROLLER_CONSTRAINTS` / `--controller-constraints` (e.g. `"mem=1024M"`)
   - `WORKSHOP_LOCAL_JUJU_CONTROLLER_MEMORY_LIMIT` / `--controller-memory-limit` (e.g. `"2GiB"`)
   - `WORKSHOP_LOCAL_JUJU_WAIT_TIMEOUT` / `--wait-timeout`
   - Omit unused MicroK8s addons in `resources.addons` (addons are always enabled sequentially, one rollout at a time).

## Example `.workshop/juju.yaml`

```yaml
name: juju
base: ubuntu@24.04
runtime: lxd-vm
cpus: 6
memory: 8GiB
disk: 50GiB
sdks:
  - name: project-juju-tools
actions:
  bootstrap: |
    cd /project
    workshop-local-juju bootstrap "$@"
  plan: |
    cd /project
    workshop-local-juju plan "$@"
  deploy: |
    cd /project
    workshop-local-juju deploy "$@"
  status: |
    cd /project
    workshop-local-juju status "$@"
  access: |
    cd /project
    workshop-local-juju access "$@"
  sync: |
    cd /project
    workshop-local-juju sync "$@"
```
