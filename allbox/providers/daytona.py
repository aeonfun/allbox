"""Daytona sandboxes on both of Daytona's platforms. Docker in Docker, GPUs, any image.

Two platforms with their own keys (a key of one gets 401 on the other):

- v2 (default): the current platform, api.daytona.com, project keys. Python SDK `daytona` 2.x, its `.v2` client.
- v1: the older app.daytona.io API, picked by options.platform = "v1" or an options.api_url on another host.
  The 0.x SDK, or a 2.x SDK through its `.v0` client (extra `daytona[v0-sdk]`).

Key DAYTONA_API_KEY. See docs/providers/daytona.md.

v2:
- Labels = Daytona labels; list walks the listing (search lags new boxes) and filters here.
- life_s = lifecycle timeout with on_timeout delete (native TTL). Linux boxes are not persistent: no pause.
- options.persistent = true: boxes are persistent and can pause (memory and processes kept). Such a create opts out
  of any idle timeout the project would hand down (idle_expiry_seconds = DISABLED), so Daytona never pauses or stops
  a box on its own. Daytona re-arms the full life_s on every start and resume, so a resume (the op, or the wake below)
  sets the delete timeout back to the life the box has left: the op's life_s, else the timeout_at read before it.
  exec, put, get, snapshot, network, url and extend wake a box found paused or stopped (resume or start) first. A
  box whose life ended while it slept is deleted and the op fails kind gone, so the caller takes a fresh box.
  pause on a paused box and resume on a running box are no error.
- network none = block_all; package = allow_domains; open = default. The applied policy is read back (create and the
  network op) and the op fails unless it holds the asked mode with no CIDRs.
- exec starts a process and follows its log stream (resumed from the cursor when a long stream drops); the guest's
  `timeout` gives exit 124. put/get move one tar.gz through fs.upload_file / read_bytes.
- Sizes: Daytona counts cores (1 core = 2 vCPU); allbox asks ceil(vCPU / 2) cores and reports vCPU back.

v1:
- Labels = Daytona labels; list filters server side and again here.
- life_s = ttl_minutes: a wall-clock delete counted from create, whatever the state (native TTL). Idle auto-stop
  is off; a stopped box is kept (not ephemeral) so pause/resume works, and the TTL still deletes it.
  options.ephemeral = true (for a host that wants no stopped boxes) makes ephemeral boxes instead: Daytona deletes one as
  soon as it stops (an OOM, an org stop), no pause/resume, and an op on a box that is stopped or being deleted
  fails kind gone, so the host replaces it at once.
- network none = network_block_all; package = domain_allow_list (names matched on SNI/Host; Daytona's egress
  proxy re-signs HTTPS with its own CA); open = default. Lower org tiers also limit open boxes to Daytona's own
  essential-services list.
- network op: update_network_settings, then the box is read back and the op fails unless the record holds the
  new mode (and no network_allow_list CIDRs, which would widen any mode).
- No image: Daytona's default snapshot (1 vCPU / 1 GiB / 3 GiB). A bigger ask builds from options.image
  (default python:3.12-slim) with the asked resources; the first build of an image takes minutes, then it is cached.
- exec: up to 60 s and no streaming = one held exec call. Longer or streamed = a detached session command whose
  output files are polled with short calls (a call held open for many minutes through Daytona's proxy dies with
  a read timeout while the command itself is fine). The guest's `timeout` gives exit 124.
- pause = stop (disk kept, memory and processes lost), resume = start. list adds `stopped` (the last update) to a
  stopped or archived box, so a host bills it only up to then.
- A failed create (a wait that ran out) deletes the box it made anyway: found by its allbox-ref label (a create
  without one, from a plug-in host, gets a fresh one), or by the id its error names ("Sandbox ID
  was created before the timeout", "... entered error state").
- options.prebuilt = {NAME = "image ref"}: a create's `prebuilt` NAME builds from that image (not with `from` or
  `image`; an unmapped name = a plain box). options.root_images: images whose user cannot make /work get a thin
  layer (USER root, mkdir /work) built once.
- Snapshots: `snapshot` saves the running box's disk as a Daytona snapshot named PREFIX + the install and folder
  labels (8 chars each) + the box id (8) + the request's 8 hex `tail` (random without one); PREFIX is
  options.snapshot_prefix (default allbox-snap-). Three request shapes:
    {"id", "start": true, "labels", "tail"}  asks for the save and answers at once {"snapshot", "ready": false}
      (falls back to a save in this call, ready true, when the SDK has no raw snapshot request);
    {"id", "snapshot": NAME}  waits under one deadline (options.snapshot_wait_s, default 900) until the box is back
      from "snapshotting" and the snapshot active: {"snapshot", "ready": true}; any other end state fails;
    {"id"}  both in one call; on any failure it tries to drop the snapshot.
  The box is paused by Daytona for the whole save. A create with `from` checks the snapshot first: PREFIX name,
  the create's install label matching the name's, state active, at least the asked size (Daytona takes no
  resources with a snapshot), else kind image or size before any box is made; the box runs as image_user.
  drop_snapshot takes only PREFIX names, refuses a snapshot still saving (Daytona answers ok to that delete and
  keeps it), reads back that it is going; already gone = {}. list {"snapshots": true, "labels"} lists PREFIX
  snapshots with the labels their names carry (install, folder, tail), filtered on the asked install/folder/tail.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import tempfile
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from ..contract import CAP, Capabilities, OutputFn, Price, Provider, ProviderError, classify, need_mode, package_hosts
from . import _boxio as io
from . import _safe

DEFAULT_API_URL = "https://app.daytona.io/api"
DEFAULT_IMAGE = "python:3.12-slim"
DEFAULT_SNAPSHOT_SIZE = (1, 1, 3)  # vCPU, GiB, GiB disk of Daytona's default snapshot
MAX_PACKAGE_HOSTS = 100  # Daytona's limit on domain_allow_list entries
DONE = {"destroyed", "destroying"}  # error and build_failed boxes are listed and deleted (they may hold disk)
STOPPED = {"stopped", "archived", "archiving"}  # listed; their last update is when they stopped
SNAP_PREFIX = "allbox-snap-"  # options.snapshot_prefix changes it (e.g. myhost-box-)
SAVING = {"pending", "building", "pulling", "snapshotting", "not listed yet"}  # a snapshot not done saving
SYNC_MAX = 60
POLL_CALL_S = 30
GRACE_S = 60
CHUNK = 256 * 1024  # bytes of new output fetched per poll and stream
V2_API_URL = "https://api.daytona.com"
V2_IMAGE = "python-3.12-slim"  # a platform image every project can boot
DONE_V2 = {"destroyed", "destroying"}
ASLEEP_V2 = {"pausing", "paused", "stopping", "stopped"}  # a persistent box an op wakes first
IDLE_DISABLED = -1  # the SDK's DISABLED: idle_expiry_seconds opting out of a project's idle timeout
PUT_IDLE_S = 180  # a put fails after this long with no byte moving (the SDK's own bound is 60)
WAKE_QUEUE_S = 45  # a resume or start waits this long for capacity (the server's own default is a day)
BOOT_S = 75  # on top of a server-side deadline: the client outwaits it, so it sees how the op ended
LIFE_SLACK_S = 5  # a box this close to the end of its life when found asleep counts as past it
SIGNALS = {"HUP": 1, "INT": 2, "QUIT": 3, "ABRT": 6, "KILL": 9, "TERM": 15}
V2_ERROR_KINDS = (
    ("auth", ("AuthenticationError", "ForbiddenError")),
    ("gone", ("NotFoundError", "GoneError", "SandboxTerminalStateError")),
    ("rate", ("RateLimitError",)),
    ("quota", ("LimitExceededError",)),
    ("image", ("ImageNotFoundError", "SnapshotNotFoundError", "ImageNotReadyError")),
    (
        "credit",
        ("PaymentMethodRequiredError", "BillingDisabledError", "ProjectBudgetExceededError", "OrgSuspendedError"),
    ),
    (
        "outage",
        (
            "QueueTimeoutError",
            "ServiceUnavailableError",
            "OverloadedError",
            "InternalServerError",
            "ClientTimeoutError",
            "RequestTimeoutError",
            "ConnectionError",
            "SandboxCreateConnectionError",
            "SandboxCreateRequestTimeoutError",
        ),
    ),
    ("bad_request", ("BadRequestError", "UnprocessableEntityError")),
)
# The SDK errors of a put or get that timed out or lost its connection: kind transfer there, outage in any other op.
TRANSFER_ERRORS = {"ClientTimeoutError", "RequestTimeoutError", "ConnectionError"}


def _sdk():
    """The 0.x-style types: `daytona` 0.x itself, or `daytona.v0` in a 2.x SDK (whose root raises ImportError,
    not AttributeError, for a name it does not export)."""
    try:
        import daytona
    except ImportError as e:  # pragma: no cover - depends on the extra
        raise ProviderError("daytona SDK missing: pip install 'allbox[daytona]'", "unsupported") from e
    if _is_0x(daytona):
        return daytona
    try:
        import daytona.v0 as v0  # type: ignore[import-not-found]
    except ImportError as e:  # pragma: no cover
        raise ProviderError("this daytona SDK has no 0.x client: pip install 'daytona[v0-sdk]'", "unsupported") from e
    return v0


def _v1_client(secret: str, url: str, target: str):
    """The older platform's client: a 0.x SDK's Daytona, or a 2.x SDK's `Daytona(...).v0` (app.daytona.io only)."""
    import daytona

    if _is_0x(daytona):
        return daytona.Daytona(daytona.DaytonaConfig(api_key=secret, api_url=url, target=target))
    _sdk()  # the v0 extra is there
    if url.rstrip("/") != str(getattr(daytona, "V0_API_URL", DEFAULT_API_URL)).rstrip("/"):
        raise ProviderError(
            f"daytona api_url {url} needs the 0.x SDK (the 2.x SDK's v0 client talks to app.daytona.io only): "
            "pip install 'daytona<1'",
            "unsupported",
        )
    return daytona.Daytona(daytona.DaytonaConfig(api_key=secret)).v0  # target goes per create (see op_create)


