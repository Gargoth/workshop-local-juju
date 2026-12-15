"""Load and validate unopinionated local-juju.toml configuration."""

from __future__ import annotations

import os
import posixpath
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

DEFAULT_CONFIG_FILE = "local-juju.toml"
DEFAULT_METALLB_VERSION = "v0.14.9"
DEFAULT_METALLB_URL = (
    f"https://raw.githubusercontent.com/metallb/metallb/{DEFAULT_METALLB_VERSION}"
    "/config/manifests/metallb-native.yaml"
)
DEFAULT_METALLB_SHA256 = "951065e85692aa106f1bb5d5a487d9306154923a794ab1d82122881cbaf588e4"
DEFAULT_ADDONS: tuple[str, ...] = (
    "hostpath-storage",
    "rbac",
    "metrics-server",
    "registry",
    "ingress",
)

_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]*$")
_OCI_IMAGE_RE = re.compile(r"^[a-z0-9]+(?:[._/-][a-z0-9]+)*$")
_NFT_TABLE_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_MEMORY_LIMIT_RE = re.compile(r"^[1-9][0-9]*(?:MiB|GiB|MB|GB|M|G|%)$")


def _default_nft_table(project: str) -> str:
    table = f"{project.replace('-', '_')}_local_access"
    return f"p_{table}" if table[0].isdigit() else table


class ConfigError(ValueError):
    """Raised when local-juju.toml or its overrides are invalid."""


def _reject_unknown_keys(section: str, data: dict[str, object], allowed: set[str]) -> None:
    extra = sorted(set(data) - allowed)
    if extra:
        raise ConfigError(f"Unknown keys in [{section}]: {', '.join(extra)}")


def _require_table(
    data: dict[str, object], key: str, allowed: set[str], *, section: str | None = None
) -> dict[str, object]:
    label = section or key
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{label}] must be a table")
    _reject_unknown_keys(label, value, allowed)
    return value


def _require_str(
    section: str, data: dict[str, object], key: str, default: str | None = None
) -> str:
    if key not in data:
        if default is not None:
            return default
        raise ConfigError(f"Missing required key '{key}' in [{section}]")
    value = data[key]
    if not isinstance(value, str):
        raise ConfigError(f"Key '{key}' in [{section}] must be a string")
    return value


def _optional_str(section: str, data: dict[str, object], key: str) -> str | None:
    if key not in data or data[key] is None:
        return None
    value = data[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Key '{key}' in [{section}] must be a non-empty string")
    return value.strip()


def _require_int(section: str, data: dict[str, object], key: str, default: int) -> int:
    if key not in data:
        return default
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"Key '{key}' in [{section}] must be an integer")
    return value


def _require_str_list(
    section: str, data: dict[str, object], key: str, default: tuple[str, ...]
) -> tuple[str, ...]:
    if key not in data:
        return default
    value = data[key]
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise ConfigError(f"Key '{key}' in [{section}] must be a list of non-empty strings")
    return tuple(value)


@dataclass(frozen=True)
class JujuConfig:
    """Juju controller, cloud, and status model names."""

    controller: str = "jaas-local"
    cloud: str = "mk8s"
    status_models: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _IDENT_RE.fullmatch(self.controller):
            raise ConfigError(f"Invalid juju.controller: {self.controller!r}")
        if not _IDENT_RE.fullmatch(self.cloud):
            raise ConfigError(f"Invalid juju.cloud: {self.cloud!r}")
        for model in self.status_models:
            if not _IDENT_RE.fullmatch(model):
                raise ConfigError(f"Invalid model name in juju.status_models: {model!r}")


@dataclass(frozen=True)
class TerraformConfig:
    """Terraform directory, workspace, and optional variable names for local artifacts."""

    dir: str = "."
    workspace: str = "default"
    charm_paths_var: str = "charm_paths"
    charm_resources_var: str = "charm_resources"

    def __post_init__(self) -> None:
        if not self.dir or Path(self.dir).is_absolute():
            raise ConfigError("terraform.dir must be a non-empty relative path")
        if not _IDENT_RE.fullmatch(self.workspace):
            raise ConfigError(f"Invalid terraform.workspace: {self.workspace!r}")
        if not _IDENT_RE.fullmatch(self.charm_paths_var):
            raise ConfigError(f"Invalid terraform.charm_paths_var: {self.charm_paths_var!r}")
        if not _IDENT_RE.fullmatch(self.charm_resources_var):
            raise ConfigError(
                f"Invalid terraform.charm_resources_var: {self.charm_resources_var!r}"
            )


