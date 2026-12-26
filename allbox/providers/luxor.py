"""Luxor Agent Cloud sandboxes (ex-Tenki Ubuntu 24.04 VMs, 1 to 32 vCPU, memory-keeping pause).

Python SDK `luxor-ai` (extra `allbox[luxor]`; it re-exports `tenki_sandbox`), key LUXOR_API_KEY (`lx_...`).
See docs/providers/luxor.md.

- Labels = session metadata plus the tag "allbox" (options.tag), "<tag>-created" holds the create time and
  "<tag>-life" the life_s given at create; list filters on metadata here. Metadata keys that look like
  secrets ("token") are rejected by Luxor, so the ref label is never called a token.
- TTL: at max_duration Luxor PAUSES a box (it never terminates it), a resume gives it a fresh window and a user pause
  stops its clock. So allbox does not count on it: native_ttl is off and the host's reaper terminates the box at its
  TTL. max_duration = life_s stays as a backstop (compute stops then even with no reaper), and the paused box is
  dropped after options.pause_retention_s (default 600, clamped to 60 s .. 24 h). An exec, put or get on a box
  paused past its life (timeout_at, else the create time plus "<tag>-life", at or before paused_at) fails kind gone:
  the box expired, take a fresh one. A box paused while its life still runs fails kind other (resume it).
- extend = update(max_duration=life_s), which counts from now (checked live).
- network none = allow_outbound False; package = per-box allow_domains; open = default. Egress allow lists are on
  in every workspace (Luxor support can only turn them off for one), but package is declared only with
  options.egress_allowlist = true, so a host opts in once it has checked its workspace.
  Inbound (public preview URLs) is on only when options.allow_inbound is true (needed for `url`).
- exec runs `bash -lc` (login shell: nvm, uv, bun on PATH) as user tenki (passwordless sudo); cwd is applied as
  `cd DIR &&` because a login profile can override the API cwd. Streams stdout/stderr live. With timeout_s it runs
  under `timeout -k 10 N`, so the whole process group (children started with `&` too) dies at the limit, exit 124;
  Luxor's API timeout alone kills only the top process and left forked children running.
- The file API is rooted in /home/tenki: put/get stage a tar there and move it with a shell. put takes the request's
  cache/cache_keep and options.put_never (_boxio.pack_req).
- create with `image` (an OCI ref by tag or digest: Docker Hub, ghcr.io) uses the SDK's container_image: Luxor pulls and
  converts it (the first create per image and size waits 20 s to 6 min, options.image_timeout_s caps it, 900); every command
  runs as root whatever the image's USER is (tag "<tag>-root" on the box, ROOT_MARK in it so a box made from its
  snapshot does too), in a plain `bash -c` so the image's own PATH stays, /home/tenki still exists for the file API. Pull, unsupported (no shell, not amd64) and too-large
  failures are kind image. create with `prebuilt` uses the Luxor registry image options.prebuilt maps it to (a ref Luxor no longer has fails kind image);
  `from` starts from a snapshot, checked READY first (else kind image, no box made).
- snapshot: `start` asks for the save and answers at once (ready false while it saves); the wait form
  ({"id","snapshot"}) waits up to options.snapshot_wait_s (900) for READY. Names carry install, folder, time and the
  request's tail (_boxio.snap_name); `list` with "snapshots" reads them back. drop_snapshot refuses one still
  saving and reads back that it went.
"""

from __future__ import annotations

import math
import posixpath
import shlex
import threading
import time
from datetime import datetime, timezone

from ..contract import CAP, Capabilities, OutputFn, Price, Provider, ProviderError, classify, need_mode, package_hosts
from . import _boxio as io
from . import _safe