def _is_0x(mod) -> bool:
    try:
        return getattr(mod, "CreateSandboxFromSnapshotParams", None) is not None
    except ImportError:
        return False


def _sdk2():
    """The 2.x SDK: root module (Daytona, DaytonaConfig) and its v2 namespace."""
    try:
        import daytona
    except ImportError as e:  # pragma: no cover - depends on the extra
        raise ProviderError("daytona SDK missing: pip install 'allbox[daytona]'", "unsupported") from e
    if not hasattr(daytona.Daytona, "v2"):
        raise ProviderError(
            "the current Daytona platform needs the 2.x SDK: pip install 'daytona>=2.20,<3'", "unsupported"
        )
    import daytona.v2 as v2

    return SimpleNamespace(root=daytona, v2=v2)


CAPS_V1 = Capabilities(
    name="daytona",
    network=["none", "package", "open"],
    arch=["x64"],
    ops=[
        "create",
        "exec",
        "put",
        "get",
        "destroy",
        "list",
        "extend",
        "snapshot",
        "drop_snapshot",
        "network",
        "pause",
        "resume",
        "url",
    ],
    snapshots=True,
    pause=True,
    set_network=True,
    gpu=True,
    docker=True,
    public_url=True,
    images=True,
    labels=True,
    native_ttl=True,
    max_cpu=4,
    max_mem_gib=8,
    max_disk_gib=10,
    max_life_s=86400,
    key_env=["DAYTONA_API_KEY"],
    needs=["py:daytona"],
    extra="daytona",
    notes="Default org tier caps 4 vCPU / 8 GiB / 10 GiB; a higher tier: options.tier_max = {cpu, mem_gib, disk_gib}.",
    # www.daytona.io/pricing, checked 2026-12-09: $0.0504/vCPU-h, $0.0162/GiB-h, disk $0.000108/GiB-h past 5 GiB free
    price=Price(vcpu_hour=0.0504, gib_hour=0.0162, disk_gib_hour=0.000108),
)


CAPS_V2 = Capabilities(
    name="daytona",
    network=["none", "package", "open"],
    arch=["x64"],
    ops=["create", "exec", "put", "get", "destroy", "list", "extend", "snapshot", "drop_snapshot", "network", "url"],
    snapshots=True,
    set_network=True,
    gpu=True,
    docker=True,
    public_url=True,
    images=True,
    labels=True,
    native_ttl=True,
    max_cpu=32,
    max_mem_gib=32,
    max_disk_gib=0,
    max_life_s=86400,
    key_env=["DAYTONA_API_KEY"],
    needs=["py:daytona"],
    extra="daytona",
    notes=(
        "Current platform (api.daytona.com). options.platform = v1 for the older app.daytona.io API. "
        "Snapshots need a key with write:snapshots, registry image refs write:images. "
        "pause/resume only with options.persistent = true."
    ),
    # www.daytona.io/pricing, checked 2026-12-09: $0.0504/vCPU-h, $0.0162/GiB-h, disk $0.000108/GiB-h past 5 GiB free
    price=Price(vcpu_hour=0.0504, gib_hour=0.0162, disk_gib_hour=0.000108),
)


class DaytonaProvider(Provider):
    """Picks the platform from config: the current one (api.daytona.com) unless options.platform = "v1" or
    options.api_url points at another host (the older app.daytona.io API)."""

    name = "daytona"
    CAPS = CAPS_V2

    sleep = staticmethod(time.sleep)
    clock = staticmethod(time.monotonic)

    def __new__(cls, secret: str = "", config: dict | None = None):
        if cls is DaytonaProvider:
            cls = DaytonaV1 if platform(config or {}) == "v1" else DaytonaV2
        return super().__new__(cls)

    def capabilities(self) -> Capabilities:
        return self.CAPS

    def call(self, op: str, req: dict, on_output: OutputFn | None = None) -> dict:
        try:
            return super().call(op, req, on_output)
        except Exception as e:  # noqa: BLE001
            if op in io.TRANSFER_OPS and type(e).__name__ in TRANSFER_ERRORS:
                e = ProviderError(f"{self.name} {op}: {type(e).__name__}: {e}", "transfer")
            raise io.wrap(op, _kinded(e), self.name) from None

    def prefix(self) -> str:
        p = str(self.config.get("snapshot_prefix") or SNAP_PREFIX)
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*-", p):
            raise ProviderError(
                f"daytona options.snapshot_prefix {p!r}: lowercase letters, digits, -, ending in -", "bad_request"
            )
        return p

    def snap_name(self, req: dict, box_id: str) -> str:
        """PREFIX + install8 + folder8 + box8 + tail: a list tells this install and folder's snapshots from any
        other's, and a save Daytona made after the caller gave up is known by the tail the caller logged."""
        lab = req.get("labels") or {}
        tag = "".join(f"{(str(lab.get(k) or '') + '00000000')[:8]}-" for k in ("install", "folder"))
        tail = str(req.get("tail") or "")
        if not re.fullmatch(r"[0-9a-f]{8}", tail):
            tail = secrets.token_hex(4)
        return f"{self.prefix()}{tag}{self.box_tag(box_id)}-{tail}"

    def box_tag(self, box_id: str) -> str:
        """The 8 chars of a box id a snapshot name carries."""
        return str(box_id)[:8]

    def snap_labels(self, name: str) -> dict:
        """The install, folder and tail a snap_name carries ({} for a name with none, or not ours)."""
        p = self.prefix()
        if not name.startswith(p):
            return {}
        parts = name[len(p) :].split("-")
        if len(parts) != 4 or "" in parts:
            return {}
        return {"install": parts[0], "folder": parts[1], "tail": parts[3]}


def platform(config: dict) -> str:
    p = str(config.get("platform") or "").lower()
    if p in ("v1", "v0", "legacy", "app"):
        return "v1"
    if p in ("v2", "current"):
        return "v2"
    if p:
        raise ProviderError(f"daytona options.platform {p!r}: want v2 or v1", "bad_request")
    url = str(config.get("api_url") or "")
    return "v1" if url and urlparse(url).hostname != urlparse(V2_API_URL).hostname else "v2"


# ================================================================ older platform (app.daytona.io)


