"""Daytona sandboxes on both of Daytona's platforms. Docker in Docker, GPUs, any image.

Two platforms with their own keys (a key of one gets 401 on the other):

- v2 (default): the current platform, api.daytona.com, project keys. Python SDK `daytona` 2.x, its `.v2` client.
- v1: the older app.daytona.io API, picked by options.platform = "v1" or an options.api_url on another host.
  The 0.x SDK, or a 2.x SDK through its `.v0` client (extra `daytona[v0-sdk]`).

Key DAYTONA_API_KEY. See docs/providers/daytona.md.

v2:
- Labels = Daytona labels; list walks the listing (search lags new boxes) and filters here.
- life_s = lifecycle timeout with on_timeout delete (native TTL). Linux boxes are not persistent: no pause.
- network none = block_all; package = allow_domains; open = default. The applied policy is read back (create and the
  network op) and the op fails unless it holds the asked mode with no CIDRs.
- exec starts a process and follows its log stream (resumed from the cursor when a long stream drops); the guest's
  `timeout` gives exit 124. put/get move one tar.gz through fs.write_bytes / read_bytes.
- Sizes: Daytona counts cores (1 core = 2 vCPU); allbox asks ceil(vCPU / 2) cores and reports vCPU back.

v1:
- Labels = Daytona labels; list filters server side and again here.
- life_s = ttl_minutes: a wall-clock delete counted from create, whatever the state (native TTL). Idle auto-stop
  is off; a stopped box is kept (not ephemeral) so pause/resume works, and the TTL still deletes it.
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
- pause = stop (disk kept, memory and processes lost), resume = start.
"""

from __future__ import annotations

import base64
import math
import os
import shlex
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from ..contract import CAP, Capabilities, OutputFn, Price, Provider, ProviderError, classify, need_mode, package_hosts
from . import _boxio as io

DEFAULT_API_URL = "https://app.daytona.io/api"
DEFAULT_IMAGE = "python:3.12-slim"
DEFAULT_SNAPSHOT_SIZE = (1, 1, 3)  # vCPU, GiB, GiB disk of Daytona's default snapshot
MAX_PACKAGE_HOSTS = 100  # Daytona's limit on domain_allow_list entries
DONE = {"destroyed", "destroying", "error", "build_failed"}
SYNC_MAX = 60
POLL_CALL_S = 30
GRACE_S = 60
CHUNK = 256 * 1024  # bytes of new output fetched per poll and stream
V2_API_URL = "https://api.daytona.com"
V2_IMAGE = "python-3.12-slim"  # a platform image every project can boot
DONE_V2 = {"destroyed", "destroying"}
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


def _sdk():
    """The 0.x-style module: `daytona` 0.x itself, or `daytona.v0` in a 2.x SDK."""
    try:
        import daytona
    except ImportError as e:  # pragma: no cover - depends on the extra
        raise ProviderError("daytona SDK missing: pip install 'allbox[daytona]'", "unsupported") from e
    if hasattr(daytona, "CreateSandboxFromSnapshotParams"):
        return daytona
    try:
        import daytona.v0 as v0  # type: ignore[import-not-found]
    except ImportError as e:  # pragma: no cover
        raise ProviderError("this daytona SDK has no 0.x client: pip install 'daytona<1'", "unsupported") from e
    return v0


def _sdk2():
    """The 2.x SDK: root module (Daytona, DaytonaConfig) and its v2 namespace."""
    try:
        import daytona
    except ImportError as e:  # pragma: no cover - depends on the extra
        raise ProviderError("daytona SDK missing: pip install 'allbox[daytona]'", "unsupported") from e
    if not hasattr(daytona.Daytona, "v2"):
        raise ProviderError(
            "the current Daytona platform needs the 2.x SDK: pip install 'daytona>=2.8,<3'", "unsupported"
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
    notes="Default org tier caps 4 vCPU / 8 GiB / 10 GiB; higher tiers allow more (set config max).",
    price=Price(vcpu_hour=0.0504, gib_hour=0.0162),
)