TERMINAL = {"TERMINATED", "TERMINATING", "FAILED", "ERROR"}
TAG = "allbox"  # options.tag overrides it (a caller that tagged its boxes otherwise, e.g. "myhost")
SAVING = {"CREATING", "PENDING"}  # a snapshot not done yet (list shows it as "saving")
HOME = "/home/tenki"  # Luxor's file API only reads and writes under this
PUT_CHUNK = 1 << 20
KILL_GRACE_S = 10  # `timeout -k`: SIGTERM at the limit, SIGKILL to the group this much later (as _remote, dedalus)
API_GRACE_S = 20  # Luxor's own exec timeout fires this long after that, only if the box side did not end it
IMAGE_TIMEOUT_S = 900  # first create of a container image (and size) waits while Luxor pulls and converts it
ROOT_MARK = "/etc/allbox-root"  # in a box whose commands run as root; a snapshot carries it (tags do not survive one)
LIFE_SLACK_S = 5  # past_life: a pause this close to the end of the box's life counts as Luxor's max_duration pause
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
        images=True,  # any OCI ref through the SDK's container_image (luxor-ai 1.13.0+)
        labels=True,
        native_ttl=False,  # max_duration pauses, never terminates: the reaper ends the box at its TTL
        max_cpu=32,
        max_mem_gib=128,
        max_disk_gib=100,
        max_life_s=86400,
        key_env=["LUXOR_API_KEY"],
        needs=["py:luxor_ai"],
        extra="luxor",
        notes=(
            "package mode only with options.egress_allowlist (allow lists are on in every workspace). create takes "
            "image (an OCI ref by tag or digest; commands run as root, first create per image and size waits 20 s to 6 min while "
            "Luxor converts it), prebuilt (options.prebuilt) and from; snapshot takes start/tail and the wait form; list takes "
            "snapshots; get takes file (under /home/tenki only, else tar)."
        ),
        # luxor.ai/docs/pricing, checked 2026-12-09: $0.000014/vCPU-s, $0.0000045/GiB-s, disk $0.00000003/GiB-s
        # past 5 GiB free (per hour: 0.0504, 0.0162, 0.000108)
        price=Price(vcpu_hour=0.0504, gib_hour=0.0162, disk_gib_hour=0.000108),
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
            if self.past_life(sb.info):
                raise ProviderError(f"box {sid} is gone: its life ended and Luxor paused it (max_duration)", "gone")
            raise ProviderError(f"box {sid} is paused: resume it first (billing restarts)", "other")
        return sb

    def past_life(self, info) -> bool:
        """True when a paused box was paused by Luxor at its max_duration, not by a user pause inside its life.

        The end of its life is the SDK's timeout_at; a box that does not carry it falls back to the create time and
        life_s labels set at create. It is past its life when that end came at or before the pause (paused_at, else
        now), with LIFE_SLACK_S for clock skew. Such a box is an expired box (kind gone), so the caller takes a fresh
        one; a box paused while its life still runs stays kind other (resume it).
        """
        end = _when(getattr(info, "timeout_at", None))
        if end is None:
            md = dict(getattr(info, "metadata", None) or {})
            born = _when(md.get(self.created_key))
            try:
                life = int(md.get(self.life_key) or 0)
            except ValueError:
                life = 0
            if born is None or life <= 0:
                return False
            end = born + life
        at = _when(getattr(info, "paused_at", None))
        return end <= (at if at is not None else time.time()) + LIFE_SLACK_S

    def sh(self, sb, cmd: str, timeout: float = 600, env=None, on_output: OutputFn | None = None, login=False):
        """(exit, stdout, stderr) of a bash string. Timeout = 124, a signal kill = 128+N. Runs as root in a box
        tagged root_tag (made from a container image), else as the session user.

        With a timeout the command runs under `timeout -k KILL_GRACE_S N`: GNU timeout puts it in its own process
        group and signals the whole group at N s, so children it forked (`cmd &` too) die with it. Luxor's own exec
        timeout kills only the process it started (checked live: a forked busy loop kept a core after the 124), so
        the API timeout is set later as a backstop. Jobs from `allbox start` detach with setsid and are not touched.
        """
        root = self.root_tag in (getattr(sb.info, "tags", None) or ())
        # an image's own PATH (go, cargo) comes with the exec; a login shell's /etc/profile would reset it
        shell = "-lc" if login and not root else "-c"
        argv: tuple = ("bash", shell, cmd)
        t = None
        if timeout and timeout > 0:
            n = math.ceil(float(timeout))
            argv = ("timeout", "-k", str(KILL_GRACE_S), str(n)) + argv
            t = n + KILL_GRACE_S + API_GRACE_S
        who = {"user": "root"} if root else {}
        if on_output is None:
            r = sb.exec(*argv, env=env or None, timeout=t, **who)
            out, err = _text(r.stdout), _text(r.stderr)
        else:
            col = io.Collector(on_output)
            proc = sb.start(*argv, env=env or None, timeout=t, stream_only=True, **who)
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
        code = int(r.exit_code or 0)
        if t is not None and code == 124:
            err += f"\n[timed out after {timeout}s]"
        return code, out, err

    # ------------------------------------------------------------ ops

    def op_create(self, req: dict) -> dict:
        mode = req.get("network") or "open"
        need_mode(self.capabilities(), mode)
        cpu = max(1, int(-(-float(req.get("cpu") or 1) // 1)))
        mem_mb = max(512, int(-(-float(req.get("mem_gib") or 1) * 1024 // 1)))
        disk = max(5, int(-(-float(req.get("disk_gib") or 5) // 1)))
        md = io.create_labels(req)
        md[self.created_key] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        md[self.life_key] = str(int(req.get("life_s") or 3600))
        kw = dict(
            name=req.get("name") or None,
            cpu_cores=cpu,
            memory_mb=mem_mb,
            disk_size_gb=disk,
            allow_inbound=bool(self.config.get("allow_inbound", False)),
            allow_outbound=mode != "none",
            metadata=md,
            tags=[self.tag],
            max_duration=int(md[self.life_key]),
            pause_retention=retention(self.config),
            disable_tailnet=True,
        )
        if mode == "package":  # Luxor's words: "*.name" is "name" plus "**.name"
            kw["allow_domains"] = [
                x
                for h in package_hosts(self.config, req)
                for x in ((h[2:], "**." + h[2:]) if h.startswith("*.") else (h,))
            ]
        c = self.client()
        pre = io.prebuilt_ref(self.config, req)
        if req.get("from"):
            kw["snapshot_id"] = self._ready_snapshot(c, str(req["from"]))
        elif req.get("image"):  # a registry ref, tag or digest (Docker Hub, ghcr.io, ...): Luxor pulls and converts it
            kw["tags"] = [self.tag, self.root_tag]
            kw["container_image"] = str(req["image"])
            kw["timeout"] = float(self.config.get("image_timeout_s") or IMAGE_TIMEOUT_S)
        elif pre or self.config.get("image"):  # a Luxor registry ref (prebuilt map, options.image)
            kw["image"] = pre or self.config["image"]
        try:
            sb = c.create(**kw)
        except BaseException as e:  # the box may exist although the call failed (a wait that ran out)
            made = self._find_ref(c, md)
            if made is not None:
                _safe.cleanup_or_raise(e, made.id, made.terminate)
            raise
        try:
            setup = io.MKWORK
            if req.get("from") and self.sh(sb, f"test -e {ROOT_MARK}", 60)[0] == 0:
                sb.update(tags=[self.tag, self.root_tag])
                sb.refresh()
            elif req.get("image"):
                setup = f": > {ROOT_MARK} && {{ {io.MKWORK}; }}"
            code, _, err = self.sh(sb, setup, 60)
            if code:
                raise ProviderError("mkdir /work failed: " + err[-300:], "other")
            sb.refresh()
        except BaseException as e:  # never leave a half made box billing
            _safe.cleanup_or_raise(e, sb.id, sb.terminate)
            raise
        i = sb.info
        mem = i.memory_mb / 1024
        return {
            "id": sb.id,
            "cpu": i.cpu_cores,
            "mem_gib": int(mem) if mem == int(mem) else mem,
            "disk_gib": i.disk_size_gb,
        }

    @property
    def tag(self) -> str:
        return str(self.config.get("tag") or TAG)

    @property
    def root_tag(self) -> str:
        """Extra tag of a box whose commands run as root (one made from a container image, or from its snapshot)."""
        return f"{self.tag}-root".lower()  # Luxor keeps tags lower case

    @property
    def created_key(self) -> str:
        """Extra metadata key: when the box was made (not a label; list drops it)."""
        return f"{self.tag}-created"

    @property
    def life_key(self) -> str:
        """Metadata key holding the life_s given at create (max_duration), read back by past_life."""
        return f"{self.tag}-life"

    def _ready_snapshot(self, c, sid: str) -> str:
        """sid once Luxor shows it READY; else kind image, before any box is made or paid for."""
        _, lx = _sdk()
        try:
            st = str(c.snapshots.get(sid).state)
        except lx.SnapshotNotFoundError:
            raise ProviderError(f"snapshot {sid} not found", "image") from None
        if st != "READY":
            raise ProviderError(f"snapshot {sid} is {st.lower()}, not ready (still saving, or broken)", "image")
        return sid

    def _find_ref(self, c, md: dict):
        """The box carrying this create's allbox-ref, or None (also when the listing fails)."""
        from ..guard import REF_LABEL

        ref = md.get(REF_LABEL)
        if not ref:
            return None
        try:
            for sb in c.list(tags=[self.tag]):
                if (sb.info.metadata or {}).get(REF_LABEL) == ref and str(sb.info.state) not in TERMINAL:
                    return sb
        except Exception:  # noqa: BLE001 - the pending ledger row still finds it by ref later
            return None
        return None

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        sb = self.box(str(req["id"]), running=True)
        cmd = str(req["cmd"])
        if req.get("cwd"):
            cmd = f"cd {shlex.quote(str(req['cwd']))} && {cmd}"
        env = _safe.check_env(req.get("env"))  # sent in the API's env field, not the command
        code, out, err = self.sh(sb, cmd, req.get("timeout_s") or 0, env, on_output, login=True)
        return {"exit": code, "stdout": out[-CAP:], "stderr": err[-CAP:]}

    def op_put(self, req: dict) -> dict:
        sb = self.box(str(req["id"]), running=True)
        data, is_dir = io.pack_req(req, self.config)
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
            try:
                data = b"".join(sb.fs.read_stream(remote))
            except Exception as e:  # noqa: BLE001
                if classify(_kinded(e)) == "gone" or "not found" in str(e).lower() or "no such" in str(e).lower():
                    raise ProviderError(f"no such path in the box: {remote}", "bad_request") from None
                raise
            io.write_file(data, str(req["local"]))
            return {}
        tgz = f"{HOME}/.allbox-{io.tmp_name('').rsplit('-', 1)[-1]}.tgz"
        code, out, err = self.sh(sb, io.pack_remote_cmd(remote, tgz))
        if code == 3:
            raise ProviderError(f"no such path in the box: {req['remote']}", "bad_request")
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
        if req.get("snapshots"):
            return self.list_snapshots(want)
        boxes = []
        for sb in self.client().list(tags=[self.tag]):
            md = dict(sb.info.metadata or {})
            st = str(sb.info.state)
            if st in TERMINAL or not io.matches(md, want):
                continue
            created = md.pop(self.created_key, "")
            md.pop(self.life_key, None)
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
        if req.get("snapshot") and not req.get("start"):  # the wait form
            name = str(req["snapshot"])
            self.client().snapshots.wait_ready(name, timeout=float(self.config.get("snapshot_wait_s", 900)))
            return {"snapshot": name, "ready": True}
        sb = self.box(str(req["id"]))
        name = io.snap_name(io.labels_of(req), req.get("tail"))
        if req.get("start"):  # ask for the save, answer its id at once
            s = self.client().snapshots.create_async(sb.id, name=name)
            return {"snapshot": str(s.id), "ready": str(getattr(s, "state", "")) == "READY"}
        s = sb.snapshot(name=name)
        return {"snapshot": str(getattr(s, "id", s))}

    def op_drop_snapshot(self, req: dict) -> dict:
        """Refuses a snapshot still saving (a delete then might not take), then reads back that it went."""
        _, lx = _sdk()
        c, sid = self.client(), str(req["snapshot"])
        try:
            st = str(c.snapshots.get(sid).state)
            if st in SAVING:
                raise ProviderError(f"snapshot {sid} is still saving ({st.lower()}); drop it once saved", "other")
            c.snapshots.delete(sid)
            st = str(c.snapshots.get(sid).state)
        except lx.SnapshotNotFoundError:
            return {}
        if st not in ("DELETING", "DELETED"):
            raise ProviderError(f"snapshot {sid} is still {st.lower()} after its delete", "other")
        return {}

    def list_snapshots(self, want: dict) -> dict:
        """The workspace's snapshots this provider named (io.snap_name), filtered on the install and folder labels
        asked for (8 characters ride in the name). READY reads as active."""
        out = []
        for s in self.client().snapshots.list():
            labels, created = io.snap_labels(str(getattr(s, "name", "") or ""))
            if not labels or any(want.get(k) and io._id8(want[k]) != labels[k] for k in ("install", "folder")):
                continue
            at = getattr(s, "created_at", None)
            st = str(getattr(s, "state", "")).upper()
            out.append(
                {
                    "name": str(s.id),
                    "created": at.isoformat() if hasattr(at, "isoformat") else created,
                    "state": "active" if st == "READY" else "saving" if st in SAVING else st.lower(),
                    "labels": labels,
                }
            )
        return {"snapshots": out}

    def op_url(self, req: dict) -> dict:
        sb = self.box(str(req["id"]), running=True)
        ttl = self.config.get("url_ttl_s")
        p = sb.expose_port(int(req["port"]), ttl=int(ttl) if ttl else None)
        return {"url": p.url}


def retention(config: dict) -> int:
    """options.pause_retention_s clamped to 60 s .. 24 h (0 might read as keep forever)."""
    try:
        v = int(config.get("pause_retention_s", 600))
    except (TypeError, ValueError):
        raise ProviderError("luxor options.pause_retention_s: want seconds", "bad_request") from None
    return min(86400, max(60, v))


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
        (
            "image",
            (lx.RegistryImageNotFoundError, lx.TemplateNotFoundError, lx.SnapshotNotFoundError, lx.ContainerImageError),
        ),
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


def _when(v) -> float | None:
    """Epoch seconds of a datetime, an ISO string or a number; None when missing or unreadable."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, datetime):
        return (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).timestamp()
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