class DaytonaV1(DaytonaProvider):
    """The older app.daytona.io platform through the 0.x SDK (or a 2.x SDK's `.v0`)."""

    CAPS = CAPS_V1

    # ------------------------------------------------------------ helpers

    @property
    def ephemeral(self) -> bool:
        return bool(self.config.get("ephemeral"))

    def capabilities(self) -> Capabilities:
        """options.tier_max = {cpu, mem_gib, disk_gib} raises the per-box caps to a higher org tier's.
        options.ephemeral drops pause and resume (a stopped ephemeral box is deleted)."""
        from dataclasses import replace

        caps = self.CAPS
        if self.ephemeral:
            caps = replace(caps, pause=False, ops=[o for o in caps.ops if o not in ("pause", "resume")])
        tm = self.config.get("tier_max") or {}
        if not tm:
            return caps
        return replace(
            caps,
            max_cpu=float(tm.get("cpu") or caps.max_cpu),
            max_mem_gib=float(tm.get("mem_gib") or caps.max_mem_gib),
            max_disk_gib=float(tm.get("disk_gib") or caps.max_disk_gib),
        )

    def client(self):
        url = self.config.get("api_url") or os.environ.get("DAYTONA_API_URL") or DEFAULT_API_URL
        return _v1_client(self.secret, url, self.config.get("target") or "us")

    def box(self, sid: str, any_state: bool = False):
        """The box; kind gone when Daytona has no such box, or (unless any_state) it is being deleted, or it is an
        ephemeral box that stopped (Daytona deletes those)."""
        try:
            sb = self.client().get(sid)
        except Exception as e:  # noqa: BLE001
            if classify(e) == "gone":
                raise ProviderError(f"box {sid} is gone", "gone") from None
            raise
        st = _state(sb)
        if not any_state and (st in DONE or (self.ephemeral and st in STOPPED | {"stopping"})):
            raise ProviderError(f"box {sid} is gone ({st})", "gone")
        return sb

    def allow_list(self, req: dict) -> str:
        hosts = package_hosts(self.config, req)
        if len(hosts) > MAX_PACKAGE_HOSTS:
            raise ProviderError(f"Daytona takes at most {MAX_PACKAGE_HOSTS} package hosts", "bad_request")
        return ",".join(hosts)

    def retry(self, fn, giveup_s: float = 300):
        """fn() with backoff on slow or dropped calls (outage, rate) until giveup_s of nothing but failures."""
        start, wait = self.clock(), 1.0
        while True:
            try:
                return fn()
            except Exception as e:  # noqa: BLE001
                if classify(e) not in ("outage", "rate") or self.clock() - start + wait > giveup_s:
                    raise
            self.sleep(wait)
            wait = min(wait * 2, 10.0)

    def short(self, sb, cmd: str) -> str:
        r = self.retry(lambda: sb.process.exec(f"sh -c {shlex.quote(cmd)}", timeout=POLL_CALL_S))
        return r.result or ""

    def sh(self, sb, cmd: str, timeout: float = 600, on_output: OutputFn | None = None):
        """(exit, stdout, stderr) of a sh string; timeout enforced in the guest (exit 124)."""
        if timeout and timeout <= SYNC_MAX and on_output is None:
            errf = io.tmp_name(".err")
            inner = f"timeout -k 5 {int(timeout)} sh -c {shlex.quote(cmd)} 2>{errf}"
            r = sb.process.exec(f"sh -c {shlex.quote(inner)}", timeout=int(timeout) + 30)
            return r.exit_code, r.result or "", self.short(sb, f"cat {errf} 2>/dev/null; rm -f {errf}")
        return self.detached(sb, cmd, timeout, on_output)

    def detached(self, sb, cmd: str, timeout: float, on_output: OutputFn | None):
        sdk = _sdk()
        d = io.tmp_name("")
        run = f"sh -c {shlex.quote(cmd)}"
        if timeout:
            run = f"timeout -k 5 {int(timeout)} {run}"
        # mkdir lock: a launch retried after a dropped answer never runs the command twice
        wrapper = (
            f"mkdir -p {d} && mkdir {d}/lock 2>/dev/null || exit 0; "
            f"{run} >{d}/out 2>{d}/err </dev/null; echo $? >{d}/code.tmp && mv {d}/code.tmp {d}/code"
        )
        sid = "allbox-" + d.rsplit("-", 1)[-1]
        self.retry(lambda: _new_session(sb, sid))
        col = io.Collector(on_output)
        offs = {"out": 0, "err": 0}
        poll = (
            f"printf 'C:%s\\n' \"$(cat {d}/code 2>/dev/null)\"; "
            f"printf 'O:%s\\n' \"$(tail -c +$(({{o}}+1)) {d}/out 2>/dev/null | head -c {CHUNK} | base64 | tr -d '\\n')\"; "
            f"printf 'E:%s\\n' \"$(tail -c +$(({{e}}+1)) {d}/err 2>/dev/null | head -c {CHUNK} | base64 | tr -d '\\n')\""
        )
        stuck, code = False, None
        try:
            self.retry(
                lambda: sb.process.execute_session_command(
                    sid,
                    sdk.SessionExecuteRequest(command=f"sh -c {shlex.quote(wrapper)}", run_async=True),
                    timeout=POLL_CALL_S,
                )
            )
            start, wait = self.clock(), 0.5
            while True:
                ans = self.short(sb, poll.replace("{o}", str(offs["out"])).replace("{e}", str(offs["err"])))
                tagged = {ln[:2]: ln[2:].strip() for ln in ans.splitlines() if ln[:2] in ("C:", "O:", "E:")}
                got, chunks = tagged.get("C:", ""), {"out": tagged.get("O:", ""), "err": tagged.get("E:", "")}
                more = False
                for k, stream in (("out", "stdout"), ("err", "stderr")):
                    if chunks[k]:
                        raw = base64.b64decode(chunks[k])
                        offs[k] += len(raw)
                        col.add(stream, raw)
                        more = more or len(raw) >= CHUNK
                if got.isdigit() and not more:
                    code = int(got)
                    break
                if not more and timeout and self.clock() - start > timeout + GRACE_S:
                    code, stuck = 124, True  # the guest's timeout did not end it (box wedged, session died)
                    break
                if not more:
                    self.sleep(wait)
                    wait = min(wait + 0.5, 3.0)
        finally:
            try:
                sb.process.delete_session(sid, request_timeout=POLL_CALL_S)  # ends anything still running
                sb.process.exec(f"rm -rf {d}", timeout=POLL_CALL_S)
            except Exception:  # noqa: BLE001 - cleanup only; the box's TTL removes leftovers
                pass
        err = col.text("stderr")
        if stuck:
            err += f"\n[no exit code {GRACE_S}s past the {int(timeout)}s limit; stopped]"
        return code, col.text("stdout"), err

    # ------------------------------------------------------------ ops

    def op_create(self, req: dict) -> dict:
        sdk = _sdk()
        mode = req.get("network") or "open"
        need_mode(self.CAPS, mode)
        cpu = max(1, math.ceil(float(req.get("cpu") or 1)))
        mem = max(1, math.ceil(float(req.get("mem_gib") or 1)))
        disk = max(0, math.ceil(float(req.get("disk_gib") or 0)))
        life_min = max(1, math.ceil(int(req.get("life_s") or 3600) / 60))
        common: dict[str, Any] = dict(
            labels=io.create_labels(req),
            auto_stop_interval=0,
            ttl_minutes=life_min,
            name=req.get("name") or None,
            target=self.config.get("target") or "us",
        )
        if self.ephemeral:
            common["ephemeral"] = True  # deleted as soon as it stops
        else:
            common["auto_delete_interval"] = -1  # a stopped box is kept (pause), the TTL still deletes it
        if mode == "none":
            common["network_block_all"] = True
        elif mode == "package":
            common["domain_allow_list"] = self.allow_list(req)
        # A snapshot box is the saved box itself (its image too): `from` wins over any image.
        image = "" if req.get("from") else (req.get("image") or self.prebuilt(req) or self.config.get("image") or "")
        snap = req.get("from") or self.config.get("snapshot") or ""
        dc, dm, dd = DEFAULT_SNAPSHOT_SIZE
        if not image and not snap and (cpu > dc or mem > dm or disk > dd):
            image = DEFAULT_IMAGE  # the default snapshot is too small: build a sized box from an image
        layer: list[str] = []
        if image and image in (self.config.get("root_images") or []):
            # an image whose user cannot make /work (no root, no sudo, os_user ignored): Daytona builds a thin layer once
            layer = ["USER root", "RUN mkdir -p /work && chmod 1777 /work"]

        def from_image():
            # Daytona keeps one build per recipe (the Dockerfile text), a failed one too: a recipe that failed once
            # carries a LABEL with its rebuild count, so the next create is a new recipe and builds afresh
            gen = _rebuild_gen(image, layer)
            cmds = layer + ([f"LABEL allbox.rebuild={gen}"] if gen else [])
            return sdk.CreateSandboxFromImageParams(
                image=sdk.Image.base(image).dockerfile_commands(cmds) if cmds else image,
                os_user=self.config.get("image_user", "root"),
                resources=sdk.Resources(cpu=cpu, memory=mem, disk=max(disk, dd)),
                **common,
            )

        if image:
            params = from_image()
        elif req.get("from"):
            # checked before the create: no box is paid for or waits on a snapshot still saving, too small or another
            # install's; the saved box ran as image_user (its home holds the env), so this one does too
            own = self.own_snapshot(str(req["from"]), cpu, mem, disk, req.get("labels"))
            params = sdk.CreateSandboxFromSnapshotParams(
                snapshot=own, os_user=self.config.get("image_user", "root"), **common
            )
        else:
            params = sdk.CreateSandboxFromSnapshotParams(snapshot=snap or None, **common)
        d = self.client()
        for attempt in (1, 2):
            try:
                sb = d.create(params, timeout=float(self.config.get("create_timeout_s", 300)))
                break
            except BaseException as e:  # the box may exist although the call failed (a wait that ran out)
                made = self._find_ref(d, sdk, common["labels"]) or _made_by(d, e)
                if made is not None:
                    _safe.cleanup_or_raise(e, made.id, lambda made=made: d.delete(made, timeout=120))
                if not image or not _build_failed(e):
                    raise
                # a build_failed box may be Daytona's cached answer for this recipe (a registry login that has
                # since been fixed, a tag that moved): count a rebuild, so this retry and later creates build anew
                gen = _bump_rebuild(image, layer)
                if attempt == 1:
                    params = from_image()
                    continue
                raise ProviderError(
                    f"image build failed for {image} twice (a fresh rebuild too; Daytona keeps a failed build per "
                    f"recipe, so the next create builds again as rebuild {gen}): {e}",
                    "image",
                ) from None
        try:
            if not image and (sb.cpu < cpu or sb.memory < mem or sb.disk < disk):
                raise ProviderError(
                    f"snapshot box is {sb.cpu} vCPU / {sb.memory} GiB / {sb.disk} GiB, asked {cpu}/{mem}/{disk}", "size"
                )
            r = sb.process.exec(f"sh -c {shlex.quote(io.MKWORK)}", timeout=60)
            if r.exit_code:
                raise ProviderError("mkdir /work failed: " + (r.result or "")[-300:], "other")
        except BaseException as e:  # never leave a half made box billing
            _safe.cleanup_or_raise(e, sb.id, lambda: d.delete(sb, timeout=120))
            raise
        return {"id": sb.id, "cpu": _num(sb.cpu), "mem_gib": _num(sb.memory), "disk_gib": _num(sb.disk)}

    def _find_ref(self, d, sdk, labels: dict):
        """The box carrying this create's allbox-ref label, or None (also when the listing fails)."""
        from ..guard import REF_LABEL

        ref = labels.get(REF_LABEL)
        if not ref:
            return None
        try:
            for sb in d.list(sdk.ListSandboxesQuery(labels={REF_LABEL: ref})):
                if (sb.labels or {}).get(REF_LABEL) == ref and _state(sb) not in DONE:
                    return sb
        except Exception:  # noqa: BLE001 - the pending ledger row still finds it by ref later
            return None
        return None

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        sb = self.box(str(req["id"]))
        timeout = req.get("timeout_s") or 0
        env = _safe.check_env(req.get("env"))
        env_dir = None
        if env:  # values go through a 0700 file, never the exec request's command (see _safe)
            env_dir = _safe.env_dir_of(self.short(sb, _safe.MKENVDIR))
            try:
                io.retry(lambda: sb.fs.upload_file(_safe.env_file(env), env_dir + "/env"), sleep=self.sleep)
            except BaseException:
                self.short(sb, f"rm -rf {shlex.quote(env_dir)}")
                raise
        try:
            code, out, err = self.sh(sb, _safe.sourced(str(req["cmd"]), req.get("cwd"), env_dir), timeout, on_output)
        except BaseException:
            if env_dir:
                try:
                    self.short(sb, f"rm -rf {shlex.quote(env_dir)}")
                except Exception:  # noqa: BLE001 - cleanup only
                    pass
            raise
        if code == 124 and timeout:
            err += f"\n[timed out after {timeout}s]"
        return {"exit": int(code), "stdout": out[-CAP:], "stderr": err[-CAP:]}

    def op_put(self, req: dict) -> dict:
        sb = self.box(str(req["id"]))
        data, is_dir = io.pack_req(req, self.config)
        tgz = io.tmp_name()
        io.retry(lambda: sb.fs.upload_file(data, tgz))
        name = str(req["local"]).rstrip("/").rsplit("/", 1)[-1]
        code, _, err = self.sh(sb, io.unpack_remote_cmd(tgz, str(req["remote"]), is_dir, name), 600)
        if code:
            raise ProviderError(f"unpack into {req['remote']} failed: {err[-300:]}", "transfer")
        return {}

    def op_get(self, req: dict) -> dict:
        sb = self.box(str(req["id"]))
        if req.get("file"):  # one file through the toolbox file API, no tar in the box
            data = _path_read(str(req["remote"]), lambda: sb.fs.download_file(str(req["remote"])))
            io.write_file(bytes(data), str(req["local"]))
            return {}
        tgz = io.tmp_name()
        code, out, err = self.sh(sb, io.pack_remote_cmd(str(req["remote"]), tgz), 600)
        if code == 3:
            raise ProviderError(f"no such path in the box: {req['remote']}", "bad_request")
        if code:
            raise ProviderError(f"tar of {req['remote']} failed: {err[-300:]}", "transfer")
        data = bytes(sb.fs.download_file(tgz))
        self.short(sb, f"rm -f {tgz}")
        name = str(req["remote"]).rstrip("/").rsplit("/", 1)[-1]
        io.unpack_local(data, str(req["local"]), out.strip().endswith("DIR"), name)
        return {}

    def op_destroy(self, req: dict) -> dict:
        try:
            sb = self.box(str(req["id"]), any_state=True)
        except ProviderError as e:
            if e.kind == "gone":
                return {}
            raise
        if _state(sb) not in DONE:
            self.client().delete(sb, timeout=120, wait=True)  # wait, so a list right after no longer shows it
        return {}

    def op_list(self, req: dict) -> dict:
        if req.get("snapshots"):
            return self.list_snapshots(io.labels_of(req))
        sdk = _sdk()
        want = io.labels_of(req)
        boxes = []
        for sb in self.client().list(sdk.ListSandboxesQuery(labels=want or None)):
            md = dict(sb.labels or {})
            if _state(sb) in DONE or not io.matches(md, want):
                continue
            row = {"id": sb.id, "labels": md, "created": _iso(sb.created_at), "state": _state(sb)}
            stopped = getattr(sb, "updated_at", None)
            if _state(sb) in STOPPED and stopped:  # a host bills it only up to here
                row["stopped"] = _iso(stopped)
            boxes.append(row)
        return {"boxes": boxes}

    def op_extend(self, req: dict) -> dict:
        life = int(req.get("life_s") or 0)
        if life <= 0:
            raise ProviderError("daytona boxes end after at most 24 h: extend needs a life_s", "unsupported")
        sb = self.box(str(req["id"]))
        created = _parse(sb.created_at)
        age = (datetime.now(timezone.utc) - created).total_seconds() if created else 0
        sb.set_ttl(max(1, math.ceil((age + life) / 60)))  # ttl counts from create
        return {}

    def op_network(self, req: dict) -> dict:
        """Set a running box's network mode, then read it back: {} means the record holds it."""
        mode = req.get("network") or "open"
        need_mode(self.CAPS, mode)
        sid = str(req["id"])
        sb = self.box(sid)
        allow = self.allow_list(req) if mode == "package" else ""
        if mode == "none":
            sb.update_network_settings(network_block_all=True)
        elif mode == "package":
            sb.update_network_settings(network_block_all=False, domain_allow_list=allow)
        else:
            sb.update_network_settings(network_block_all=False, domain_allow_list="")
        sb = self.box(sid)  # a fresh read of the record, not the call's echo
        block = getattr(sb, "network_block_all", None)
        domains = _split(getattr(sb, "domain_allow_list", None))
        cidrs = _split(getattr(sb, "network_allow_list", None))
        ok = (
            not cidrs
            and {
                "none": block is True,
                "package": not block and domains == _split(allow),
                "open": not block and not domains,
            }[mode]
        )
        if not ok:
            raise ProviderError(
                f"box {sid} did not take network {mode!r} (block_all={block}, domains={len(domains)}, cidrs={len(cidrs)})",
                "other",
            )
        return {}

    def prebuilt(self, req: dict) -> str:
        """options.prebuilt's image for the create's `prebuilt` name; "" = none (also with `from` or `image`)."""
        name = str(req.get("prebuilt") or "")
        if not name or req.get("from") or req.get("image"):
            return ""
        ref = (self.config.get("prebuilt") or {}).get(name, "")
        return ref.strip() if isinstance(ref, str) else ""

    def own_snapshot(self, name: str, cpu: int, mem: int, disk: int, labels: dict | None) -> str:
        if not name.startswith(self.prefix()):
            raise ProviderError(f"snapshot {name!r} is not a {self.prefix()}* snapshot", "image")
        want = str((labels or {}).get("install") or "")[:8]
        if want and self.snap_labels(name).get("install") != want:
            raise ProviderError(f"snapshot {name!r} is not this install's", "image")
        try:
            snap = self.client().snapshot.get(name)
        except Exception as e:  # noqa: BLE001
            if classify(e) == "gone":
                raise ProviderError(f"snapshot not found: {name}", "image") from None
            raise
        st = _state(snap)
        if st != "active":
            raise ProviderError(f"snapshot {name} is {st}, not active (still saving, or broken)", "image")
        have = (_num(getattr(snap, "cpu", 0)), _num(getattr(snap, "mem", 0)), _num(getattr(snap, "disk", 0)))
        if have[0] < cpu or have[1] < mem or have[2] < disk:
            raise ProviderError(
                f"snapshot {name} is {have[0]} vCPU / {have[1]} GiB / {have[2]} GiB, asked {cpu}/{mem}/{disk}", "size"
            )
        return name

    def snap_state(self, d, name: str) -> str:
        try:
            return _state(d.snapshot.get(name))
        except Exception as e:  # noqa: BLE001
            if classify(e) not in ("outage", "rate", "gone"):
                raise
            return "not listed yet"

    def save_start(self, req: dict) -> dict:
        sb = self.box(str(req["id"]))
        name = self.snap_name(req, sb.id)
        api, model = getattr(sb, "_sandbox_api", None), _snapshot_request()
        if api is None or model is None:  # no raw request in this SDK: save in this call (blocks until done)
            sb.create_snapshot(name, timeout=float(self.config.get("snapshot_wait_s", 900)))
            return {"snapshot": name, "ready": True}
        # the SDK's create_snapshot waits for the whole save; this asks for it and answers at once
        api.create_sandbox_snapshot(sb.id, model(name=name))
        return {"snapshot": name, "ready": False}

    def save_wait(self, sid: str, name: str) -> dict:
        """Until the box is back from saving and the snapshot active, under one deadline; any other end state fails."""
        limit = float(self.config.get("snapshot_wait_s", 900))
        d, deadline, last, back = self.client(), self.clock() + limit, "", False
        while self.clock() < deadline:
            if not back:
                try:
                    back = _state(d.get(sid)) != "snapshotting"
                except Exception as e:  # noqa: BLE001
                    k = classify(e)
                    if k not in ("gone", "outage", "rate"):
                        raise
                    back = k == "gone"
            last = self.snap_state(d, name)
            if last == "active" and back:
                return {"snapshot": name, "ready": True}
            if last not in SAVING and last != "active":
                break
            self.sleep(5)
        raise ProviderError(
            f"snapshot {name} is {last or 'unknown'} (box back: {back}) after {int(limit)}s, not active"
        )

    def op_snapshot(self, req: dict) -> dict:
        if req.get("start"):
            return self.save_start(req)
        if req.get("snapshot"):
            name = str(req["snapshot"])
            if not name.startswith(self.prefix()):
                raise ProviderError(f"snapshot {name!r} is not a {self.prefix()}* snapshot", "bad_request")
            return self.save_wait(str(req["id"]), name)
        # one call: start and wait; on any failure (or a kill) try to drop it, since the caller got no name
        start = self.save_start(req)
        name = start["snapshot"]
        if start["ready"]:
            return {"snapshot": name, "ready": True}
        try:
            return self.save_wait(str(req["id"]), name)
        except BaseException:
            try:
                self.op_drop_snapshot({"snapshot": name})
            except Exception:  # noqa: BLE001 - best effort; a snapshot list finds it by its name
                pass
            raise

    def op_drop_snapshot(self, req: dict) -> dict:
        name = str(req.get("snapshot") or "")
        if not name.startswith(self.prefix()):
            raise ProviderError(f"snapshot {name!r} is not a {self.prefix()}* snapshot", "bad_request")
        d = self.client()
        try:
            snap = d.snapshot.get(name)
        except Exception as e:  # noqa: BLE001
            if classify(e) == "gone":
                return {}
            raise
        if _state(snap) in SAVING:  # Daytona answers ok to a delete while it saves, and keeps the snapshot
            raise ProviderError(f"snapshot {name} is still saving ({_state(snap)}); drop it once saved", "other")
        try:
            d.snapshot.delete(snap)
        except Exception as e:  # noqa: BLE001
            if classify(e) != "gone":
                raise
        st = self.snap_state(d, name)
        if st not in ("not listed yet", "removing"):
            raise ProviderError(f"snapshot {name} is still {st} after its delete", "other")
        return {}

    def list_snapshots(self, want: dict) -> dict:
        d, out, page = self.client(), [], 1
        keys_ = {k: v for k, v in want.items() if k in ("install", "folder", "tail")}
        while True:
            r = d.snapshot.list(page=page, limit=200)
            for s in r.items:
                name = str(s.name)
                if not name.startswith(self.prefix()):
                    continue
                lab = self.snap_labels(name)
                if any(lab.get(k) != str(v)[:8] for k, v in keys_.items()):
                    continue
                out.append({"name": name, "created": _iso(s.created_at), "state": _state(s), "labels": lab})
            if page >= int(getattr(r, "total_pages", 1) or 1):
                return {"snapshots": out}
            page += 1

    def op_pause(self, req: dict) -> dict:
        self.no_ephemeral("pause")
        self.box(str(req["id"])).stop(timeout=120)
        return {}

    def op_resume(self, req: dict) -> dict:
        self.no_ephemeral("resume")
        self.box(str(req["id"])).start(timeout=120)
        return {}

    def no_ephemeral(self, op: str) -> None:
        if self.ephemeral:
            raise ProviderError(f"daytona: no {op} with options.ephemeral (a stopped box is deleted)", "unsupported")

    def op_url(self, req: dict) -> dict:
        sb = self.box(str(req["id"]))
        life = int(self.config.get("url_ttl_s", 3600))
        u = sb.create_signed_preview_url(int(req["port"]), expires_in_seconds=life)
        return {"url": getattr(u, "url", None) or str(u)}