CAPS_V2 = Capabilities(
    name="daytona",
    network=["none", "package", "open"],
    arch=["x64"],
    ops=["create", "exec", "put", "get", "destroy", "list", "extend", "network", "url"],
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
    notes="Current platform (api.daytona.com). options.platform = v1 for the older app.daytona.io API.",
    price=Price(vcpu_hour=0.0504, gib_hour=0.0162),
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
            raise io.wrap(op, _kinded(e), self.name) from None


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

    def client(self):
        sdk = _sdk()
        url = self.config.get("api_url") or os.environ.get("DAYTONA_API_URL") or DEFAULT_API_URL
        d = sdk.Daytona(sdk.DaytonaConfig(api_key=self.secret, api_url=url, target=self.config.get("target") or "us"))
        return d

    def box(self, sid: str):
        try:
            return self.client().get(sid)
        except Exception as e:  # noqa: BLE001
            if classify(e) == "gone":
                raise ProviderError(f"box {sid} is gone", "gone") from None
            raise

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
            labels=io.labels_of(req),
            auto_stop_interval=0,
            auto_delete_interval=-1,
            ttl_minutes=life_min,
            name=req.get("name") or None,
        )
        if mode == "none":
            common["network_block_all"] = True
        elif mode == "package":
            common["domain_allow_list"] = self.allow_list(req)
        image = req.get("image") or self.config.get("image") or ""
        snap = req.get("from") or self.config.get("snapshot") or ""
        dc, dm, dd = DEFAULT_SNAPSHOT_SIZE
        if not image and not snap and (cpu > dc or mem > dm or disk > dd):
            image = DEFAULT_IMAGE  # the default snapshot is too small: build a sized box from an image
        if image and not req.get("from"):
            params = sdk.CreateSandboxFromImageParams(
                image=image,
                os_user=self.config.get("image_user", "root"),
                resources=sdk.Resources(cpu=cpu, memory=mem, disk=max(disk, dd)),
                **common,
            )
        else:
            params = sdk.CreateSandboxFromSnapshotParams(snapshot=snap or None, **common)
        d = self.client()
        sb = d.create(params, timeout=float(self.config.get("create_timeout_s", 300)))
        try:
            if not image and (sb.cpu < cpu or sb.memory < mem or sb.disk < disk):
                raise ProviderError(
                    f"snapshot box is {sb.cpu} vCPU / {sb.memory} GiB / {sb.disk} GiB, asked {cpu}/{mem}/{disk}", "size"
                )
            r = sb.process.exec(f"sh -c {shlex.quote(io.MKWORK)}", timeout=60)
            if r.exit_code:
                raise ProviderError("mkdir /work failed: " + (r.result or "")[-300:], "other")
        except BaseException:
            d.delete(sb, timeout=120)  # never leave a half made box billing
            raise
        return {"id": sb.id, "cpu": sb.cpu, "mem_gib": sb.memory, "disk_gib": sb.disk}

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        sb = self.box(str(req["id"]))
        timeout = req.get("timeout_s") or 0
        code, out, err = self.sh(sb, io.shell_cmd(str(req["cmd"]), req.get("cwd"), req.get("env")), timeout, on_output)
        if code == 124 and timeout:
            err += f"\n[timed out after {timeout}s]"
        return {"exit": int(code), "stdout": out[-CAP:], "stderr": err[-CAP:]}

    def op_put(self, req: dict) -> dict:
        sb = self.box(str(req["id"]))
        data, is_dir = io.pack(str(req["local"]), req.get("skip"))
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
            io.write_file(bytes(sb.fs.download_file(str(req["remote"]))), str(req["local"]))
            return {}
        tgz = io.tmp_name()
        code, out, err = self.sh(sb, io.pack_remote_cmd(str(req["remote"]), tgz), 600)
        if code == 3:
            raise ProviderError(f"no such path in the box: {req['remote']}", "gone")
        if code:
            raise ProviderError(f"tar of {req['remote']} failed: {err[-300:]}", "transfer")
        data = bytes(sb.fs.download_file(tgz))
        self.short(sb, f"rm -f {tgz}")
        name = str(req["remote"]).rstrip("/").rsplit("/", 1)[-1]
        io.unpack_local(data, str(req["local"]), out.strip().endswith("DIR"), name)
        return {}

    def op_destroy(self, req: dict) -> dict:
        try:
            sb = self.box(str(req["id"]))
        except ProviderError as e:
            if e.kind == "gone":
                return {}
            raise
        if _state(sb) not in DONE:
            self.client().delete(sb, timeout=120, wait=True)  # wait, so a list right after no longer shows it
        return {}

    def op_list(self, req: dict) -> dict:
        sdk = _sdk()
        want = io.labels_of(req)
        boxes = []
        for sb in self.client().list(sdk.ListSandboxesQuery(labels=want or None)):
            md = dict(sb.labels or {})
            if _state(sb) in DONE or not io.matches(md, want):
                continue
            boxes.append({"id": sb.id, "labels": md, "created": _iso(sb.created_at), "state": _state(sb)})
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

    def op_snapshot(self, req: dict) -> dict:
        sb = self.box(str(req["id"]))
        name = f"allbox-snap-{io.tmp_name('').rsplit('-', 1)[-1]}"
        sb.create_snapshot(name)
        return {"snapshot": name}

    def op_drop_snapshot(self, req: dict) -> dict:
        d = self.client()
        try:
            d.snapshot.delete(d.snapshot.get(str(req["snapshot"])))
        except Exception as e:  # noqa: BLE001
            if classify(e) != "gone":
                raise
        return {}

    def op_pause(self, req: dict) -> dict:
        self.box(str(req["id"])).stop(timeout=120)
        return {}

    def op_resume(self, req: dict) -> dict:
        self.box(str(req["id"])).start(timeout=120)
        return {}

    def op_url(self, req: dict) -> dict:
        sb = self.box(str(req["id"]))
        life = int(self.config.get("url_ttl_s", 3600))
        u = sb.create_signed_preview_url(int(req["port"]), expires_in_seconds=life)
        return {"url": getattr(u, "url", None) or str(u)}


