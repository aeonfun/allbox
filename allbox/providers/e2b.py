"""E2B (Firecracker microVMs). Default small throwaway box.

Python SDK `e2b` 2.67+ (extra `allbox[e2b]`), key E2B_API_KEY. See docs/providers/e2b.md.

- Size comes from the TEMPLATE, not the create call. The `base` template is 2 vCPU / 512 MiB. create picks the
  smallest template in options.templates ([{name, cpu, mem_gib, disk_gib}], default: base only) that fits.
  When none fits and options.build_sized is not false, it builds a sized copy of base once
  (Template.build, about 20 s, named allbox-base-<N>cpu-<MB>mb) and reuses it on later creates. Sized templates
  stay in the team: delete them with `e2b template delete` when no longer wanted.
- Labels = sandbox metadata; list filters server side (SandboxQuery) and again here.
- life_s = sandbox timeout with lifecycle on_timeout "kill": E2B ends the box itself (native TTL).
  A paused box gets a paused retention (options.paused_retention_s, default 24 h) so it never stays forever.
  pause keeps the box's remaining life (STATE/providers/e2b/paused.json); resume sets the timeout to it (or to the
  request's life_s when the host sends one) and reads it back, so a resumed box ends when its TTL said.
- network none = allow_internet_access False; package = network.allow_out host names (matched on TLS SNI or
  HTTP Host) + deny_out 0.0.0.0/0; open = default. Deny hosts (the create's `deny` plus options.deny_hosts): package
  leaves them out of allow_out, open puts their IPv4 /32s in deny_out; a create with `deny` answers deny_ips.
  package also sets dns_servers [] (options.package_dns_servers to allow your own resolvers): E2B otherwise allows
  ALL traffic to 8.8.8.8 on a box whose allow_out names a domain, and deny_out cannot remove it. The allowed names
  are resolved here and pinned in /etc/hosts at create; resolv.conf points at 127.0.0.1 (or those resolvers).
- create with `prebuilt` uses the template options.prebuilt maps it to (a missing one fails kind image); `from`
  starts from a snapshot. put takes the request's cache/cache_keep and options.put_never (_boxio.pack_req); its
  upload timeout is options.upload_timeout_s (120) + upload_s_per_mib (2) per MiB, at most upload_timeout_max_s (900).
- snapshot names carry install, folder, time and tail (_boxio.snap_name): `list` with "snapshots" reads them back.
- exec never resumes a paused box (Sandbox.connect would, and billing restarts): resume it first.
- Exec runs as options.user (default "user", passwordless sudo). /work is made and given to that user at create.
- Gotcha: when envd stops answering (often out of memory on base's 512 MiB after an npm install) exec fails with
  SandboxUnreachableException while list still says running. That is kind outage, not exit 124.
"""

from __future__ import annotations

import ipaddress
import json
import os
import shlex
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

from ..contract import Capabilities, OutputFn, Price, Provider, ProviderError, cap_text, need_mode, package_hosts
from . import _boxio as io
from . import _safe

DEFAULT_TEMPLATES = [{"name": "base", "cpu": 2, "mem_gib": 0.5, "disk_gib": 10}]


def _sdk():
    try:
        import e2b
    except ImportError as e:  # pragma: no cover - depends on the extra
        if sys.version_info < (3, 11):
            raise ProviderError("the e2b SDK (2.67+) needs Python 3.11 or newer", "unsupported") from e
        raise ProviderError("e2b SDK missing: pip install 'allbox[e2b]'", "unsupported") from e
    return e2b


