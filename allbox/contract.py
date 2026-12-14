"""The provider contract: ops, error kinds, capabilities. See docs/SPEC.md.

A provider answers ops. Each op takes one JSON object and returns one JSON object.
Built-in providers are Python classes (Provider below) called in-process; external
plug-ins are executables that speak the same JSON over stdin/stdout (plugin.py).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

# Every op a provider may answer. create/exec/put/get/destroy/list are required;
# the rest are optional and declared in Capabilities.ops.
REQUIRED_OPS = ("create", "exec", "put", "get", "destroy", "list")
OPTIONAL_OPS = ("extend", "snapshot", "drop_snapshot", "network", "pause", "resume", "url")
OPS = REQUIRED_OPS + OPTIONAL_OPS

# Error kinds (the "kind" of an error answer). Same meaning across providers.
ERROR_KINDS = (
    "size",  # asked size not available
    "quota",  # account limit (boxes at once, cores)
    "rate",  # too many calls, retry soon
    "outage",  # provider down, 5xx, timeout
    "auth",  # key missing or rejected
    "credit",  # balance empty, payment needed
    "image",  # image, template or snapshot missing
    "gone",  # box no longer exists
    "transfer",  # put/get timed out or lost its connection
    "unsupported",  # op or option this provider does not have (network mode, arch)
    "bad_request",  # malformed request
    "other",
)

NETWORK_MODES = ("none", "package", "open")
ARCHES = ("x64", "arm64")

CAP = 1 << 20  # exec stdout/stderr cap per stream, tail kept

# Default allow list for network = "package" (registries only). "*.name" = name and all under it.
DEFAULT_PACKAGE_HOSTS = [
    "registry.npmjs.org",
    "registry.yarnpkg.com",
    "repo.yarnpkg.com",
    "nodejs.org",
    "bun.sh",
    "pypi.org",
    "files.pythonhosted.org",
    "bootstrap.pypa.io",
    "astral.sh",
    "releases.astral.sh",
    "crates.io",
    "static.crates.io",
    "index.crates.io",
    "static.rust-lang.org",
    "sh.rustup.rs",
    "proxy.golang.org",
    "sum.golang.org",
    "go.dev",
    "dl.google.com",
    "vuln.go.dev",
    "repo1.maven.org",
    "repo.maven.apache.org",
    "services.gradle.org",
    "plugins.gradle.org",
    "maven.google.com",
    "api.nuget.org",
    "globalcdn.nuget.org",
    "rubygems.org",
    "index.rubygems.org",
    "repo.packagist.org",
    "getcomposer.org",
    "hex.pm",
    "repo.hex.pm",
    "pub.dev",
    "github.com",
    "api.github.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
    "raw.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "gitlab.com",
    "registry-1.docker.io",
    "auth.docker.io",
    "production.cloudflare.docker.com",
    "ghcr.io",
    "pkg-containers.githubusercontent.com",
    "download.docker.com",
    "deb.debian.org",
    "security.debian.org",
    "archive.ubuntu.com",
    "security.ubuntu.com",
    "binaries.soliditylang.org",
    "foundry.paradigm.xyz",
    "api.osv.dev",
    "storage.googleapis.com",
]

_HOST = re.compile(r"^(\*\.)?[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*$")


class ProviderError(Exception):
    """An op failed. kind is one of ERROR_KINDS.

    box_id: set by a create that made a box but could not finish or clean it up (an orphan the host
    keeps in its ledger and deletes later).
    no_box: set by a create that knows it left no box (it cleaned up every try), so an outage kind may
    still fall back to the next provider (allbox/fallback.py).
    """

    def __init__(self, message: str, kind: str = "other", box_id: str | None = None, no_box: bool = False):
        super().__init__(message)
        self.kind = kind if kind in ERROR_KINDS else "other"
        self.box_id = str(box_id) if box_id else None
        self.no_box = bool(no_box) and not self.box_id

    def to_json(self) -> dict:
        out = {"error": str(self), "kind": self.kind}
        if self.box_id:
            out["box_id"] = self.box_id
        if self.no_box:
            out["no_box"] = True
        return out

    @classmethod
    def from_json(cls, d: dict) -> ProviderError:
        """The error line of a plug-in ({"error", "kind", "box_id"?}) as a ProviderError."""
        return cls(
            str(d.get("error") or "error"),
            str(d.get("kind") or "other"),
            box_id=d.get("box_id"),
            no_box=bool(d.get("no_box")),
        )


@dataclass
class Price:
    """List price in USD per hour while a box runs. rate = vcpu*vcpu_hour + mem*gib_hour + disk*disk_gib_hour + flat_hour."""

    vcpu_hour: float = 0.0
    gib_hour: float = 0.0
    disk_gib_hour: float = 0.0
    flat_hour: float = 0.0

    def rate(self, cpu: float, mem_gib: float, disk_gib: float = 0) -> float:
        return cpu * self.vcpu_hour + mem_gib * self.gib_hour + disk_gib * self.disk_gib_hour + self.flat_hour


@dataclass
class Capabilities:
    """What a provider can do. Static per provider; config may lower max_* and add options."""

    name: str
    network: list[str] = field(default_factory=lambda: ["open"])  # modes it really ENFORCES
    arch: list[str] = field(default_factory=lambda: ["x64"])
    ops: list[str] = field(default_factory=lambda: list(REQUIRED_OPS))
    snapshots: bool = False
    pause: bool = False
    set_network: bool = False  # can change a running box's network mode
    gpu: bool = False
    docker: bool = False  # Docker inside the box
    persistent_disk: bool = False  # disk survives sleep/stop
    public_url: bool = False
    images: bool = False  # takes any OCI registry image
    labels: bool = False  # provider stores labels on the box (list can filter on them)
    native_ttl: bool = False  # provider itself ends the box at life_s
    general: bool = True  # a general purpose box (False: CI runner only, never picked by route unless named)
    max_cpu: float = 0  # 0 = unknown / no cap known
    max_mem_gib: float = 0
    max_disk_gib: float = 0
    max_life_s: int | None = 24 * 3600  # None = no provider cap (reaper is the only end)
    price: Price = field(default_factory=Price)
    key_env: list[str] = field(default_factory=list)  # env vars that hold the key, first wins
    auth: str = "key"  # "key" (key_env), "cli" (a logged-in CLI, e.g. az), "none"
    needs: list[str] = field(default_factory=list)  # "bin:ssh", "py:e2b" for doctor
    extra: str = ""  # pip extra: pip install allbox[extra]
    notes: str = ""

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, d: dict) -> Capabilities:
        d = dict(d)
        price = d.pop("price", None) or {}
        known = {f for f in cls.__dataclass_fields__}
        caps = cls(**{k: v for k, v in d.items() if k in known})
        caps.price = Price(**{k: float(v) for k, v in price.items() if k in Price.__dataclass_fields__})
        return caps


OutputFn = Callable[[str, str], None]  # on_output(stream, text), stream = "stdout" | "stderr"


class Provider:
    """Base class for in-process providers. Subclasses implement op_<name> methods.

    Each op_* takes the request dict and returns the response dict, or raises ProviderError.
    exec may also get on_output to stream output while the command runs.
    """

    name = "base"

    def __init__(self, secret: str = "", config: dict | None = None):
        self.secret = secret
        self.config = config or {}

    def capabilities(self) -> Capabilities:
        raise NotImplementedError

    def call(self, op: str, req: dict, on_output: OutputFn | None = None) -> dict:
        if op == "capabilities":
            return self.capabilities().to_json()
        fn = getattr(self, "op_" + op, None)
        if op not in OPS or fn is None:
            raise ProviderError(f"{self.name}: op {op!r} not supported", "unsupported")
        if op == "exec":
            return fn(req, on_output=on_output) or {}
        out = fn(req) or {}
        return whole_sizes(out) if op == "create" else out


SIZE_KEYS = ("cpu", "mem_gib", "disk_gib")


def whole(v):
    """A whole float as an int (2.0 -> 2); anything else as is."""
    return int(v) if isinstance(v, float) and v.is_integer() else v


def whole_sizes(out: dict) -> dict:
    """A create answer with whole sizes as ints: a host decoding them into int fields (Go, for one) rejects 2.0."""
    return {**out, **{k: whole(out[k]) for k in SIZE_KEYS if k in out}}


def package_hosts(options: dict, req: dict | None = None) -> list[str]:
    """network = "package" allow list: options.package_hosts (else the default) plus the request's hosts."""
    hosts = list(options.get("package_hosts") or DEFAULT_PACKAGE_HOSTS)
    for h in (req or {}).get("hosts") or []:
        h = str(h).strip().lower()
        if not _HOST.match(h):
            raise ProviderError(f"bad host {h!r} in hosts (a host name, or *.name)", "bad_request")
        if h not in hosts:
            hosts.append(h)
    return hosts