@dataclass(frozen=True)
class RegistryConfig:
    """Local OCI registry address inside MicroK8s."""

    address: str = "localhost:32000"

    def __post_init__(self) -> None:
        if not self.address or any(ch.isspace() for ch in self.address):
            raise ConfigError(f"Invalid registry.address: {self.address!r}")


@dataclass(frozen=True)
class MetalLBConfig:
    """Pinned upstream MetalLB manifest version, URL, and SHA256."""

    version: str = DEFAULT_METALLB_VERSION
    url: str = DEFAULT_METALLB_URL
    sha256: str = DEFAULT_METALLB_SHA256

    def __post_init__(self) -> None:
        if not self.version or not self.url.startswith("https://"):
            raise ConfigError("metallb.version and https:// metallb.url are required")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", self.sha256):
            raise ConfigError("metallb.sha256 must be a 64-character hex SHA256 digest")


@dataclass(frozen=True)
class ResourceConfig:
    """Resource limits and bootstrap pacing to avoid OOM on constrained machines."""

    min_memory_mb: int = 4096
    controller_constraints: str = ""
    controller_memory_limit: str = ""
    wait_timeout_seconds: int = 600
    addons: tuple[str, ...] = DEFAULT_ADDONS

    def __post_init__(self) -> None:
        if self.min_memory_mb < 0:
            raise ConfigError("resources.min_memory_mb must be >= 0")
        if self.wait_timeout_seconds < 30:
            raise ConfigError("resources.wait_timeout_seconds must be >= 30")
        if self.controller_memory_limit and not _MEMORY_LIMIT_RE.fullmatch(
            self.controller_memory_limit
        ):
            raise ConfigError(
                "resources.controller_memory_limit must look like '2GiB', '1536MiB', or '50%'"
            )


@dataclass(frozen=True)
class AccessOutputsConfig:
    """Terraform output names consumed by the access command."""

    vm_ip: str = "vm_ip"
    haproxy_ip: str = "haproxy_ip"
    ports: str = "ports"
    hostnames: str = "hostnames"
    ca_certificate: str = "ca_certificate"

    def __post_init__(self) -> None:
        for attr in ("vm_ip", "haproxy_ip", "ports", "hostnames", "ca_certificate"):
            value = getattr(self, attr)
            if not _IDENT_RE.fullmatch(value):
                raise ConfigError(f"Invalid access.outputs.{attr}: {value!r}")


@dataclass(frozen=True)
class AccessConfig:
    """Local nftables forwarding and HTTP->HTTPS browser proxy settings."""

    nft_table: str
    proxy_base_port: int = 8080
    outputs: AccessOutputsConfig = field(default_factory=AccessOutputsConfig)

    def __post_init__(self) -> None:
        if not _NFT_TABLE_RE.fullmatch(self.nft_table):
            raise ConfigError(f"Invalid access.nft_table: {self.nft_table!r}")
        if not 1 <= self.proxy_base_port <= 65535:
            raise ConfigError("access.proxy_base_port must be between 1 and 65535")