class E2BProvider(Provider):
    name = "e2b"
    CAPS = Capabilities(
        name="e2b",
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
            "pause",
            "resume",
            "url",
        ],
        snapshots=True,
        pause=True,
        public_url=True,
        labels=True,
        native_ttl=True,
        max_cpu=8,
        max_mem_gib=8,
        max_disk_gib=20,
        max_life_s=86400,
        key_env=["E2B_API_KEY"],
        needs=["py:e2b"],
        extra="e2b",
        notes=(
            "Pro plan limits: 8 vCPU / 8 GiB / 20 GiB per box, 24 h max run (Hobby: 1 h). Lower with config max. "
            "create takes prebuilt (options.prebuilt), from (a snapshot) and deny (answers deny_ips); snapshot "
            "takes start/tail (ready at once) and the wait form; list takes snapshots; get takes file (envd)."
        ),
        # e2b.dev/pricing, checked 2026-12-09: $0.000014/vCPU-s, $0.0000045/GiB-s, disk free (10 or 20 GiB by plan)
        price=Price(vcpu_hour=0.0504, gib_hour=0.0162),
    )
    sleep = staticmethod(time.sleep)  # tests swap it

    def capabilities(self) -> Capabilities:
        return self.CAPS

    def call(self, op: str, req: dict, on_output: OutputFn | None = None) -> dict:
        try:
            return super().call(op, req, on_output)
        except Exception as e:  # noqa: BLE001 - every SDK error leaves scrubbed, with a kind
            raise io.wrap(op, e, self.name) from None

    # ------------------------------------------------------------ helpers

    def kw(self) -> dict:
        k: dict[str, Any] = {"api_key": self.secret}
        if self.config.get("api_url"):
            k["api_url"] = self.config["api_url"]
        return k

    @property
    def user(self) -> str:
        return str(self.config.get("user") or "user")

    def pick_template(self, req: dict) -> dict:
        cpu, mem, disk = float(req.get("cpu") or 1), float(req.get("mem_gib") or 0.5), float(req.get("disk_gib") or 0)
        if req.get("image"):  # an explicit template: its size is what it is, read back after create
            return {"name": str(req["image"]), "cpu": 0, "mem_gib": 0, "disk_gib": 0}
        rows = sorted(
            self.config.get("templates") or DEFAULT_TEMPLATES,
            key=lambda t: (float(t["cpu"]), float(t["mem_gib"]), float(t.get("disk_gib") or 0)),
        )
        for t in rows:
            if float(t["cpu"]) >= cpu and float(t["mem_gib"]) >= mem and float(t.get("disk_gib") or 0) >= disk:
                return t
        if self.config.get("build_sized", True) is False:
            raise ProviderError(
                f"no template fits {cpu:g} vCPU / {mem:g} GiB / {disk:g} GiB disk (options.templates)", "size"
            )
        return self.ensure_sized(cpu, mem)

    def ensure_sized(self, cpu: float, mem_gib: float) -> dict:
        """A sized copy of base: E2B has no per-create memory option on fixed-size templates."""
        n = max(1, int(-(-cpu // 1)))
        mb = max(512, int(-(-mem_gib * 1024 // 1)))
        mb += mb % 2  # E2B wants an even MB count
        if n > 8 or mb > 8192:
            raise ProviderError(f"{n} vCPU / {mb} MB is over E2B's per box limit (8 / 8192)", "size")
        src = str(self.config.get("base_template") or "base")
        name = f"allbox-{src}-{n}cpu-{mb}mb"
        e2b = _sdk()
        if not e2b.Template.exists(name, **self.kw()):
            e2b.Template.build(e2b.Template().from_template(src), name, cpu_count=n, memory_mb=mb, **self.kw())
        return {"name": name, "cpu": n, "mem_gib": mb / 1024, "disk_gib": 10}

    def info(self, sid: str):
        e2b = _sdk()
        try:
            return e2b.Sandbox.get_info(sid, **self.kw())
        except Exception as e:  # noqa: BLE001
            if isinstance(e, e2b.NotFoundException) or "not found" in str(e).lower():
                raise ProviderError(f"box {sid} is gone", "gone") from None
            raise

    def connect(self, sid: str):
        """A running box. A paused one is refused: connect would resume it and restart billing."""
        e2b = _sdk()
        state = str(getattr(self.info(sid), "state", "")).lower()
        if "paused" in state:
            raise ProviderError(f"box {sid} is paused: resume it first", "other")
        return e2b.Sandbox.connect(sid, **self.kw())

    def run(self, sb, cmd: str, timeout: float = 600, cwd=None, envs=None, col: io.Collector | None = None):
        e2b = _sdk()
        kw: dict[str, Any] = {"cwd": cwd or None, "envs": envs or None, "timeout": timeout or 0, "user": self.user}
        if col is not None:
            kw["on_stdout"] = lambda s: col.add("stdout", s)
            kw["on_stderr"] = lambda s: col.add("stderr", s)
        try:
            r = sb.commands.run(cmd, **kw)
            return r.exit_code, r.stdout, r.stderr
        except e2b.CommandExitException as e:
            return e.exit_code, e.stdout, e.stderr

    # ------------------------------------------------------------ ops

    def op_create(self, req: dict) -> dict:
        e2b = _sdk()
        mode = req.get("network") or "open"
        need_mode(self.CAPS, mode)
        pre = io.prebuilt_ref(self.config, req)
        if req.get("from"):  # start from a snapshot: its size is the snapshotted box's, read back below
            t = {"name": str(req["from"]), "cpu": 0, "mem_gib": 0, "disk_gib": 0}
        elif pre:  # options.prebuilt: the template's own size, read back below (no sized build for it)
            t = {"name": pre, "cpu": 0, "mem_gib": 0, "disk_gib": 0}
        else:  # never build a sized template a snapshot create would not use
            t = self.pick_template(req)
        life = int(req.get("life_s") or 3600)
        lifecycle: dict[str, Any] = {"on_timeout": "kill", "auto_resume": False}
        retention = int(self.config.get("paused_retention_s", 86400))
        if retention:
            lifecycle["paused_retention"] = max(3600, retention)
        from ..guard import REF_LABEL

        labels = io.create_labels(req)
        # a create retried after a lost answer is not made twice
        args: dict[str, Any] = dict(
            template=t["name"],
            timeout=life,
            metadata=labels,
            lifecycle=lifecycle,
            idempotency_key=labels[REF_LABEL],
            **self.kw(),
        )
        # deny: the request's hosts (a website case's own) plus options.deny_hosts. package leaves them out of
        # allow_out (its deny_out 0.0.0.0/0 drops them, though a request by address with an allowed SNI could pass,
        # so deny_ips stays 0); open puts their IPv4 addresses, resolved here, in deny_out.
        deny = [str(h).strip().lower() for h in (req.get("deny") or []) + list(self.config.get("deny_hosts") or [])]
        denied: list[str] = []
        pin = ""
        if mode == "none":
            args["allow_internet_access"] = False
        elif mode == "package":
            allow = [h for h in package_hosts(self.config, req) if h not in deny]
            # E2B allows all traffic to its DNS servers (8.8.8.8 unless dns_servers is set) once allow_out names a
            # domain, and deny_out cannot take it back: an open path out on any port. dns_servers [] (or only
            # options.package_dns_servers) closes it; the allowed names, resolved here, go in /etc/hosts instead.
            dns = [str(s).strip() for s in self.config.get("package_dns_servers") or []]
            args["network"] = {"allow_out": allow, "deny_out": ["0.0.0.0/0"], "dns_servers": dns}
            pin = pin_script(allow, dns)
        elif deny:
            denied = deny_ipv4(deny)
            if denied:
                args["network"] = {"deny_out": [ip + "/32" for ip in denied]}
        try:
            sb = e2b.Sandbox.create(**args)
        except Exception as e:  # noqa: BLE001
            if req.get("from") and "not found" in str(e).lower():
                raise ProviderError(f"snapshot {req['from']} not found", "image") from None
            if pre and "not found" in str(e).lower():  # the caller then makes a plain box
                raise ProviderError(f"prebuilt template {pre} not found", "image") from None
            made = self._find_ref(labels.get(REF_LABEL))  # the box may exist although the call failed
            if made:
                _safe.cleanup_or_raise(e, made, lambda: e2b.Sandbox.kill(made, **self.kw()))
            raise
        try:
            code, _, err = self.run(sb, io.MKWORK, 60)
            if code:
                raise ProviderError("mkdir /work failed: " + str(err)[-300:], "other")
            if pin:  # as root: /etc/hosts and /etc/resolv.conf are root's
                try:
                    sb.commands.run(pin, timeout=60, user="root")
                except e2b.CommandExitException as e:
                    raise ProviderError("pinning package hosts failed: " + str(e.stderr)[-300:], "other") from None
            info = sb.get_info()
        except BaseException as e:  # never leave a half made box billing
            _safe.cleanup_or_raise(e, sb.sandbox_id, lambda: e2b.Sandbox.kill(sb.sandbox_id, **self.kw()))
            raise
        mem = (info.memory_mb / 1024) if getattr(info, "memory_mb", 0) else t["mem_gib"]
        out = {
            "id": sb.sandbox_id,
            "cpu": getattr(info, "cpu_count", 0) or t["cpu"] or req.get("cpu", 1),
            "mem_gib": int(mem) if mem == int(mem) else round(mem, 3),
            "disk_gib": t.get("disk_gib") or req.get("disk_gib", 0),
        }
        if req.get("deny"):
            out["deny_ips"] = len(denied)  # how many addresses the firewall drops (0 in package mode)
        return out

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        e2b = _sdk()
        sb = self.connect(str(req["id"]))
        col = io.Collector(on_output)
        timeout = req.get("timeout_s") or 0
        envs = _safe.check_env(req.get("env"))  # sent in the API's envs field, not the command
        try:
            code, out, err = self.run(sb, str(req["cmd"]), timeout, req.get("cwd"), envs, col)
        except (e2b.SandboxUnreachableException, e2b.SandboxNotRunningException) as e:
            raise ProviderError(f"box {req['id']} stopped answering (often out of memory): {e}", "outage") from None
        except e2b.TimeoutException:
            if not timeout:
                raise
            return {
                "exit": 124,
                "stdout": col.text("stdout"),
                "stderr": col.text("stderr") + f"\n[timed out after {timeout}s]",
            }
        out = col.text("stdout") or str(out or "")
        err = col.text("stderr") or str(err or "")
        return {"exit": int(code or 0), "stdout": cap_text(out), "stderr": cap_text(err)}

    def op_put(self, req: dict) -> dict:
        sb = self.connect(str(req["id"]))
        data, is_dir = io.pack_req(req, self.config)
        timeout = upload_timeout(self.config, len(data))  # big tarballs outlast the SDK default
        # A fresh name each try: after a write times out, envd refuses every later write to that same path
        # ("500: error opening file: ... permission denied", seen live and in nimrod cases), so a retry on
        # the old name could never pass. The half-written files of earlier tries go with the unpack.
        tried: list[str] = []

        def write() -> None:
            tried.append(io.tmp_name())
            sb.files.write(tried[-1], data, user=self.user, request_timeout=timeout)

        io.retry(write, sleep=self.sleep)
        tgz, stale = tried[-1], tried[:-1]
        name = str(req["local"]).rstrip("/").rsplit("/", 1)[-1]
        cmd = io.unpack_remote_cmd(tgz, str(req["remote"]), is_dir, name)
        if stale:
            cmd += "; rm -f " + " ".join(shlex.quote(s) for s in stale) + " || true"
        code, _, err = self.run(sb, cmd, 600)
        if code:
            raise ProviderError(f"unpack into {req['remote']} failed: {str(err)[-300:]}", "transfer")
        return {}

    def op_get(self, req: dict) -> dict:
        sb = self.connect(str(req["id"]))
        if req.get("file"):  # one file through envd's file API, no tar in the box
            try:
                data = sb.files.read(str(req["remote"]), format="bytes", user=self.user)
            except Exception as e:  # noqa: BLE001
                if isinstance(e, _sdk().NotFoundException) or "not found" in str(e).lower():
                    raise ProviderError(f"no such path in the box: {req['remote']}", "bad_request") from None
                raise
            io.write_file(bytes(data), str(req["local"]))
            return {}
        tgz = io.tmp_name()
        code, out, err = self.run(sb, _safe.pack_cmd(io.pack_remote_cmd, str(req["remote"]), tgz), 600)
        if code == 3:
            raise ProviderError(f"no such path in the box: {req['remote']}", "bad_request")
        if code:
            raise ProviderError(f"tar of {req['remote']} failed: {str(err)[-300:]}", "transfer")
        data = bytes(sb.files.read(tgz, format="bytes", user=self.user))
        self.run(sb, f"rm -f {tgz}", 60)
        name = str(req["remote"]).rstrip("/").rsplit("/", 1)[-1]
        io.unpack_local(data, str(req["local"]), str(out).strip().endswith("DIR"), name)
        return {}

    def op_destroy(self, req: dict) -> dict:
        """Kill, then wait (options.destroy_wait_s, default 20 s) until the listing drops the box: E2B's list
        lags a kill by seconds, so an `ls` right after `rm` would still show it (seen in a live smoke)."""
        e2b, sid = _sdk(), str(req["id"])
        try:
            md = dict(getattr(self.info(sid), "metadata", None) or {})
        except ProviderError as e:
            if e.kind == "gone":
                return {}
            raise
        e2b.Sandbox.kill(sid, **self.kw())  # False when already gone: success either way
        end = time.monotonic() + float(self.config.get("destroy_wait_s", 20))
        while time.monotonic() < end:
            try:
                q = e2b.SandboxQuery(metadata=md or None, state=[e2b.SandboxState.RUNNING, e2b.SandboxState.PAUSED])
                pager, seen = e2b.Sandbox.list(query=q, **self.kw()), False
                while pager.has_next and not seen:
                    seen = any(i.sandbox_id == sid for i in pager.next_items())
            except Exception:  # noqa: BLE001 - the kill went through; the wait is best effort
                return {}
            if not seen:
                return {}
            self.sleep(1)
        return {}

    def _find_ref(self, ref: str | None) -> str | None:
        """The id of the live box carrying this allbox-ref, or None (also when the listing fails)."""
        if not ref:
            return None
        from ..guard import REF_LABEL

        try:
            for b in self.op_list({"labels": {REF_LABEL: ref}})["boxes"]:
                return b["id"]
        except Exception:  # noqa: BLE001 - the pending ledger row still finds it by ref later
            return None
        return None

    def op_list(self, req: dict) -> dict:
        if req.get("snapshots"):
            return self.list_snapshots(io.labels_of(req))
        e2b = _sdk()
        want = io.labels_of(req)
        q = e2b.SandboxQuery(metadata=want or None, state=[e2b.SandboxState.RUNNING, e2b.SandboxState.PAUSED])
        pager, boxes = e2b.Sandbox.list(query=q, **self.kw()), []
        while pager.has_next:
            for i in pager.next_items():
                md = dict(i.metadata or {})
                if io.matches(md, want):  # filtered again here: never trust the server filter alone
                    st = str(getattr(i, "state", "")).lower().rsplit(".", 1)[-1]
                    boxes.append({"id": i.sandbox_id, "labels": md, "created": _iso(i.started_at), "state": st})
        return {"boxes": boxes}

    def op_extend(self, req: dict) -> dict:
        life = int(req.get("life_s") or 0)
        if life <= 0:
            raise ProviderError("e2b boxes end after at most 24 h: extend needs a life_s", "unsupported")
        self.info(str(req["id"]))
        _sdk().Sandbox.set_timeout(str(req["id"]), life, **self.kw())
        return {}

    def op_snapshot(self, req: dict) -> dict:
        """create_snapshot saves in the call (E2B pauses the box while it saves memory and disk, then it runs on),
        so `start` answers ready at once and the wait form ({"id","snapshot"}) only reads the snapshot back. The
        name carries the request's install and folder labels, the time and its tail (io.snap_name): E2B keeps no
        labels on snapshots, and `list` with "snapshots" reads them back from it."""
        if req.get("snapshot") and not req.get("start"):
            name = str(req["snapshot"])
            if not self._snapshots(name):
                raise ProviderError(f"snapshot {name} is not listed: it never got saved", "image")
            return {"snapshot": name, "ready": True}
        sb = self.connect(str(req["id"]))
        name = io.snap_name(io.labels_of(req), req.get("tail"))
        sid = getattr(sb.create_snapshot(name=name), "snapshot_id", "") or ""
        if not sid:
            raise ProviderError("create_snapshot returned no snapshot id", "other")
        return {"snapshot": sid, "ready": True} if req.get("start") else {"snapshot": sid}

    def _snapshots(self, name: str | None = None) -> list:
        e2b, out = _sdk(), []
        pager = e2b.Sandbox.list_snapshots(name=name, **self.kw()) if name else e2b.Sandbox.list_snapshots(**self.kw())
        while pager.has_next:
            out += list(pager.next_items())
        return out

    def list_snapshots(self, want: dict) -> dict:
        """The snapshots this provider named (io.snap_name), filtered on the install and folder labels asked for
        (8 characters ride in the name); other labels of the request (an owner mark) do not apply to snapshots."""
        out = []
        for s in self._snapshots():
            sid = str(getattr(s, "snapshot_id", "") or "")
            labels, created = {}, ""
            for n in [sid, *(getattr(s, "names", None) or [])]:
                labels, created = io.snap_labels(n)
                if labels:
                    break
            if not labels or any(want.get(k) and io._id8(want[k]) != labels[k] for k in ("install", "folder")):
                continue
            out.append({"name": sid, "created": created, "state": "active", "labels": labels})
        return {"snapshots": out}

    def op_drop_snapshot(self, req: dict) -> dict:
        _sdk().Sandbox.delete_snapshot(str(req["snapshot"]), **self.kw())  # False = already gone: success
        return {}

    def op_pause(self, req: dict) -> dict:
        sid = str(req["id"])
        info = self.info(sid)
        left = _seconds_left(getattr(info, "end_at", None))
        if left is not None and "paused" not in str(getattr(info, "state", "")).lower():
            _remember(sid, left)
        _sdk().Sandbox.pause(sid, **self.kw())
        return {}

    def op_resume(self, req: dict) -> dict:
        """connect resumes a paused box; its timeout is set to the life it had left (never E2B's default)."""
        sid = str(req["id"])
        self.info(sid)
        life = int(req.get("life_s") or 0) or _recall(sid) or RESUME_FALLBACK_S
        e2b = _sdk()
        e2b.Sandbox.connect(sid, timeout=life, **self.kw())
        left = _seconds_left(getattr(self.info(sid), "end_at", None))
        if left is None or abs(left - life) > 120:  # read back; set it again when the resume did not take it
            e2b.Sandbox.set_timeout(sid, life, **self.kw())
        _forget(sid)
        return {}

    def op_url(self, req: dict) -> dict:
        sb = self.connect(str(req["id"]))
        return {"url": "https://" + sb.get_host(int(req["port"]))}


RESUME_FALLBACK_S = 300  # a box paused outside allbox: E2B's own default, never longer


def _paused_file():
    from .. import config

    return config.state_dir() / "providers" / "e2b" / "paused.json"


def _load_paused() -> dict:
    try:
        return json.loads(_paused_file().read_text())
    except (OSError, ValueError):
        return {}


def _save_paused(d: dict) -> None:
    f = _paused_file()
    f.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(d))
    os.replace(tmp, f)


def _remember(sid: str, left: int) -> None:
    d = _load_paused()
    d[sid] = max(60, int(left))
    _save_paused(d)


def _recall(sid: str) -> int:
    return int(_load_paused().get(sid) or 0)


def _forget(sid: str) -> None:
    d = _load_paused()
    if d.pop(sid, None) is not None:
        _save_paused(d)


def _seconds_left(end_at: Any) -> int | None:
    if end_at is None:
        return None
    if isinstance(end_at, str):
        try:
            end_at = datetime.fromisoformat(end_at.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(end_at, datetime):
        return None
    if end_at.tzinfo is None:
        end_at = end_at.replace(tzinfo=timezone.utc)
    return int((end_at - datetime.now(timezone.utc)).total_seconds())


def upload_timeout(config: dict, size: int) -> float:
    """Seconds one files.write of size bytes may take: options.upload_timeout_s (default 120) plus
    options.upload_s_per_mib (default 2) per MiB, at most options.upload_timeout_max_s (default 900, 0 = no cap)."""
    t = float(config.get("upload_timeout_s", 120)) + float(config.get("upload_s_per_mib", 2)) * size / (1 << 20)
    cap = float(config.get("upload_timeout_max_s", 900))
    return min(t, cap) if cap > 0 else t


def _iso(t: Any) -> str:
    return t.isoformat() if hasattr(t, "isoformat") else str(t or "")


PIN_TAG = "# allbox-pin"


def host_ipv4(host: str) -> list[str]:
    """The public IPv4 addresses one host resolves to here, sorted."""
    try:
        infos = socket.getaddrinfo(str(host), 443, socket.AF_INET, socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return sorted({str(ip) for ip in (ipaddress.ip_address(i[4][0]) for i in infos) if ip.is_global})


def pin_script(hosts, dns_servers) -> str:
    """Root shell script for a package box: the hosts' addresses (resolved here, at most 4 each) in /etc/hosts and
    resolv.conf on the allowed servers (none = 127.0.0.1, so other lookups fail at once, not after a timeout).
    A *.name host cannot be pinned: only names it covers that are also listed plainly resolve."""
    names = [str(h) for h in hosts or [] if not str(h).startswith("*")]
    with ThreadPoolExecutor(max_workers=16) as pool:
        found = list(pool.map(host_ipv4, names))
    lines = [f"{ip} {h} {PIN_TAG}" for h, ips in zip(names, found, strict=True) for ip in ips[:4]]
    ns = [f"nameserver {s}" for s in dns_servers or []] or ["nameserver 127.0.0.1"]
    hosts_txt = "".join(line + "\n" for line in lines)
    return (
        f"sed -i '/{PIN_TAG}$/d' /etc/hosts && printf %s {shlex.quote(hosts_txt)} >> /etc/hosts && "
        f"printf %s {shlex.quote(''.join(n + chr(10) for n in ns))} > /etc/resolv.conf"
    )


def deny_ipv4(hosts) -> list[str]:
    """The public IPv4 addresses the hosts resolve to here, sorted."""
    out = set()
    for h in hosts or []:
        try:
            infos = socket.getaddrinfo(str(h), 443, socket.AF_INET, socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            continue
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_global:
                out.add(str(ip))
    return sorted(out)