def need_mode(caps: Capabilities, mode: str) -> None:
    if mode not in NETWORK_MODES:
        raise ProviderError(f"unknown network mode {mode!r} (none, package, open)", "bad_request")
    if mode not in caps.network:
        raise ProviderError(
            f"{caps.name} cannot enforce network {mode!r} (enforced: {', '.join(caps.network)})", "unsupported"
        )


def cap_text(s: Any) -> str:
    if isinstance(s, bytes):
        s = s.decode("utf-8", "replace")
    s = s or ""
    return s[-CAP:] if len(s) > CAP else s


_IDS = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
    r"|\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{12,}\b"
)


# An image that does not exist in its registry (or that the registry serves to no one), as image builders and
# pullers word it: BuildKit's "failed to resolve source metadata for docker.io/library/elixir:1: ...: not found"
# (Daytona's BUILD_FAILED), Docker's "manifest unknown" / "pull access denied", Kubernetes' ErrImagePull. A pull that
# timed out or hit a 5xx is not here (outage). Checked before "not found" means gone.
_IMAGE_MISSING = re.compile(
    r"failed to resolve (?:source metadata|reference)\b.*\bnot found\b"
    r"|manifest unknown"
    r"|manifest for \S+ not found"
    r"|pull access denied"
    r"|repository does not exist"
    r"|errimagepull|imagepullbackoff"
    r"|\bname unknown\b"
    r"|invalid reference format"
)