@dataclass(frozen=True)
class ArtifactConfig:
    """One local charm and/or rock artifact passed to Terraform."""

    name: str
    rock: str | None = None
    charm: str | None = None
    image: str | None = None
    select: str = "single"  # "single" fails on >1 glob match; "latest" picks newest mtime.

    def __post_init__(self) -> None:
        if not _IDENT_RE.fullmatch(self.name):
            raise ConfigError(f"Invalid artifact name: {self.name!r}")
        if self.rock is None and self.charm is None:
            raise ConfigError(f"Artifact '{self.name}' must define 'rock', 'charm', or both")
        if self.rock is not None and Path(self.rock).is_absolute():
            raise ConfigError(f"Artifact '{self.name}' rock path must be relative to project root")
        if self.charm is not None and Path(self.charm).is_absolute():
            raise ConfigError(f"Artifact '{self.name}' charm path must be relative to project root")
        if self.image is not None and not _OCI_IMAGE_RE.fullmatch(self.image):
            raise ConfigError(f"Invalid artifact image name: {self.image!r}")
        if self.select not in {"single", "latest"}:
            raise ConfigError(f"Invalid artifact select mode: {self.select!r}")

    @property
    def image_name(self) -> str:
        return self.image or self.name


@dataclass(frozen=True)
class SyncTargetConfig:
    """One local source directory synced into a running K8s workload container."""

    name: str
    model: str
    container: str
    source: str
    remote_dir: str
    app: str | None = None
    service: str | None = None

    def __post_init__(self) -> None:
        for attr in ("name", "model", "container", "app", "service"):
            value = getattr(self, attr)
            if value is not None and not _IDENT_RE.fullmatch(value):
                raise ConfigError(
                    f"Sync target '{self.name}' has invalid {attr}: {value!r}"
                    if attr != "name"
                    else f"Invalid sync target name: {value!r}"
                )

        source_path = Path(self.source)
        if not self.source or source_path.is_absolute() or ".." in source_path.parts:
            raise ConfigError(
                f"Sync target '{self.name}' source must be a relative path without '..'"
            )

        if self.remote_dir.startswith("//"):
            raise ConfigError(f"Sync target '{self.name}' remote_dir must start with a single '/'")
        raw_remote = PurePosixPath(self.remote_dir)
        if not raw_remote.is_absolute() or ".." in raw_remote.parts:
            raise ConfigError(
                f"Sync target '{self.name}' remote_dir must be an absolute path without '..'"
            )
        normalized_remote = posixpath.normpath(self.remote_dir)
        if len(PurePosixPath(normalized_remote).parts) < 3:
            raise ConfigError(
                f"Sync target '{self.name}' remote_dir must be at least two levels below '/'"
            )
        object.__setattr__(self, "remote_dir", normalized_remote)

    @property
    def app_name(self) -> str:
        return self.app or self.name


@dataclass(frozen=True)
class HooksConfig:
    """Optional project-owned shell hooks."""

    post_status: str | None = None


@dataclass(frozen=True)
class LocalJujuConfig:
    """Validated configuration for a repository using workshop-local-juju."""

    project: str
    root: Path
    juju: JujuConfig = field(default_factory=JujuConfig)
    terraform: TerraformConfig = field(default_factory=TerraformConfig)
    registry: RegistryConfig = field(default_factory=RegistryConfig)
    metallb: MetalLBConfig = field(default_factory=MetalLBConfig)
    resources: ResourceConfig = field(default_factory=ResourceConfig)
    access: AccessConfig | None = None
    artifacts: tuple[ArtifactConfig, ...] = ()
    sync: tuple[SyncTargetConfig, ...] = ()
    hooks: HooksConfig = field(default_factory=HooksConfig)

    def __post_init__(self) -> None:
        if not _PROJECT_RE.fullmatch(self.project):
            raise ConfigError(
                f"Invalid project name {self.project!r}; use lowercase letters, digits, and hyphens"
            )
        names = [artifact.name for artifact in self.artifacts]
        if len(names) != len(set(names)):
            raise ConfigError("Duplicate artifact names in [[artifacts]]")
        sync_names = [target.name for target in self.sync]
        if len(sync_names) != len(set(sync_names)):
            raise ConfigError("Duplicate sync target names in [[sync]]")

    @property
    def state_dir(self) -> Path:
        return Path.home() / ".local" / "state" / f"{self.project}-juju"

    @property
    def kubeconfig(self) -> Path:
        return Path.home() / ".kube" / f"{self.project}-microk8s"

    @property
    def terraform_dir(self) -> Path:
        return (self.root / self.terraform.dir).resolve()

    @property
    def terraform_state_path(self) -> Path:
        if self.terraform.workspace == "default":
            return self.terraform_dir / "terraform.tfstate"
        return (
            self.terraform_dir
            / "terraform.tfstate.d"
            / self.terraform.workspace
            / "terraform.tfstate"
        )

    @property
    def resolved_access(self) -> AccessConfig:
        if self.access is not None:
            return self.access
        return AccessConfig(nft_table=_default_nft_table(self.project))

    @property
    def nft_owner_comment(self) -> str:
        return f"{self.project} local juju access"


