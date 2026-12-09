"""Luxor Agent Cloud sandboxes (ex-Tenki Ubuntu 24.04 VMs, 1 to 32 vCPU, memory-keeping pause).

Python SDK `luxor-ai` (extra `allbox[luxor]`; it re-exports `tenki_sandbox`), key LUXOR_API_KEY (`lx_...`).
See docs/providers/luxor.md.

- Labels = session metadata plus the tag "allbox"; list filters on metadata here. Metadata keys that look like
  secrets ("token") are rejected by Luxor, so the ref label is never called a token.
- life_s = max_duration. At max duration Luxor PAUSES the box (no compute billing), it does not kill it; the paused
  box is dropped after options.pause_retention_s (default 1 h). destroy terminates it either way.
- extend = update(max_duration=life_s), which counts from now (checked live).
- network none = allow_outbound False; package = per-box allow_domains, only when the workspace has egress allow
  lists enabled by Luxor support (options.egress_allowlist = true adds "package"); open = default.
  Inbound (public preview URLs) is on only when options.allow_inbound is true (needed for `url`).
- exec runs `bash -lc` (login shell: nvm, uv, bun on PATH) as user tenki (passwordless sudo); cwd is applied as
  `cd DIR &&` because a login profile can override the API cwd. Streams stdout/stderr live.
- The file API is rooted in /home/tenki: put/get stage a tar there and move it with a shell.
"""

from __future__ import annotations

import posixpath
import shlex
import threading
from datetime import datetime, timezone

from ..contract import CAP, Capabilities, OutputFn, Price, Provider, ProviderError, need_mode, package_hosts
from . import _boxio as io

TERMINAL = {"TERMINATED", "TERMINATING", "FAILED", "ERROR"}
CREATED = "allbox-created"  # extra metadata key: when the box was made (not a label; list drops it)
TAG = "allbox"
HOME = "/home/tenki"  # Luxor's file API only reads and writes under this
PUT_CHUNK = 1 << 20
SIGNALS = {"hangup": 1, "interrupt": 2, "quit": 3, "aborted": 6, "killed": 9, "terminated": 15, "sigkill": 9}


def _sdk():
    try:
        import luxor_ai
        from tenki_sandbox import errors
    except ImportError as e:  # pragma: no cover - depends on the extra
        raise ProviderError("luxor SDK missing: pip install 'allbox[luxor]'", "unsupported") from e
    return luxor_ai, errors