def _has(t: str, key: str) -> bool:
    if key.isdigit():
        return re.search(r"(?<![0-9.])" + key + r"(?![0-9])", t) is not None
    return key in t


def classify(e: BaseException) -> str:
    """Map a provider SDK exception to an error kind by type name and text."""
    if isinstance(e, ProviderError):
        return e.kind
    t = _IDS.sub(" ", (type(e).__name__ + " " + str(e)).lower())
    rules = [
        (
            "auth",
            (
                "unauthor",
                "authentication",
                "401",
                "403",
                "forbidden",
                "invalid api key",
                "invalidauth",
                "invalid auth",
                "invalid credentials",
                "permissiondenied",
            ),
        ),
        ("credit", ("credit", "balance", "payment", "402", "insufficient funds")),
        ("rate", ("ratelimit", "rate limit", "429", "too many requests")),
        ("quota", ("quota", "concurrent", "maximum number", "limit reached")),
        (
            "image",
            (
                "templateexception",
                "template not found",
                "snapshot not found",
                "image not found",
                "no such image",
                "unknown template",
            ),
        ),
        ("gone", ("notfound", "not found", "404", "does not exist", "no longer")),
        ("size", ("exceeds maximum", "too large", "per sandbox", "per-sandbox", "invalidresourceconfig")),
        (
            "outage",
            (
                "capacityunavailable",
                "unavailable",
                "502",
                "503",
                "504",
                "timed out",
                "timeout",
                "connection",
                "internal server",
            ),
        ),
    ]
    for kind, keys in rules:
        if any(_has(t, k) for k in keys) or (kind == "image" and _IMAGE_MISSING.search(t)):
            return kind
    return "other"
