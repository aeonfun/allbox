"""Daytona sandboxes (the app.daytona.io platform). Docker in Docker, GPUs, any registry image.

Python SDK `daytona` 0.x (extra `allbox[daytona]`; a 2.x SDK works through its `.v0` client), key
DAYTONA_API_KEY (+ optional DAYTONA_API_URL / options.api_url). See docs/providers/daytona.md.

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
from typing import Any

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


class DaytonaProvider(Provider):
    name = "daytona"
    CAPS = Capabilities(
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

    sleep = staticmethod(time.sleep)
    clock = staticmethod(time.monotonic)

    def capabilities(self) -> Capabilities:
        return self.CAPS

    def call(self, op: str, req: dict, on_output: OutputFn | None = None) -> dict:
        try:
            return super().call(op, req, on_output)
        except Exception as e:  # noqa: BLE001
            raise io.wrap(op, e, self.name) from None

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
