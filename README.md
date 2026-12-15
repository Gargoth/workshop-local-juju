# workshop-local-juju

A CLI and Workshop SDK for bootstrapping and deploying local Juju, MicroK8s, and Terraform stacks inside a Workshop VM.

## What it provides

- **Workshop SDK (`workshop/juju-tools/`)**: prepares an Ubuntu 24.04 VM with LXD, MicroK8s, Juju, Terraform, and this CLI.
- **`bootstrap`**: sets up LXD, MicroK8s, MetalLB, and a local Juju controller so your VM is ready for deployments.
- **`plan` / `deploy`**: previews and applies your Terraform stack, automatically uploading any changed local `.rock` images and passing local `.charm` paths into Terraform.
- **`status`**: shows your Juju models and application statuses, then runs an optional custom check command.
- **`access` / `access --proxy`**: exposes your deployed apps to the host for `curl`, or starts a local browser proxy so you can open HTTPS endpoints without editing host DNS or CA certificates.
- **`stage-charm`**: deploys or refreshes a local `.charm` file directly into a Juju model.
- **`sync`**: copies local source code straight into a running workload container and restarts its service so you can iterate without rebuilding rocks (pass `--no-restart` to skip the restart).

## Quick start

1. Add `workshop/juju-tools/` to your Workshop config (see `.workshop/juju.yaml` below).
2. Create a `local-juju.toml` at your repo root — only `project` is required:
   ```toml
   project = "my-app"
   ```
3. Run `bootstrap`, then `plan` / `deploy`, and use `status`, `access`, or `sync` as needed. Run `workshop-local-juju <command> --help` for flags.

## Versioning

`workshop/juju-tools/hooks/setup-base` installs the moving `v0` tag by default, so rebuilding a base image picks up compatible `v0.x` fixes and additive features without breaking existing configs. To freeze on an exact release, set `WORKSHOP_LOCAL_JUJU_REF=v0.1.0` when building the SDK.

## Configuration (`local-juju.toml`)

No directory layout is assumed. Put `local-juju.toml` at your repo root (or pass `--config path/to/file.toml`). Only `project` is required; every other key is optional and falls back to the defaults below (non-default examples are noted):

```toml
project = "my-app"

[juju]
controller = "jaas-local"
cloud = "mk8s"
status_models = ["app"]                   # example; default is []

[terraform]
dir = "infra/terraform"                   # example; default is "."
workspace = "default"
charm_paths_var = "charm_paths"
charm_resources_var = "charm_resources"

[registry]
address = "localhost:32000"

[metallb]
version = "v0.14.9"
# url = "https://..."                     # optional override (requires sha256)
# sha256 = "<64-char hex digest>"         # required if version or url is changed

[resources]
min_memory_mb = 4096
controller_constraints = "mem=1024M"      # example; default is ""
controller_memory_limit = "2GiB"          # example; default is ""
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
post_status = "python3 scripts/check_stack.py"  # example; default is unset

[[artifacts]]
name = "web"
rock = "build/my-web_*_amd64.rock"        # exact path or glob
charm = "build/my-web_amd64.charm"
image = "my-web"                          # optional, defaults to name
select = "single"                         # "single" (default) or "latest" (newest mtime)

[[sync]]
name = "web"                              # target name for `workshop-local-juju sync <name>`
model = "app"
app = "web"                               # optional, defaults to name
container = "app"
source = "services/web/my_web"            # relative to repo root
remote_dir = "/app/my_web"                # absolute path (>=2 levels below '/')
service = "fastapi"                       # optional Pebble service to restart after sync
```

## Resource limits and low-memory machines

If `bootstrap` runs low on RAM:
1. Adjust VM sizing in `.workshop/juju.yaml` (`cpus`, `memory`, `disk`).
2. Tune `[resources]` in `local-juju.toml`, or override per-run via environment variables or CLI flags:
   - `WORKSHOP_LOCAL_JUJU_MIN_MEMORY_MB` / `--min-memory-mb` (or `--skip-memory-check`)
   - `WORKSHOP_LOCAL_JUJU_CONTROLLER_CONSTRAINTS` / `--controller-constraints` (e.g. `"mem=1024M"`)
   - `WORKSHOP_LOCAL_JUJU_CONTROLLER_MEMORY_LIMIT` / `--controller-memory-limit` (e.g. `"2GiB"`)
   - `WORKSHOP_LOCAL_JUJU_WAIT_TIMEOUT` / `--wait-timeout`
   - Omit unused MicroK8s addons in `resources.addons`.

## Example `.workshop/juju.yaml`

```yaml
name: juju
base: ubuntu@24.04
runtime: lxd-vm
cpus: 6
memory: 8GiB
disk: 50GiB
sdks:
  - name: juju-tools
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