class LuxorProvider(Provider):
    name = "luxor"
    CAPS = Capabilities(
        name="luxor",
        network=["none", "open"],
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
            "pause",
            "resume",
            "url",
        ],
        snapshots=True,
        pause=True,
        public_url=True,
        labels=True,
        native_ttl=True,
        max_cpu=32,
        max_mem_gib=128,
        max_disk_gib=100,
        max_life_s=86400,
        key_env=["LUXOR_API_KEY"],
        needs=["py:luxor_ai"],
        extra="luxor",
        notes="package mode only once the workspace has egress allow lists (options.egress_allowlist).",
        price=Price(vcpu_hour=0.0504, gib_hour=0.0162),
    )

    def capabilities(self) -> Capabilities:
        if self.config.get("egress_allowlist"):
            from dataclasses import replace

            return replace(self.CAPS, network=["none", "package", "open"])
        return self.CAPS

    def call(self, op: str, req: dict, on_output: OutputFn | None = None) -> dict:
        try:
            return super().call(op, req, on_output)
        except Exception as e:  # noqa: BLE001
            raise io.wrap(op, _kinded(e), self.name) from None

    # ------------------------------------------------------------ helpers

    def client(self):
        luxor_ai, _ = _sdk()
        kw = {"auth_token": self.secret, "timeout": 60}
        if self.config.get("api_url"):
            kw["base_url"] = self.config["api_url"]
        return luxor_ai.Client(**kw)

    def box(self, sid: str, running: bool = False):
        _, lx = _sdk()
        try:
            sb = self.client().get(sid)
        except (lx.SessionNotFoundError, lx.SessionTerminatedError):
            raise ProviderError(f"box {sid} is gone", "gone") from None
        st = str(sb.info.state)
        if st in TERMINAL:
            raise ProviderError(f"box {sid} is gone ({st})", "gone")
        if running and st in ("PAUSED", "PAUSING"):
            raise ProviderError(f"box {sid} is paused: resume it first (billing restarts)", "other")
        return sb

    def sh(self, sb, cmd: str, timeout: float = 600, env=None, on_output: OutputFn | None = None, login=False):
        """(exit, stdout, stderr) of a bash string. Timeout = 124, a signal kill = 128+N."""
        shell = "-lc" if login else "-c"
        t = timeout or None
        if on_output is None:
            r = sb.exec("bash", shell, cmd, env=env or None, timeout=t)
            out, err = _text(r.stdout), _text(r.stderr)
        else:
            col = io.Collector(on_output)
            proc = sb.start("bash", shell, cmd, env=env or None, timeout=t, stream_only=True)
            proc.close_stdin()
            ts = [
                threading.Thread(target=_pump, args=(proc.stdout, col, "stdout"), daemon=True),
                threading.Thread(target=_pump, args=(proc.stderr, col, "stderr"), daemon=True),
            ]
            for x in ts:
                x.start()
            r = proc.wait()
            for x in ts:
                x.join(10)
            out, err = col.text("stdout"), col.text("stderr")
        if getattr(r, "timed_out", False):
            return 124, out, err + f"\n[timed out after {timeout}s]"
        sig = getattr(r, "signal", None)
        if sig:
            n = SIGNALS.get(str(sig).strip().lower().removeprefix("signal: "), 0)
            return 128 + n, out, err + f"\n[killed by signal: {sig}]"
        return int(r.exit_code or 0), out, err

    # ------------------------------------------------------------ ops

    def op_create(self, req: dict) -> dict:
        mode = req.get("network") or "open"
        need_mode(self.capabilities(), mode)
        cpu = max(1, int(-(-float(req.get("cpu") or 1) // 1)))
        mem_mb = max(512, int(-(-float(req.get("mem_gib") or 1) * 1024 // 1)))
        disk = max(5, int(-(-float(req.get("disk_gib") or 5) // 1)))
        md = io.labels_of(req)
        md[CREATED] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        kw = dict(
            name=req.get("name") or None,
            cpu_cores=cpu,
            memory_mb=mem_mb,
            disk_size_gb=disk,
            allow_inbound=bool(self.config.get("allow_inbound", False)),
            allow_outbound=mode != "none",
            metadata=md,
            tags=[TAG],
            max_duration=int(req.get("life_s") or 3600),
            pause_retention=int(self.config.get("pause_retention_s", 3600)),
            disable_tailnet=True,
        )
        if mode == "package":  # Luxor's words: "*.name" is "name" plus "**.name"
            kw["allow_domains"] = [
                x
                for h in package_hosts(self.config, req)
                for x in ((h[2:], "**." + h[2:]) if h.startswith("*.") else (h,))
            ]
        if req.get("from"):
            kw["snapshot_id"] = str(req["from"])
        elif req.get("image") or self.config.get("image"):
            kw["image"] = req.get("image") or self.config["image"]
        sb = self.client().create(**kw)
        try:
            code, _, err = self.sh(sb, io.MKWORK, 60)
            if code:
                raise ProviderError("mkdir /work failed: " + err[-300:], "other")
            sb.refresh()
        except BaseException:
            sb.terminate()  # never leave a half made box billing
            raise
        i = sb.info
        mem = i.memory_mb / 1024
        return {
            "id": sb.id,
            "cpu": i.cpu_cores,
            "mem_gib": int(mem) if mem == int(mem) else mem,
            "disk_gib": i.disk_size_gb,
        }

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        sb = self.box(str(req["id"]), running=True)
        cmd = str(req["cmd"])
        if req.get("cwd"):
            cmd = f"cd {shlex.quote(str(req['cwd']))} && {cmd}"
        env = {str(k): str(v) for k, v in (req.get("env") or {}).items()}
        code, out, err = self.sh(sb, cmd, req.get("timeout_s") or 0, env, on_output, login=True)
        return {"exit": code, "stdout": out[-CAP:], "stderr": err[-CAP:]}

    def op_put(self, req: dict) -> dict:
        sb = self.box(str(req["id"]), running=True)
        data, is_dir = io.pack(str(req["local"]), req.get("skip"))
        tgz = f"{HOME}/.allbox-{io.tmp_name('').rsplit('-', 1)[-1]}.tgz"
        name = str(req["local"]).rstrip("/").rsplit("/", 1)[-1]
        try:
            # 1 MiB messages (as the SDK's fs.upload does), never one message of a whole big tar
            sb.fs.write_stream(tgz, _chunks(data))
            code, _, err = self.sh(sb, io.unpack_remote_cmd(tgz, str(req["remote"]), is_dir, name))
        except BaseException:
            self._rm(sb, tgz)
            raise
        if code:
            self._rm(sb, tgz)
            raise ProviderError(f"unpack into {req['remote']} failed: {err[-300:]}", "transfer")
        return {}

    def op_get(self, req: dict) -> dict:
        sb = self.box(str(req["id"]), running=True)
        remote = posixpath.normpath(str(req["remote"]))
        if req.get("file") and remote.startswith(HOME + "/"):  # the fs API reads only under HOME
            io.write_file(b"".join(sb.fs.read_stream(remote)), str(req["local"]))
            return {}
        tgz = f"{HOME}/.allbox-{io.tmp_name('').rsplit('-', 1)[-1]}.tgz"
        code, out, err = self.sh(sb, io.pack_remote_cmd(remote, tgz))
        if code == 3:
            raise ProviderError(f"no such path in the box: {req['remote']}", "gone")
        if code:
            raise ProviderError(f"tar of {req['remote']} failed: {err[-300:]}", "transfer")
        data = b"".join(sb.fs.read_stream(tgz))
        self._rm(sb, tgz)
        io.unpack_local(data, str(req["local"]), out.strip().endswith("DIR"), posixpath.basename(remote))
        return {}

    def _rm(self, sb, path: str) -> None:
        try:
            self.sh(sb, f"rm -f {shlex.quote(path)}", 60)
        except Exception:  # noqa: BLE001 - cleanup only
            pass

    def op_destroy(self, req: dict) -> dict:
        try:
            self.box(str(req["id"])).terminate()
        except ProviderError as e:
            if e.kind != "gone":
                raise
        except Exception as e:  # noqa: BLE001
            _, lx = _sdk()
            if not isinstance(e, (lx.SessionNotFoundError, lx.SessionTerminatedError)):
                raise
        return {}

    def op_list(self, req: dict) -> dict:
        want = io.labels_of(req)
        boxes = []
        for sb in self.client().list(tags=[TAG]):
            md = dict(sb.info.metadata or {})
            st = str(sb.info.state)
            if st in TERMINAL or not io.matches(md, want):
                continue
            created = md.pop(CREATED, "")
            boxes.append({"id": sb.id, "labels": md, "created": created, "state": st.lower()})
        return {"boxes": boxes}

    def op_extend(self, req: dict) -> dict:
        life = int(req.get("life_s") or 0)
        if life <= 0:
            raise ProviderError("luxor boxes end after at most 24 h here: extend needs a life_s", "unsupported")
        self.box(str(req["id"])).update(sticky=False, max_duration=life)  # counts from now
        return {}

    def op_pause(self, req: dict) -> dict:
        self.box(str(req["id"])).pause()
        return {}

    def op_resume(self, req: dict) -> dict:
        self.box(str(req["id"])).resume()
        return {}

    def op_snapshot(self, req: dict) -> dict:
        s = self.box(str(req["id"])).snapshot(name=f"allbox-snap-{io.tmp_name('').rsplit('-', 1)[-1]}")
        return {"snapshot": str(getattr(s, "id", s))}

    def op_drop_snapshot(self, req: dict) -> dict:
        _, lx = _sdk()
        try:
            self.client().snapshots.delete(str(req["snapshot"]))
        except lx.SnapshotNotFoundError:
            pass
        return {}

    def op_url(self, req: dict) -> dict:
        sb = self.box(str(req["id"]), running=True)
        ttl = self.config.get("url_ttl_s")
        p = sb.expose_port(int(req["port"]), ttl=int(ttl) if ttl else None)
        return {"url": p.url}


def _kinded(e: BaseException) -> BaseException:
    """SDK error types to kinds before text matching."""
    if isinstance(e, ProviderError):
        return e
    try:
        _, lx = _sdk()
    except ProviderError:
        return e
    for kind, types in (
        ("auth", (lx.UnauthorizedError, lx.InvalidAuthTokenError, lx.PermissionDeniedError, lx.MissingAuthTokenError)),
        ("quota", (lx.QuotaExceededError,)),
        ("rate", (lx.RateLimitedError,)),
        ("size", (lx.InvalidResourceConfigError,)),
        ("outage", (lx.CapacityUnavailableError,)),
        ("image", (lx.RegistryImageNotFoundError, lx.TemplateNotFoundError, lx.SnapshotNotFoundError)),
        ("gone", (lx.SessionNotFoundError, lx.SessionTerminatedError)),
    ):
        if isinstance(e, types):
            return ProviderError(f"{type(e).__name__}: {e}", kind)
    return e


def _chunks(data: bytes):
    if not data:
        yield b""
        return
    for i in range(0, len(data), PUT_CHUNK):
        yield data[i : i + PUT_CHUNK]


def _pump(src, col: io.Collector, stream: str) -> None:
    try:
        for chunk in src:
            col.add(stream, chunk)
    except Exception as e:  # noqa: BLE001 - a stream error; the result carries the reason
        col.add("stderr", f"[stream error: {type(e).__name__}]\n")


def _text(b) -> str:
    if isinstance(b, bytes):
        return b.decode("utf-8", "replace")
    return str(b or "")