# ================================================================ current platform (api.daytona.com)


class DaytonaV2(DaytonaProvider):
    """Daytona's current platform through the 2.x SDK's `.v2` client (project keys)."""

    CAPS = CAPS_V2

    @property
    def persistent(self) -> bool:
        return bool(self.config.get("persistent"))

    def capabilities(self) -> Capabilities:
        """options.persistent adds pause and resume (only a persistent V2 box can pause). options.tier_max =
        {cpu, mem_gib, disk_gib} sets the per-box caps to the org's plan."""
        from dataclasses import replace

        caps = self.CAPS
        if self.persistent:
            caps = replace(caps, pause=True, ops=[*caps.ops, "pause", "resume"])
        tm = self.config.get("tier_max") or {}
        if not tm:
            return caps
        return replace(
            caps,
            max_cpu=float(tm.get("cpu") or caps.max_cpu),
            max_mem_gib=float(tm.get("mem_gib") or caps.max_mem_gib),
            max_disk_gib=float(tm.get("disk_gib") or caps.max_disk_gib),
        )

    def box_tag(self, box_id: str) -> str:
        """8 lowercase letters and digits of a V2 id (sbx_AbCd... has an underscore and capitals)."""
        return (re.sub(r"[^a-z0-9]", "", str(box_id).removeprefix("sbx_").lower()) + "00000000")[:8]

    def client(self, idle_s: float = 0):
        """The v2 client; idle_s replaces the SDK's 60 s request_timeout (for a file transfer: its idle bound)."""
        sdk2 = _sdk2()
        kw = {"request_timeout": idle_s} if idle_s else {}
        return sdk2.root.Daytona(sdk2.root.DaytonaConfig(api_key=self.secret, **kw)).v2

    def box(self, sid: str, idle_s: float = 0):
        try:
            sb = self.client(idle_s).get(sid)
        except Exception as e:  # noqa: BLE001
            if classify(_kinded(e)) == "gone":
                raise ProviderError(f"box {sid} is gone", "gone") from None
            raise
        if _state(sb) in DONE_V2:
            raise ProviderError(f"box {sid} is gone ({_state(sb)})", "gone")
        return sb

    def awake(self, sid: str, idle_s: float = 0):
        """The box, running: a persistent box found paused or stopped (by a pause, or by Daytona) is woken first."""
        sb = self.box(sid, idle_s)
        if self.persistent and _state(sb) in ASLEEP_V2:
            self.wake(sb, 0)
        return sb

    def wake(self, sb, life_s: int) -> None:
        """Resume a paused box (start a stopped one) and set its delete timeout to the life it has left: life_s when
        given, else the timeout_at read before the resume (Daytona re-arms the full budget on every start and resume).
        A box past the end of its life is deleted and fails kind gone."""
        st = _state(sb)
        if st in ("pausing", "stopping"):
            sb.wait(until=["paused", "stopped"], timeout=120)
            st = _state(sb)
        now = time.time()
        end = now + life_s if life_s > 0 else _life_end(sb)
        if end is not None and end <= now + LIFE_SLACK_S:
            try:
                self.client().delete(sb.id, timeout=120)
            except Exception:  # noqa: BLE001 - its delete timeout or the host's reaper still ends it
                pass
            raise ProviderError(f"box {sb.id} is gone: its life ended while it was {st}", "gone")
        if st == "paused":
            sb.resume(**self.wake_wait())  # memory and processes kept
        elif st == "stopped":
            sb.start(**self.wake_wait())  # disk kept, processes lost
        elif not life_s:
            return  # already running: its timeout was not re-armed
        if end is not None:
            self.arm(sb, max(60, math.ceil(end - time.time())))

    def wake_wait(self) -> dict:
        """A resume or start with no free capacity queues at Daytona, up to a day by default, and a client that gives
        up does not cancel it: the box would wake later with nobody using it. So the server gets a short deadline."""
        queue = max(1, int(self.config.get("wake_queue_s", WAKE_QUEUE_S)))
        return {"timeout": queue + BOOT_S, "queue_timeout_seconds": queue}

    def arm(self, sb, life: int) -> None:
        """Delete the box life seconds from now (the timeout re-anchors from now; older servers counted it from
        create, so the box's age is added when the deadline read back is short)."""
        want = datetime.now(timezone.utc).timestamp() + life
        lc = sb.update_lifecycle_policy(timeout_seconds=life, on_timeout="delete")
        at = _parse(getattr(lc, "timeout_at", None))
        if at and at.timestamp() < want - 120:
            created = _parse(sb.created_at)
            age = (datetime.now(timezone.utc) - created).total_seconds() if created else 0
            sb.update_lifecycle_policy(timeout_seconds=int(age + life), on_timeout="delete")

    def policy(self, mode: str, req: dict) -> dict:
        if mode == "none":
            return {"block_all": True, "allow_cidrs": [], "allow_domains": []}
        if mode == "package":
            hosts = package_hosts(self.config, req)
            if len(hosts) > MAX_PACKAGE_HOSTS:
                raise ProviderError(f"Daytona takes at most {MAX_PACKAGE_HOSTS} package hosts", "bad_request")
            return {"block_all": True, "allow_cidrs": [], "allow_domains": hosts}  # Daytona: domains need block_all
        return {"block_all": False, "allow_cidrs": [], "allow_domains": None}

    def check_policy(self, sb, mode: str, want: dict, wait_s: float = 60) -> None:
        """Read the policy back until the applied one is the wanted mode, else fail."""
        end = self.clock() + wait_s
        while True:
            info = sb.get_network_policy()
            got = getattr(info, "applied", None)
            if got is None and want == self.policy("open", {}) and not getattr(info, "desired_revision", 0):
                return  # no policy ever set: open
            if (
                got is not None
                and _policy_mode(got, want)
                and getattr(info, "applied_revision", 0) == getattr(info, "desired_revision", 0)
            ):
                return
            failed = str(getattr(info, "status", "") or "").lower() in ("failed", "error", "rejected")
            if failed or self.clock() > end:  # "pending" with an error like "waiting for a live runner" is transient
                raise ProviderError(
                    f"box {sb.id} did not take network {mode!r} (status {getattr(info, 'status', None)}, "
                    f"error {getattr(info, 'error', None)})",
                    "other",
                )
            self.sleep(1)

    def sh(self, sb, cmd: str, timeout: float = 600, on_output: OutputFn | None = None, cwd=None, env=None):
        """(exit, stdout, stderr): a started process whose log stream is followed; timeout in the guest (124)."""
        argv = ["sh", "-c", cmd]
        if timeout:
            argv = ["timeout", "-k", "5", str(int(math.ceil(timeout)))] + argv
        h = sb.process.start(argv=argv, cwd=cwd or None, env=env or None)
        col = io.Collector(on_output)
        cursor, result, fails = None, None, 0
        start = self.clock()
        while result is None:
            try:
                for ev in h.stream_logs(cursor=cursor):
                    cursor = getattr(ev, "cursor", None) or cursor
                    kind = getattr(ev, "type", "")
                    if kind == "log":
                        fr = ev.frame
                        col.add("stderr" if fr.channel == "stderr" else "stdout", fr.data)
                    elif kind == "state":
                        result = ev.result
                    elif kind == "eof":
                        break
                if result is None:
                    result = h.wait(timeout=POLL_CALL_S)
                    if getattr(result, "exit_code", None) is None and not getattr(result, "signal", None):
                        result = None  # still running: follow the stream again
            except Exception as e:  # noqa: BLE001 - a dropped stream: resume from the cursor
                if classify(_kinded(e)) != "outage" or fails >= 5:
                    raise
                fails += 1
                self.sleep(min(2 * fails, 10))
            if result is None and timeout and self.clock() - start > timeout + GRACE_S:
                try:
                    h.kill(signal="KILL")
                except Exception:  # noqa: BLE001
                    pass
                return 124, col.text("stdout"), col.text("stderr") + f"\n[no exit code {GRACE_S}s past the limit]"
        code = getattr(result, "exit_code", None)
        if code is None:
            sig = str(getattr(result, "signal", "") or "")
            return 128 + SIGNALS.get(sig.upper().removeprefix("SIG"), 0), col.text("stdout"), col.text("stderr")
        return int(code), col.text("stdout"), col.text("stderr")

    # ------------------------------------------------------------ ops

    def resources(self, vcpu: int, mem: int, disk: int) -> dict:
        """Cores and MiB for Resources (SDK 2.16 deprecates the GiB fields). options.cpu_max caps the CPU the box boots with (nproc): "ask" = the asked
        size (a fixed shape), a number = that many vCPU (never below the ask); unset = Daytona's deployment cap,
        so a box bursts past its guaranteed cores."""
        cores = max(1, math.ceil(vcpu / 2))  # 1 core = 2 vCPU
        res: dict[str, Any] = {"cpu": cores, "memory_mib": mem * 1024}
        cap = self.config.get("cpu_max")
        if cap == "ask":
            res["cpu_max"] = cores
        elif cap not in (None, "", 0):
            try:
                res["cpu_max"] = max(cores, math.ceil(float(cap)) / 2)
            except (TypeError, ValueError):
                raise ProviderError(
                    f'daytona options.cpu_max {cap!r}: want "ask" or a vCPU count', "bad_request"
                ) from None
        if disk:
            res["disk_mib"] = disk * 1024
        return res

    def image_id(self, d, image: str) -> str:
        """A V2 image name or img_ id as is; a registry ref (has / : or @) imported once and reused by its img_ id.
        The cache (state dir, per ref; a digest-pinned ref never changes) is checked with a read, and a tag is
        imported again after options.image_refresh_s (default 86400), so a moved tag is picked up."""
        if not _registry_ref(image) or self.config.get("import_images") is False:
            return image
        cache = _read_json(_images_path())
        rec = cache.get(image) or {}
        fresh = "@sha256:" in image or time.time() - float(rec.get("at") or 0) < float(
            self.config.get("image_refresh_s", 86400)
        )
        if rec.get("id") and fresh:
            try:
                if str(d.images.get(rec["id"]).status).lower() == "ready":
                    return str(rec["id"])
            except Exception as e:  # noqa: BLE001
                if classify(_kinded(e)) not in ("gone", "image"):
                    raise
        try:
            # an image takes one region, not a group: `us` is refused "too broad" (live 2026-12-16); unset = the
            # server's pick (us-east-ash-1), which `us` boxes create from
            img = d.images.pull(
                image,
                region=self.config.get("image_region") or None,
                timeout=float(self.config.get("import_timeout_s", 900)),
            )
        except Exception as e:  # noqa: BLE001
            k = classify(_kinded(e))
            raise ProviderError(
                f"import of {image} failed: {e}", k if k in ("auth", "quota", "credit") else "image"
            ) from None
        if str(img.status).lower() != "ready":
            raise ProviderError(f"import of {image} ended {img.status}: {getattr(img, 'error', '')}", "image")
        cache[image] = {"id": img.id, "at": time.time()}
        _write_json(_images_path(), cache)
        return str(img.id)

    def op_create(self, req: dict) -> dict:
        mode = req.get("network") or "open"
        need_mode(self.CAPS, mode)
        vcpu = max(1, math.ceil(float(req.get("cpu") or 1)))
        mem = max(1, math.ceil(float(req.get("mem_gib") or 1)))
        disk = math.ceil(float(req.get("disk_gib") or 0))
        labels = io.create_labels(req)
        from ..guard import REF_LABEL

        limit = max(1, int(self.config.get("create_timeout_s", 300)))
        kw: dict[str, Any] = dict(
            name=req.get("name") or None,
            labels=labels,
            lifecycle_policy={"timeout_seconds": int(req.get("life_s") or 3600), "on_timeout": "delete"},
            region=self.config.get("region", "us"),
            idempotency_key=labels[REF_LABEL],  # a create retried after a lost answer is not made twice
            # the server's deadline to place and boot the box (its default is a day); the client waits a bit longer
            create_timeout_seconds=limit,
            wait_seconds=limit + 15,
        )
        if self.persistent:  # no idle pause or stop handed down by the project: the host pauses its boxes itself
            kw["lifecycle_policy"]["idle_expiry_seconds"] = IDLE_DISABLED
        d = self.client()
        sdk2 = _sdk2()
        want = self.policy(mode, req)
        snap = str(req.get("from") or "")
        if snap:  # checked before the create: no box waits on a snapshot still saving or another install's
            self.own_snapshot(d, snap, req.get("labels"))
        else:
            image = self.image_id(d, req.get("image") or self.config.get("image") or V2_IMAGE)
        try:
            if snap:  # create_from_snapshot takes no network_policy, size or user: the snapshot's own
                sb = d.create_from_snapshot(snap, **kw)
            else:
                if mode != "open":
                    kw["network_policy"] = want
                user = self.config.get("image_user", "root")  # an image whose user cannot make /work runs as root
                if user:
                    kw["user"] = str(user)
                if self.persistent:
                    kw["persistent"] = True
                sb = d.create(image, resources=sdk2.v2.Resources(**self.resources(vcpu, mem, disk)), **kw)
        except BaseException as e:  # the box may exist although the call failed (a wait that ran out)
            # a terminal create names its box (sandbox_id); else find it by its ref label
            made_id = str(getattr(e, "sandbox_id", "") or "") or getattr(self._find_ref(d, labels[REF_LABEL]), "id", "")
            if made_id:
                _safe.cleanup_or_raise(e, made_id, lambda: self.op_destroy({"id": made_id}))  # a gone box is fine
            if getattr(e, "reason", None) == "boot_timed_out":  # placed but never booted: Daytona's fault, not "gone"
                raise ProviderError(f"{type(e).__name__}: {e}", "outage") from None
            raise
        try:
            sb.wait(until="started", timeout=120)
            sb.refresh_data()  # the create answer may lack the resources given
            if snap and (_num(sb.cpu) * 2 < vcpu or _gib(sb.memory_mib) < mem):
                raise ProviderError(
                    f"snapshot box is {_num(sb.cpu) * 2} vCPU / {_gib(sb.memory_mib)} GiB, asked {vcpu}/{mem}", "size"
                )
            if snap:  # the snapshot may carry its box's policy: set the asked one whatever the mode
                info = sb.get_network_policy()
                sb.update_network_policy(network_policy=want, if_match=info.etag)
            if mode != "open" or snap:
                self.check_policy(sb, mode, want)
            code, _, err = self.sh(sb, io.MKWORK, 60)
            if code:
                raise ProviderError("mkdir /work failed: " + err[-300:], "other")
        except BaseException as e:  # never leave a half made box billing
            _safe.cleanup_or_raise(e, sb.id, lambda: d.delete(sb.id, timeout=120))
            raise
        return {
            "id": sb.id,
            "cpu": _num(sb.cpu) * 2 or vcpu,
            "mem_gib": _gib(sb.memory_mib) or mem,
            "disk_gib": _gib(sb.disk_mib),
        }

    def _find_ref(self, d, ref: str):
        """The box carrying this allbox-ref label, or None (also when the listing fails)."""
        from ..guard import REF_LABEL

        try:
            for sb in d.iter():
                if (sb.labels or {}).get(REF_LABEL) == ref and _state(sb) not in DONE_V2:
                    return sb
        except Exception:  # noqa: BLE001 - the pending ledger row still finds it by ref later
            return None
        return None

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        sb = self.awake(str(req["id"]))
        timeout = req.get("timeout_s") or 0
        env = _safe.check_env(req.get("env"))
        code, out, err = self.sh(sb, str(req["cmd"]), timeout, on_output, req.get("cwd"), env)
        if code == 124 and timeout:
            err += f"\n[timed out after {timeout}s]"
        return {"exit": int(code), "stdout": out[-CAP:], "stderr": err[-CAP:]}

    def op_put(self, req: dict) -> dict:
        sb = self.awake(str(req["id"]), float(self.config.get("put_idle_s", PUT_IDLE_S)))
        data, is_dir = io.pack_req(req, self.config)
        tgz = io.tmp_name()
        # upload_file, not write_bytes: write_bytes sends the whole body as one write under the request timeout, so a
        # big tar on a slow link failed while its bytes were still moving. upload_file sends 64 KiB at a time, each
        # with its own timeout: only a stalled upload fails.
        with tempfile.NamedTemporaryFile(prefix="allbox-put-", suffix=".tgz") as f:
            f.write(data)
            f.flush()
            io.retry(lambda: sb.fs.upload_file(f.name, tgz), sleep=self.sleep)
        name = str(req["local"]).rstrip("/").rsplit("/", 1)[-1]
        code, _, err = self.sh(sb, io.unpack_remote_cmd(tgz, str(req["remote"]), is_dir, name), 600)
        if code:
            self.sh(sb, f"rm -f {tgz}", 60)
            raise ProviderError(f"unpack into {req['remote']} failed: {err[-300:]}", "transfer")
        return {}

    def op_get(self, req: dict) -> dict:
        sb = self.awake(str(req["id"]))
        remote = str(req["remote"])
        if req.get("file"):
            io.write_file(bytes(_path_read(remote, lambda: sb.fs.read_bytes(remote))), str(req["local"]))
            return {}
        tgz = io.tmp_name()
        code, out, err = self.sh(sb, io.pack_remote_cmd(remote, tgz), 600)
        if code == 3:
            raise ProviderError(f"no such path in the box: {remote}", "bad_request")
        if code:
            raise ProviderError(f"tar of {remote} failed: {err[-300:]}", "transfer")
        try:
            data = bytes(sb.fs.read_bytes(tgz))
        finally:
            self.sh(sb, f"rm -f {tgz}", 60)
        io.unpack_local(data, str(req["local"]), out.strip().endswith("DIR"), remote.rstrip("/").rsplit("/", 1)[-1])
        return {}

    def op_destroy(self, req: dict) -> dict:
        try:
            sb = self.box(str(req["id"]))
        except ProviderError as e:
            if e.kind == "gone":
                return {}
            raise
        try:
            self.client().delete(sb.id, timeout=120)  # waits until destroyed
        except Exception as e:  # noqa: BLE001
            if classify(_kinded(e)) != "gone":
                raise
        return {}

    def op_list(self, req: dict) -> dict:
        if req.get("snapshots"):
            return self.list_snapshots(io.labels_of(req))
        want = io.labels_of(req)
        boxes = []
        for sb in self.client().iter():  # the listing, not search (search lags new boxes)
            md = dict(sb.labels or {})
            if _state(sb) in DONE_V2 or not io.matches(md, want):
                continue
            boxes.append({"id": sb.id, "labels": md, "created": _iso(sb.created_at), "state": _state(sb)})
        return {"boxes": boxes}

    def op_extend(self, req: dict) -> dict:
        life = int(req.get("life_s") or 0)
        if life <= 0:
            raise ProviderError("daytona boxes end after at most 24 h: extend needs a life_s", "unsupported")
        self.arm(self.box(str(req["id"])), life)  # a paused box keeps sleeping: its wake reads this deadline
        return {}

    def op_network(self, req: dict) -> dict:
        mode = req.get("network") or "open"
        need_mode(self.CAPS, mode)
        sb = self.awake(str(req["id"]))
        want = self.policy(mode, req)
        info = sb.get_network_policy()
        sb.update_network_policy(network_policy=want, if_match=info.etag)
        self.check_policy(sb, mode, want)
        return {}

    def op_url(self, req: dict) -> dict:
        sb = self.awake(str(req["id"]))
        link = sb.ports.signed_preview_link(
            int(req["port"]), expires_in_seconds=int(self.config.get("url_ttl_s", 3600))
        )
        return {"url": link.url}

    # ------------------------------------------------------------ snapshots (memory and disk; key needs write:snapshots)

    def own_snapshot(self, d, name: str, labels: dict | None) -> str:
        if not name.startswith(self.prefix()):
            raise ProviderError(f"snapshot {name!r} is not a {self.prefix()}* snapshot", "image")
        want = str((labels or {}).get("install") or "")[:8]
        if want and self.snap_labels(name).get("install") != want:
            raise ProviderError(f"snapshot {name!r} is not this install's", "image")
        st = self.snap_state(d, name)
        if st != "ready":
            raise ProviderError(f"snapshot {name} is {st}, not ready (still saving, or broken)", "image")
        return name

    def snap_state(self, d, name: str) -> str:
        try:
            return str(d.snapshots.get(name).status).lower()
        except Exception as e:  # noqa: BLE001
            if classify(_kinded(e)) not in ("outage", "rate", "gone"):
                raise
            return "not listed yet"

    def op_snapshot(self, req: dict) -> dict:
        """{"id", "start": true} asks and answers at once (ready false); {"id", "snapshot": NAME} waits; {"id"}
        both, dropping the snapshot on a failed wait. The box keeps running."""
        if req.get("snapshot"):
            name = str(req["snapshot"])
            if not name.startswith(self.prefix()):
                raise ProviderError(f"snapshot {name!r} is not a {self.prefix()}* snapshot", "bad_request")
            return self.save_wait(name)
        sb = self.awake(str(req["id"]))
        name = self.snap_name(req, sb.id)
        sb.create_snapshot(name)
        if req.get("start"):
            return {"snapshot": name, "ready": False}
        try:
            return self.save_wait(name)
        except BaseException:
            try:
                self.op_drop_snapshot({"snapshot": name})
            except Exception:  # noqa: BLE001 - best effort; a snapshot list finds it by its name
                pass
            raise

    def save_wait(self, name: str) -> dict:
        limit = float(self.config.get("snapshot_wait_s", 900))
        d, deadline, last = self.client(), self.clock() + limit, ""
        while self.clock() < deadline:
            last = self.snap_state(d, name)
            if last == "ready":
                return {"snapshot": name, "ready": True}
            if last in ("failed", "error"):
                break
            self.sleep(2)
        raise ProviderError(f"snapshot {name} is {last or 'unknown'} after {int(limit)}s, not ready")

    def op_drop_snapshot(self, req: dict) -> dict:
        name = str(req.get("snapshot") or "")
        if not name.startswith(self.prefix()):
            raise ProviderError(f"snapshot {name!r} is not a {self.prefix()}* snapshot", "bad_request")
        d = self.client()
        st = self.snap_state(d, name)
        if st == "not listed yet":
            return {}
        if st not in ("ready", "failed", "error"):
            raise ProviderError(f"snapshot {name} is still saving ({st}); drop it once saved", "other")
        try:
            d.snapshots.delete(name)
        except Exception as e:  # noqa: BLE001
            if classify(_kinded(e)) != "gone":
                raise
        st = self.snap_state(d, name)
        if st not in ("not listed yet", "deleting", "deleted", "destroying", "destroyed"):
            raise ProviderError(f"snapshot {name} is still {st} after its delete", "other")
        return {}

    def list_snapshots(self, want: dict) -> dict:
        keys_ = {k: v for k, v in want.items() if k in ("install", "folder", "tail")}
        out = []
        for s in self.client().snapshots.iter():
            name = str(s.name)
            if not name.startswith(self.prefix()):
                continue
            lab = self.snap_labels(name)
            if any(lab.get(k) != str(v)[:8] for k, v in keys_.items()):
                continue
            out.append({"name": name, "created": _iso(s.created_at), "state": str(s.status).lower(), "labels": lab})
        return {"snapshots": out}

    # ------------------------------------------------------------ pause (persistent boxes only)

    def op_pause(self, req: dict) -> dict:
        """Pause (memory and processes kept); a box already paused or pausing is no error."""
        self.need_persistent("pause")
        sb = self.box(str(req["id"]))
        st = _state(sb)
        if st == "pausing":
            sb.wait(until="paused", timeout=120)
        elif st != "paused":
            sb.pause(timeout=120)
        return {}

    def op_resume(self, req: dict) -> dict:
        """Resume a paused box (start a stopped one) with its delete timeout set to the life it has left (life_s,
        else the deadline it had); a running box is no error."""
        self.need_persistent("resume")
        self.wake(self.box(str(req["id"])), int(req.get("life_s") or 0))
        return {}

    def need_persistent(self, op: str) -> None:
        if not self.persistent:
            raise ProviderError(
                f"daytona: {op} needs options.persistent = true (a V2 box must be persistent)", "unsupported"
            )