# ================================================================ current platform (api.daytona.com)


class DaytonaV2(DaytonaProvider):
    """Daytona's current platform through the 2.x SDK's `.v2` client (project keys)."""

    CAPS = CAPS_V2

    def client(self):
        sdk2 = _sdk2()
        return sdk2.root.Daytona(sdk2.root.DaytonaConfig(api_key=self.secret)).v2

    def box(self, sid: str):
        try:
            sb = self.client().get(sid)
        except Exception as e:  # noqa: BLE001
            if classify(_kinded(e)) == "gone":
                raise ProviderError(f"box {sid} is gone", "gone") from None
            raise
        if _state(sb) in DONE_V2:
            raise ProviderError(f"box {sid} is gone ({_state(sb)})", "gone")
        return sb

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

    def op_create(self, req: dict) -> dict:
        mode = req.get("network") or "open"
        need_mode(self.CAPS, mode)
        vcpu = max(1, math.ceil(float(req.get("cpu") or 1)))
        mem = max(1, math.ceil(float(req.get("mem_gib") or 1)))
        disk = math.ceil(float(req.get("disk_gib") or 0))
        res: dict[str, Any] = {"cpu": max(1, math.ceil(vcpu / 2)), "memory": mem}  # cores; 1 core = 2 vCPU
        if disk:
            res["disk"] = disk
        labels = io.labels_of(req)
        from ..guard import REF_LABEL

        kw: dict[str, Any] = dict(
            name=req.get("name") or None,
            labels=labels,
            lifecycle_policy={"timeout_seconds": int(req.get("life_s") or 3600), "on_timeout": "delete"},
            region=self.config.get("region", "us"),
            idempotency_key=labels.get(REF_LABEL) or None,  # a create retried after a lost answer is not made twice
            wait_seconds=int(self.config.get("create_timeout_s", 300)),
        )
        d = self.client()
        sdk2 = _sdk2()
        if req.get("from"):
            sb = d.create_from_snapshot(str(req["from"]), **kw)
        else:
            if mode != "open":
                kw["network_policy"] = self.policy(mode, req)
            sb = d.create(
                req.get("image") or self.config.get("image") or V2_IMAGE, resources=sdk2.v2.Resources(**res), **kw
            )
        try:
            sb.wait(until="started", timeout=120)
            sb.refresh_data()  # the create answer may lack the resources given
            if mode != "open" or req.get("from"):
                self.check_policy(sb, mode, self.policy(mode, req))
            code, _, err = self.sh(sb, io.MKWORK, 60)
            if code:
                raise ProviderError("mkdir /work failed: " + err[-300:], "other")
        except BaseException:
            d.delete(sb.id, timeout=120)  # never leave a half made box billing
            raise
        return {
            "id": sb.id,
            "cpu": _num(sb.cpu) * 2 or vcpu,
            "mem_gib": _num(sb.memory) or mem,
            "disk_gib": _num(sb.disk),
        }

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        sb = self.box(str(req["id"]))
        timeout = req.get("timeout_s") or 0
        env = {str(k): str(v) for k, v in (req.get("env") or {}).items()}
        code, out, err = self.sh(sb, str(req["cmd"]), timeout, on_output, req.get("cwd"), env)
        if code == 124 and timeout:
            err += f"\n[timed out after {timeout}s]"
        return {"exit": int(code), "stdout": out[-CAP:], "stderr": err[-CAP:]}

    def op_put(self, req: dict) -> dict:
        sb = self.box(str(req["id"]))
        data, is_dir = io.pack(str(req["local"]), req.get("skip"))
        tgz = io.tmp_name()
        io.retry(lambda: sb.fs.write_bytes(tgz, data), sleep=self.sleep)
        name = str(req["local"]).rstrip("/").rsplit("/", 1)[-1]
        code, _, err = self.sh(sb, io.unpack_remote_cmd(tgz, str(req["remote"]), is_dir, name), 600)
        if code:
            self.sh(sb, f"rm -f {tgz}", 60)
            raise ProviderError(f"unpack into {req['remote']} failed: {err[-300:]}", "transfer")
        return {}

    def op_get(self, req: dict) -> dict:
        sb = self.box(str(req["id"]))
        remote = str(req["remote"])
        if req.get("file"):
            io.write_file(bytes(sb.fs.read_bytes(remote)), str(req["local"]))
            return {}
        tgz = io.tmp_name()
        code, out, err = self.sh(sb, io.pack_remote_cmd(remote, tgz), 600)
        if code == 3:
            raise ProviderError(f"no such path in the box: {remote}", "gone")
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
        sb = self.box(str(req["id"]))
        want = datetime.now(timezone.utc).timestamp() + life
        lc = sb.update_lifecycle_policy(timeout_seconds=life, on_timeout="delete")
        at = _parse(getattr(lc, "timeout_at", None))
        if at and at.timestamp() < want - 120:  # the timeout counts from create: add the box's age
            created = _parse(sb.created_at)
            age = (datetime.now(timezone.utc) - created).total_seconds() if created else 0
            sb.update_lifecycle_policy(timeout_seconds=int(age + life), on_timeout="delete")
        return {}

    def op_network(self, req: dict) -> dict:
        mode = req.get("network") or "open"
        need_mode(self.CAPS, mode)
        sb = self.box(str(req["id"]))
        want = self.policy(mode, req)
        info = sb.get_network_policy()
        sb.update_network_policy(network_policy=want, if_match=info.etag)
        self.check_policy(sb, mode, want)
        return {}

    def op_url(self, req: dict) -> dict:
        sb = self.box(str(req["id"]))
        link = sb.ports.signed_preview_link(
            int(req["port"]), expires_in_seconds=int(self.config.get("url_ttl_s", 3600))
        )
        return {"url": link.url}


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


def _num(v) -> float | int:
    try:
        f = float(v or 0)
    except (TypeError, ValueError):
        return 0
    return int(f) if f == int(f) else f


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


def _state(sb) -> str:
    return str(getattr(sb.state, "value", sb.state)).lower()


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