def _parse_env_int(name: str, fallback: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return fallback
    try:
        return int(raw)
    except ValueError as error:
        raise ConfigError(f"Environment variable {name} must be an integer, got {raw!r}") from error


def _parse_env_str(name: str, fallback: str) -> str:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return fallback
    return raw.strip()


def load_config(config_path: Path | None = None) -> LocalJujuConfig:
    """Load local-juju.toml and apply explicit resource environment overrides."""
    path = (config_path or Path(DEFAULT_CONFIG_FILE)).resolve()
    if not path.is_file():
        raise ConfigError(f"Configuration file not found: {path}")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"Could not parse {path}: {error}") from error

    _reject_unknown_keys(
        "root",
        raw,
        {
            "project",
            "juju",
            "terraform",
            "registry",
            "metallb",
            "resources",
            "access",
            "artifacts",
            "sync",
            "hooks",
        },
    )
    project = _require_str("root", raw, "project")

    juju_raw = _require_table(raw, "juju", {"controller", "cloud", "status_models"})
    juju = JujuConfig(
        controller=_require_str("juju", juju_raw, "controller", "jaas-local"),
        cloud=_require_str("juju", juju_raw, "cloud", "mk8s"),
        status_models=_require_str_list("juju", juju_raw, "status_models", ()),
    )

    tf_raw = _require_table(
        raw, "terraform", {"dir", "workspace", "charm_paths_var", "charm_resources_var"}
    )
    terraform = TerraformConfig(
        dir=_require_str("terraform", tf_raw, "dir", "."),
        workspace=_require_str("terraform", tf_raw, "workspace", "default"),
        charm_paths_var=_require_str("terraform", tf_raw, "charm_paths_var", "charm_paths"),
        charm_resources_var=_require_str(
            "terraform", tf_raw, "charm_resources_var", "charm_resources"
        ),
    )

    reg_raw = _require_table(raw, "registry", {"address"})
    registry = RegistryConfig(
        address=_require_str("registry", reg_raw, "address", "localhost:32000")
    )

    mlb_raw = _require_table(raw, "metallb", {"version", "url", "sha256"})
    version = _require_str("metallb", mlb_raw, "version", DEFAULT_METALLB_VERSION)
    default_url = (
        f"https://raw.githubusercontent.com/metallb/metallb/{version}"
        "/config/manifests/metallb-native.yaml"
    )
    if (version != DEFAULT_METALLB_VERSION or "url" in mlb_raw) and "sha256" not in mlb_raw:
        raise ConfigError(
            "metallb.sha256 is required when customizing metallb.version or metallb.url"
        )
    metallb = MetalLBConfig(
        version=version,
        url=_require_str("metallb", mlb_raw, "url", default_url),
        sha256=_require_str("metallb", mlb_raw, "sha256", DEFAULT_METALLB_SHA256),
    )

    res_raw = _require_table(
        raw,
        "resources",
        {
            "min_memory_mb",
            "controller_constraints",
            "controller_memory_limit",
            "wait_timeout_seconds",
            "addons",
        },
    )
    resources = ResourceConfig(
        min_memory_mb=_parse_env_int(
            "WORKSHOP_LOCAL_JUJU_MIN_MEMORY_MB",
            _require_int("resources", res_raw, "min_memory_mb", 4096),
        ),
        controller_constraints=_parse_env_str(
            "WORKSHOP_LOCAL_JUJU_CONTROLLER_CONSTRAINTS",
            _require_str("resources", res_raw, "controller_constraints", ""),
        ),
        controller_memory_limit=_parse_env_str(
            "WORKSHOP_LOCAL_JUJU_CONTROLLER_MEMORY_LIMIT",
            _require_str("resources", res_raw, "controller_memory_limit", ""),
        ),
        wait_timeout_seconds=_parse_env_int(
            "WORKSHOP_LOCAL_JUJU_WAIT_TIMEOUT",
            _require_int("resources", res_raw, "wait_timeout_seconds", 600),
        ),
        addons=_require_str_list("resources", res_raw, "addons", DEFAULT_ADDONS),
    )

    access: AccessConfig | None = None
    if "access" in raw:
        acc_raw = _require_table(raw, "access", {"nft_table", "proxy_base_port", "outputs"})
        out_raw = _require_table(
            acc_raw,
            "outputs",
            {"vm_ip", "haproxy_ip", "ports", "hostnames", "ca_certificate"},
            section="access.outputs",
        )
        access = AccessConfig(
            nft_table=_require_str("access", acc_raw, "nft_table", _default_nft_table(project)),
            proxy_base_port=_require_int("access", acc_raw, "proxy_base_port", 8080),
            outputs=AccessOutputsConfig(
                vm_ip=_require_str("access.outputs", out_raw, "vm_ip", "vm_ip"),
                haproxy_ip=_require_str("access.outputs", out_raw, "haproxy_ip", "haproxy_ip"),
                ports=_require_str("access.outputs", out_raw, "ports", "ports"),
                hostnames=_require_str("access.outputs", out_raw, "hostnames", "hostnames"),
                ca_certificate=_require_str(
                    "access.outputs", out_raw, "ca_certificate", "ca_certificate"
                ),
            ),
        )

    artifacts_raw = raw.get("artifacts", [])
    if not isinstance(artifacts_raw, list):
        raise ConfigError("[[artifacts]] must be a list of tables")
    artifacts: list[ArtifactConfig] = []
    for index, item in enumerate(artifacts_raw):
        if not isinstance(item, dict):
            raise ConfigError(f"artifacts[{index}] must be a table")
        _reject_unknown_keys(
            f"artifacts[{index}]", item, {"name", "rock", "charm", "image", "select"}
        )
        artifacts.append(
            ArtifactConfig(
                name=_require_str(f"artifacts[{index}]", item, "name"),
                rock=_optional_str(f"artifacts[{index}]", item, "rock"),
                charm=_optional_str(f"artifacts[{index}]", item, "charm"),
                image=_optional_str(f"artifacts[{index}]", item, "image"),
                select=_require_str(f"artifacts[{index}]", item, "select", "single"),
            )
        )

    sync_raw = raw.get("sync", [])
    if not isinstance(sync_raw, list):
        raise ConfigError("[[sync]] must be a list of tables")
    sync_targets: list[SyncTargetConfig] = []
    for index, item in enumerate(sync_raw):
        if not isinstance(item, dict):
            raise ConfigError(f"sync[{index}] must be a table")
        _reject_unknown_keys(
            f"sync[{index}]",
            item,
            {"name", "model", "app", "container", "source", "remote_dir", "service"},
        )
        sync_targets.append(
            SyncTargetConfig(
                name=_require_str(f"sync[{index}]", item, "name"),
                model=_require_str(f"sync[{index}]", item, "model"),
                app=_optional_str(f"sync[{index}]", item, "app"),
                container=_require_str(f"sync[{index}]", item, "container"),
                source=_require_str(f"sync[{index}]", item, "source"),
                remote_dir=_require_str(f"sync[{index}]", item, "remote_dir"),
                service=_optional_str(f"sync[{index}]", item, "service"),
            )
        )

    hooks_raw = _require_table(raw, "hooks", {"post_status"})
    hooks = HooksConfig(post_status=_optional_str("hooks", hooks_raw, "post_status"))

    return LocalJujuConfig(
        project=project,
        root=path.parent,
        juju=juju,
        terraform=terraform,
        registry=registry,
        metallb=metallb,
        resources=resources,
        access=access,
        artifacts=tuple(artifacts),
        sync=tuple(sync_targets),
        hooks=hooks,
    )