def _registry_ref(image: str) -> bool:
    """A registry ref (python:3.12-slim, ghcr.io/x/y) rather than a V2 image name or img_ id."""
    return not image.startswith("img_") and any(c in image for c in "/:@")


def _images_path():
    from .. import config

    return config.state_dir() / "providers" / "daytona" / "v2-images.json"


def _read_json(path) -> dict:
    try:
        got = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _write_json(path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        os.replace(tmp, path)
    except OSError:  # noqa: S110 - unsaved, the next create imports again (Daytona dedupes nothing, ~6 s)
        pass


def _policy_mode(got, want: dict) -> bool:
    block = bool(getattr(got, "block_all", False))
    cidrs = list(getattr(got, "allow_cidrs", None) or [])
    domains = sorted(getattr(got, "allow_domains", None) or [])
    if cidrs:
        return False  # CIDRs would widen any mode
    if want["allow_domains"]:
        return block and sorted(want["allow_domains"]) == domains
    if want["block_all"]:
        return block and not domains
    return not block and not domains


def _snapshot_request():
    """The raw API's CreateSandboxSnapshot model (start a save without waiting), or None."""
    try:
        from daytona_api_client.models.create_sandbox_snapshot import CreateSandboxSnapshot
    except ImportError:
        return None
    return CreateSandboxSnapshot


_MADE = re.compile(
    r"sandbox ([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}) (?:was created|entered error)", re.I
)


def _made_by(d, e: BaseException):
    """The sandbox a failed create names as made anyway, looked up; None when it names none or the lookup fails."""
    m = _MADE.search(str(e))
    if not m:
        return None
    try:
        return d.get(m.group(1))
    except Exception:  # noqa: BLE001 - its TTL still ends it
        return None


def _path_read(remote: str, fn):
    """fn() reading a path in a box already looked up: a not-found is the path, not the box (bad_request)."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        if classify(_kinded(e)) == "gone":
            raise ProviderError(f"no such path in the box: {remote}", "bad_request") from None
        raise


def _num(v) -> float | int:
    try:
        f = float(v or 0)
    except (TypeError, ValueError):
        return 0
    return int(f) if f == int(f) else f


def _gib(mib) -> float | int:
    """A V2 MiB size as GiB (0 when not reported)."""
    return _num(round(_num(mib) / 1024, 2))


def _kinded(e: BaseException) -> BaseException:
    """2.x SDK error types to kinds before text matching."""
    if isinstance(e, ProviderError):
        return e
    for kind, names in V2_ERROR_KINDS:
        if type(e).__name__ in names:
            return ProviderError(f"{type(e).__name__}: {e}", kind)
    return e


def _new_session(sb, sid: str) -> None:
    try:
        sb.process.create_session(sid, request_timeout=POLL_CALL_S)
    except Exception as e:  # noqa: BLE001
        if "already exist" not in str(e).lower():  # a retry after a dropped answer finds it made: fine
            raise


def _life_end(sb) -> float | None:
    """When a V2 box's delete timeout falls due (epoch seconds), from its lifecycle policy; None when it has none."""
    try:
        lc = sb.lifecycle_policy
    except Exception:  # noqa: BLE001 - a handle without the field
        return None
    act = getattr(lc, "on_timeout", None) if lc is not None else None
    if str(getattr(act, "value", act) or "") != "delete":
        return None
    at = _parse(getattr(lc, "timeout_at", None))
    return at.timestamp() if at else None


def _state(sb) -> str:
    return str(getattr(sb.state, "value", sb.state)).lower()


def _build_failed(e: BaseException) -> bool:
    """The create ended on a box in build_failed (the 0.x SDK's "entered error state: build_failed", the 2.x
    SDK's IMAGE_BUILD_FAILED)."""
    t = (type(e).__name__ + " " + str(e)).lower()
    return "build_failed" in t or "buildfailed" in t


def _rebuilds_path():
    from .. import config

    return config.state_dir() / "providers" / "daytona" / "rebuilds.json"


def _recipe(image: str, layer: list[str]) -> str:
    return hashlib.sha256(json.dumps([image, layer]).encode()).hexdigest()[:16]


def _read_rebuilds() -> dict:
    try:
        got = json.loads(_rebuilds_path().read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _rebuild_gen(image: str, layer: list[str]) -> int:
    """How many times this recipe's build failed here (0 = never): the LABEL that makes its next build new."""
    rec = _read_rebuilds().get(_recipe(image, layer))
    try:
        return max(0, int((rec or {}).get("gen") or 0))
    except (TypeError, ValueError):
        return 0


def _bump_rebuild(image: str, layer: list[str]) -> int:
    """Count one more failed build of this recipe (written whole through a temp file); the new count."""
    path = _rebuilds_path()
    data = _read_rebuilds()
    key = _recipe(image, layer)
    gen = _rebuild_gen(image, layer) + 1
    data[key] = {"image": image, "gen": gen, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        os.replace(tmp, path)
    except OSError:  # noqa: S110 - unsaved, the in-call retry still builds anew; the next create may hit the cache
        pass
    return gen


def _split(v) -> list[str]:
    return sorted(h.strip() for h in (v or "").split(",") if h.strip())


def _iso(t: Any) -> str:
    return t if isinstance(t, str) else (t.isoformat() if t else "")


def _parse(t: Any) -> datetime | None:
    if isinstance(t, datetime):
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
