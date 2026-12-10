"""Dedalus Machines (persistent-disk Linux microVMs, root, Docker). See docs/providers/dedalus.md.

Plain REST (stdlib urllib) at https://dcs.dedaluslabs.ai, key DEDALUS_API_KEY in an
`Authorization: Bearer` header (never on argv). Every POST and DELETE carries an Idempotency-Key, so a
call whose answer was lost is sent again under the same key and runs once.

- A machine has no name, tag or metadata field, so caps.labels is False: the allbox ledger is the
  owner record. This provider also keeps its own record (STATE/providers/dedalus/boxes.jsonl: id,
  labels, created_at) and writes an owner marker file in the guest; destroy, exec, put and get refuse a
  machine not in that record, or whose live created_at differs (a reused id).
- No provider lifetime: the allbox reaper deletes at TTL. An idle machine sleeps after `autosleep_s`
  (disk kept, RAM and processes lost, compute no longer billed); exec, put and get wake it first.
- network: no egress control, only "open".
- pause = sleep, resume = wake.
- exec runs `timeout -k 10 N bash -c CMD` as root in one execution, polled to its end; the API keeps
  64 KiB per stream inline, so bigger output is spooled to guest files and read back (tail kept).
- create: an ask past the org plan's largest machine (GET /v1/organization/autoresizing) is a size
  error before any create; options.prebuilt maps a create's "prebuilt" name to an image_id.
- list: a sleeping machine of ours carries "stopped" (its last transition time); {"snapshots": true} = [].
- put/get: no file API. A tar.gz moves through executions: base64 on stdin in chunks under the 1 MiB
  request limit, base64 on stdout in slices under the 64 KiB inline output limit. get with "file": true
  has no file API either: the box's tar packs the file, and a directory is refused.
"""

from __future__ import annotations

import base64
import fcntl
import gzip
import json
import os
import secrets
import shlex
import time
import urllib.parse

from .. import LABEL
from ..contract import CAP, Capabilities, OutputFn, Price, Provider, ProviderError, cap_text, need_mode, whole
from . import _remote as R

API = "https://dcs.dedaluslabs.ai"
GONE = ("destroying", "destroyed")
TERMINAL = ("succeeded", "failed", "cancelled", "expired")
SPOOL = f"/var/tmp/{LABEL}-exec"
MARKER = f"/var/lib/{LABEL}/owner"
INLINE_MAX = 60 << 10
PUT_CHUNK = 512 << 10
GET_CHUNK = 48 << 10
# Programs every box command and file move needs, read whole at create: a guest whose disk fails reads of
# them (Input/output error, seen on Dedalus) is found then, not in the middle of a run.
PROBE_FILES = (
    "/bin/bash /usr/bin/timeout /usr/bin/stat /usr/bin/cat /usr/bin/head /usr/bin/tail /usr/bin/base64 "
    "/usr/bin/gzip /usr/bin/tr /usr/bin/mkdir /usr/bin/rm /usr/bin/mv /usr/bin/tar"
)
PROBE = f'for f in {PROBE_FILES}; do [ -e "$f" ] || continue; cat "$f" >/dev/null || exit 126; done'


def kind_of(status: int, code: str, msg: str) -> str:
    code = (code or "").upper()
    if status in (401, 403) and "RESIZ" not in code and "resiz" not in (msg or "").lower():
        return "auth"
    if code in ("AUTH_REQUIRED", "BETA_ACCESS_REQUIRED"):
        return "auth"
    if status == 402:
        return "credit"
    if status == 404 or code == "RESOURCE_NOT_FOUND":
        return "gone"
    if status == 429:
        return "rate"
    if "SHAPE" in code or "TIER" in code:
        return "size"
    if "LIMIT" in code or "QUOTA" in code:
        return "quota"
    if status >= 500:
        return "outage"
    if status in (400, 422):
        return "bad_request"
    return "other"


def disk_fault(code: int, err: str) -> bool:
    e = (err or "").lower()
    return ("input/output error" in e and ("sh: " in e or code in (126, 127))) or (
        code in (126, 127) and "os error 5" in e
    )


class DedalusProvider(Provider):
    name = "dedalus"
    CAPS = Capabilities(
        name="dedalus",
        network=["open"],
        arch=["x64"],
        ops=["create", "exec", "put", "get", "destroy", "list", "extend", "pause", "resume"],
        pause=True,
        docker=True,
        persistent_disk=True,
        labels=False,
        native_ttl=False,
        max_cpu=16,
        max_mem_gib=64,
        max_disk_gib=20,
        max_life_s=None,
        key_env=["DEDALUS_API_KEY"],
        needs=[],
        extra="dedalus",
        notes="Disk survives sleep, no 24 h cap. Plan caps the machine count (asleep ones too).",
        # https://docs.dedaluslabs.ai/dcs/dm/pricing, checked 2026-12-09: $0.04536/vCPU-h, $0.01458/GiB-h while
        # awake; storage past the plan allowance $0.0001/GiB-h, asleep too (counted here for all of it).
        price=Price(vcpu_hour=0.04536, gib_hour=0.01458, disk_gib_hour=0.0001),
    )

    opener = None
    sleep = staticmethod(time.sleep)
    clock = staticmethod(time.monotonic)

    def capabilities(self) -> Capabilities:
        return self.CAPS

    def call(self, op: str, req: dict, on_output: OutputFn | None = None) -> dict:
        try:
            return super().call(op, req, on_output)
        except Exception as e:  # noqa: BLE001
            raise R.as_provider_error(e, op) from None

    # ------------------------------------------------------------ HTTP

    def _once(self, method: str, path: str, body: object, idem: str | None, timeout: float) -> dict:
        if not self.secret:
            raise ProviderError("no Dedalus key: set DEDALUS_API_KEY", "auth")
        hdr = {"Authorization": "Bearer " + self.secret}
        if idem:
            hdr["Idempotency-Key"] = idem
        url = str(self.config.get("api_url") or API).rstrip("/") + path
        try:
            return R.http_json(method, url, hdr, body, timeout, f"dedalus {method} {path.split('?')[0]}", self.opener)
        except R.HttpError as e:
            b = e.body if isinstance(e.body, dict) else {}
            code = str(b.get("error_code") or "")
            kind = kind_of(e.status, code, str(e)) if e.status else e.kind
            if e.status and (e.status >= 500 or e.status == 429 or (b.get("retryable") and e.status != 409)):
                kind = "rate" if e.status == 429 else "outage"
            err = R.HttpError(str(e), kind, e.status, e.body)
            raise err from None

    def api(self, method: str, path: str, body: object = None, idem: str | None = None, timeout: float = 120) -> dict:
        """One call, sent again under the same idempotency key while it fails with outage or rate."""
        if method != "GET" and not idem:
            idem = f"{LABEL}-" + secrets.token_hex(12)
        return R.retry(lambda: self._once(method, path, body, idem, timeout), sleep=self.sleep) or {}

    # ------------------------------------------------------------ own record

    def _record_path(self):
        return R.state(self.name) / "boxes.jsonl"

    def _record(self, ev: dict) -> None:
        p = self._record_path()
        fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)  # never readable by others, not even briefly
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(json.dumps(ev, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def records(self) -> dict[str, dict]:
        p = self._record_path()
        out: dict[str, dict] = {}
        if not p.exists():
            return out
        with open(p, encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            for line in f:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("id"):
                    out.setdefault(ev["id"], {}).update(ev)
        return {k: v for k, v in out.items() if not v.get("deleted")}

    # ------------------------------------------------------------ machines

    @staticmethod
    def phase(m: dict) -> str:
        return str((m.get("status") or {}).get("phase") or m.get("phase") or "")

    def machine(self, mid: str) -> dict:
        try:
            m = self.api("GET", "/v1/machines/" + urllib.parse.quote(mid))
        except ProviderError as e:
            if e.kind == "gone":
                raise ProviderError(f"box {mid} is gone", "gone") from None
            raise
        if self.phase(m) in GONE:
            raise ProviderError(f"box {mid} is gone ({self.phase(m)})", "gone")
        return m

    def own(self, mid: str) -> dict:
        """The live machine, refused unless this provider made it (record present, same created_at)."""
        rec = self.records().get(mid)
        if rec is None:
            raise ProviderError(f"dedalus machine {mid} was not made by {LABEL} here: not touched", "other")
        m = self.machine(mid)
        if rec.get("created") and m.get("created_at") and rec["created"][:19] != str(m["created_at"])[:19]:
            raise ProviderError(f"dedalus machine {mid}: created_at differs from the record (reused id?)", "other")
        return m

    def org_machines(self) -> list[dict]:
        out, cursor = [], ""
        for _ in range(500):
            path = "/v1/machines?limit=100" + ("&cursor=" + urllib.parse.quote(cursor) if cursor else "")
            page = self.api("GET", path)
            out += [m for m in page.get("items") or [] if self.phase(m) not in GONE]
            nxt = page.get("next_cursor") or ""
            if not nxt or nxt == cursor:
                return out
            cursor = nxt
        raise ProviderError("dedalus list: too many pages", "outage")

    # ------------------------------------------------------------ executions

    def run(self, mid: str, argv: list[str], stdin: str | None = None, timeout_s: float = 600) -> tuple[int, str, str]:
        body: dict = {"command": argv, "timeout_ms": int((timeout_s + 60) * 1000)}
        if stdin is not None:
            body["stdin"] = stdin
        base = "/v1/machines/" + urllib.parse.quote(mid) + "/executions"
        ex = self.api("POST", base, body)
        eid = ex.get("execution_id")
        if not eid:
            raise ProviderError("dedalus exec: answer has no execution_id", "outage")
        delay = 0.2
        while ex.get("status") not in TERMINAL:
            self.sleep(max(delay, (ex.get("retry_after_ms") or 0) / 1000))
            delay = min(delay * 1.5, 2.0)
            ex = self.api("GET", f"{base}/{eid}")
        if ex.get("error_code") == "INVALID_STATE" or (ex.get("error_code") and not ex.get("started_at")):
            raise ProviderError(
                f"dedalus exec on {mid}: {ex.get('status')} {ex.get('error_code')}: {ex.get('error_message', '')}",
                "outage",
            )
        out = self.api("GET", f"{base}/{eid}/output")
        so, se = str(out.get("stdout") or ""), str(out.get("stderr") or "")
        if ex.get("status") == "expired":
            return 124, so, se + "\n[dedalus stopped the command at its timeout_ms]"
        if ex.get("signal"):
            return 128 + int(ex["signal"]), so, se
        code = ex.get("exit_code")
        if code is not None and int(code) >= 0:
            return int(code), so, se
        if ex.get("status") == "succeeded":
            return 0, so, se
        return 255, so, se  # killed by a signal the API does not name (exit_code -1)

    def sh(self, mid: str, line: str, stdin: str | None = None, timeout_s: float = 120, kind: str = "other") -> str:
        code, out, err = self.run(mid, ["/bin/bash", "-c", line], stdin, timeout_s)
        if disk_fault(code, err):
            raise ProviderError(f"guest disk I/O error (a Dedalus box fault): {err.strip()[-300:]}", "outage")
        if code:
            raise ProviderError(f"exit {code}: {err.strip()[-500:]}", kind)
        return out

    def wait_ready(self, mid: str, deadline: float) -> dict:
        """Phase running comes back before the guest is usable; wait for a real command to answer."""
        probe = f"{PROBE}; {R.MKWORK} && echo {LABEL}-ready"
        last = ""
        while True:
            m = self.machine(mid)
            ph = self.phase(m)
            if ph == "failed":
                st = m.get("status") or {}
                raise ProviderError(
                    f"machine {mid} failed to start ({st.get('reason', '')}: {st.get('last_error', '')})", "outage"
                )
            if ph == "running":
                try:
                    code, out, err = self.run(mid, ["/bin/sh", "-c", probe], timeout_s=60)
                    if code == 0 and f"{LABEL}-ready" in out:
                        return m
                    last = f"exit {code}: {err.strip()[-200:]}"
                except ProviderError as e:
                    if e.kind in ("auth", "gone"):
                        raise
                    last = str(e)[-200:]
            if self.clock() > deadline:
                raise ProviderError(f"machine {mid} not ready in time ({ph}; last probe {last})", "outage")
            self.sleep(1)

    def wake(self, mid: str) -> None:
        m = self.own(mid)
        ph = self.phase(m)
        if ph == "running":
            return
        if ph in ("sleeping", "stopping", "failed"):
            self.api("POST", f"/v1/machines/{mid}/" + ("wake" if ph != "failed" else "reboot?force=true"))
        self.wait_ready(mid, self.clock() + float(self.config.get("ready_wait_s") or 180))

    # ------------------------------------------------------------ remote files

    def read_remote(self, mid: str, path: str, tail: int = 0) -> bytes:
        q = shlex.quote(path)
        gz = f"{SPOOL}/get-{secrets.token_hex(6)}.gz"
        head = f"tail -c {tail} {q}" if tail else f"cat {q}"
        size = self.sh(mid, f"[ -f {q} ] || exit 3; mkdir -p {SPOOL} && {head} | gzip -1 -c > {gz} && stat -c %s {gz}")
        n, buf = int(size.split()[-1]), bytearray()
        try:
            for off in range(0, n, GET_CHUNK):
                s = self.sh(mid, f"tail -c +{off + 1} {gz} | head -c {GET_CHUNK} | base64 -w0", kind="transfer")
                b = base64.b64decode(s.strip())
                if len(b) != min(GET_CHUNK, n - off):
                    raise ProviderError(f"slice at {off} of {path}: got {len(b)} bytes", "transfer")
                buf += b
        finally:
            try:
                self.sh(mid, f"rm -f {gz}")
            except ProviderError:
                pass
        return gzip.decompress(bytes(buf))

    def write_remote(self, mid: str, data: bytes, dst: str) -> None:
        parts = shlex.quote(dst + ".parts")
        self.sh(mid, f"rm -rf {parts} && mkdir -p {parts} {shlex.quote(os.path.dirname(dst) or '/')}")
        n = 0
        for off in range(0, len(data), PUT_CHUNK):
            chunk = base64.b64encode(data[off : off + PUT_CHUNK]).decode()
            self.sh(mid, f"base64 -d > {parts}/{n:07d}", chunk, kind="transfer")
            n += 1
        q = shlex.quote(dst)
        join = f"cat {parts}/* > {q}" if n else f": > {q}"
        self.sh(mid, f'{join} && rm -rf {parts} && [ "$(stat -c %s {q})" = {len(data)} ]', kind="transfer")

    # ------------------------------------------------------------ ops

    def op_create(self, req: dict) -> dict:
        need_mode(self.CAPS, req.get("network") or "open")
        if req.get("arch") not in (None, "", "x64"):
            raise ProviderError("dedalus has x64 machines only", "unsupported")
        if req.get("from"):
            raise ProviderError("dedalus has no snapshots", "image")
        cpu = max(0.25, -(-float(req.get("cpu") or 1) * 4 // 1) / 4)  # 0.25 vCPU steps, rounded up
        mem_mib = max(512, int(-(-float(req.get("mem_gib") or 1) * 1024 // 1)))
        disk = max(int(-(-float(req.get("disk_gib") or 0) // 1)), int(self.config.get("min_disk_gib") or 10))
        body: dict = {
            "vcpu": cpu,
            "memory_mib": mem_mib,
            "storage_gib": disk,
            "autosleep": f"{max(60, int(self.config.get('autosleep_s') or 1800))}s",
        }
        lim = self.plan_limit()
        if lim and (cpu > lim[0] or mem_mib > lim[1] * 1024):
            raise ProviderError(
                f"a box of {cpu:g} vCPU / {mem_mib / 1024:g} GiB is past the plan's largest "
                f"({lim[0]:g} vCPU / {lim[1]:g} GiB)",
                "size",
            )
        image = req.get("image") or R.prebuilt_ref(self.config, req) or self.config.get("image")
        if image:
            body["image_id"] = image
        labels = {str(k): str(v) for k, v in (req.get("labels") or {}).items()}
        idem = f"{LABEL}-create-" + secrets.token_hex(12)
        # Sent again under the same Idempotency-Key, over a longer window than other calls: a machine made
        # while answers were lost is then learned (the key replays it) instead of billing with no record.
        waits = self.config.get("create_waits_s") or (2, 5, 15, 30, 60)
        try:
            m = R.retry(lambda: self._once("POST", "/v1/machines", body, idem, 120), waits, self.sleep) or {}
        except ProviderError as e:
            if e.kind not in ("outage", "rate"):
                raise
            raise ProviderError(
                f"{e}; a machine may have been made all the same: Idempotency-Key {idem}, check "
                "`allbox ls --all -p dedalus` and the Dedalus console",
                e.kind,
            ) from None
        mid = str(m.get("machine_id") or "")
        if not mid:
            raise ProviderError(f"dedalus create: answer has no machine_id (Idempotency-Key {idem})", "outage")
        self._record({"id": mid, "labels": labels, "name": req.get("name", ""), "asked": _stamp()})
        try:
            m = self.wait_ready(mid, self.clock() + float(self.config.get("ready_wait_s") or 180))
            marker = json.dumps({"created-by": LABEL, "ref": labels.get(f"{LABEL}-ref", "")})
            self.sh(mid, f"mkdir -p {os.path.dirname(MARKER)} && cat > {MARKER}", marker)
        except BaseException as e:
            # retried; if the machine still is not deleted, the error carries its id so the ledger keeps it
            R.cleanup_failed_create(lambda: self._delete(mid), mid, e, sleep=self.sleep)
            raise
        created = str(m.get("created_at") or "")
        if created:
            self._record({"id": mid, "created": created})
        mem = int(m.get("memory_mib") or mem_mib)
        return {"id": mid, "cpu": whole(float(m.get("vcpu") or cpu)), "mem_gib": whole(mem / 1024), "disk_gib": disk}

    def plan_limit(self) -> tuple[float, float] | None:
        """The org's largest machine (vCPU, GiB) read live, or None when it cannot be read (auth fails)."""
        try:
            r = self.api("GET", "/v1/organization/autoresizing", timeout=20)
        except ProviderError as e:
            if e.kind == "auth":
                raise
            return None
        cpu, mem = r.get("effective_cpu_max_vcpu"), r.get("effective_memory_max_mib")
        if not cpu or not mem:
            return None
        return float(cpu), float(mem) / 1024

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        mid = str(req["id"])
        self.wake(mid)
        t = int(req.get("timeout_s") or 600)
        xid = secrets.token_hex(8)
        f = f"{SPOOL}/{xid}"
        cmd = R.shell_cmd(str(req["cmd"]), req.get("cwd") or "/work", None)
        env = R.env_lines(req.get("env"))  # on the execution's stdin, never in its command
        line = (
            (R.ENV_FROM_STDIN if env else "") + f"mkdir -p {SPOOL} || exit 1; "
            f"timeout -k 10 {max(1, t)} /bin/bash -c {shlex.quote(cmd)} </dev/null >{f}.out 2>{f}.err; rc=$?; "
            f"o=$(stat -c %s {f}.out); e=$(stat -c %s {f}.err); "
            f'if [ "$o" -le {INLINE_MAX} ] && [ "$e" -le {INLINE_MAX} ]; then cat {f}.out; cat {f}.err >&2; '
            f'rm -f {f}.out {f}.err; else echo "{LABEL}-spool {xid}"; fi; exit $rc'
        )
        code, out, err = self.run(mid, ["/bin/bash", "-c", line], env or None, timeout_s=t + 30)
        if out.startswith(f"{LABEL}-spool {xid}"):
            out = self.read_remote(mid, f + ".out", CAP).decode("utf-8", "replace")
            err = self.read_remote(mid, f + ".err", CAP).decode("utf-8", "replace")
            try:
                self.sh(mid, f"rm -f {f}.out {f}.err")
            except ProviderError:
                pass
        if disk_fault(code, err):
            raise ProviderError(f"guest disk I/O error (a Dedalus box fault): {err.strip()[-300:]}", "outage")
        if code == 124:
            err += f"\n[timed out after {t}s]"
        if on_output:  # the API has no live stream worth using here: output arrives at the end
            if out:
                on_output("stdout", out)
            if err:
                on_output("stderr", err)
        return {"exit": code, "stdout": cap_text(out), "stderr": cap_text(err)}

    def op_put(self, req: dict) -> dict:
        mid = str(req["id"])
        data, is_dir = R.pack_req(req, self.config)
        self.wake(mid)
        tgz = f"{SPOOL}/put-{secrets.token_hex(6)}.tgz"
        name = os.path.basename(str(req["local"]).rstrip("/"))
        try:
            self.write_remote(mid, data, tgz)
            self.sh(mid, R.unpack_remote_cmd(tgz, str(req["remote"]), is_dir, name), kind="transfer")
        except BaseException:  # a failed copy must not leave the archive on the persistent disk
            try:
                self.sh(mid, f"rm -rf {shlex.quote(tgz)} {shlex.quote(tgz + '.parts')}")
            except ProviderError:
                pass
            raise
        return {}

    def op_get(self, req: dict) -> dict:
        mid = str(req["id"])
        self.wake(mid)
        remote = str(req["remote"])
        tgz = f"{SPOOL}/get-{secrets.token_hex(6)}.tgz"
        code, out, err = self.run(
            mid,
            ["/bin/bash", "-c", f"{R.missing_check(remote)}; mkdir -p {SPOOL} && " + R.pack_remote_cmd(remote, tgz)],
        )
        if code == R.MISSING:
            raise ProviderError(f"get {remote}: no such path in the box", "bad_request")
        if code:
            raise ProviderError(f"get {remote}: packing failed (exit {code}): {err.strip()[-300:]}", "other")
        if req.get("file") and out.strip().endswith("DIR"):  # no file API: tar it, but only a regular file
            try:
                self.sh(mid, f"rm -f {tgz}")
            except ProviderError:
                pass
            raise ProviderError(f"get {remote}: a directory, not a regular file", "bad_request")
        try:
            data = self.read_remote(mid, tgz)
        finally:
            try:
                self.sh(mid, f"rm -f {tgz}")
            except ProviderError:
                pass
        R.unpack_local(data, str(req["local"]), out.strip().endswith("DIR"), os.path.basename(remote.rstrip("/")))
        return {}

    def _delete(self, mid: str) -> None:
        """DELETE ?force=true (a sleeping machine goes too), read back until destroying or gone. The org's
        machine cap counts sleeping machines, so a box must really be deleted."""
        try:
            self.api("DELETE", f"/v1/machines/{urllib.parse.quote(mid)}?force=true")
        except ProviderError as e:
            if e.kind != "gone":
                raise
        deadline = self.clock() + 60
        while True:
            try:
                self.machine(mid)
            except ProviderError as e:
                if e.kind != "gone":
                    raise
                break
            if self.clock() > deadline:
                raise ProviderError(f"machine {mid} still there 60 s after delete", "outage")
            self.sleep(1)
        self._record({"id": mid, "deleted": _stamp()})

    def op_destroy(self, req: dict) -> dict:
        mid = str(req["id"])
        if mid not in self.records():
            try:
                self.machine(mid)
            except ProviderError as e:
                if e.kind == "gone":
                    return {}
                raise
            raise ProviderError(f"dedalus machine {mid} was not made by {LABEL} here: not deleting it", "other")
        try:
            self.own(mid)
        except ProviderError as e:
            if e.kind == "gone":
                self._record({"id": mid, "deleted": _stamp()})
                return {}
            raise
        self._delete(mid)
        return {}

    def op_list(self, req: dict) -> dict:
        if req.get("snapshots"):
            return {"snapshots": []}  # no snapshots here
        want = {str(k): str(v) for k, v in (req.get("labels") or {}).items()}
        recs = self.records()
        boxes = []
        for m in self.org_machines():
            mid = str(m.get("machine_id") or "")
            rec = recs.get(mid)
            labels = (rec or {}).get("labels") or {}
            if rec and rec.get("created") and m.get("created_at") and rec["created"][:19] != str(m["created_at"])[:19]:
                labels = {}
            if not all(labels.get(k) == v for k, v in want.items()):
                continue
            b = {"id": mid, "labels": labels, "created": m.get("created_at", ""), "state": self.phase(m)}
            if b["state"] == "sleeping" and rec:  # asleep: no compute billed since then
                t = (m.get("status") or {}).get("last_transition_at")
                if not t:
                    try:
                        t = (self.api("GET", f"/v1/machines/{urllib.parse.quote(mid)}").get("status") or {}).get(
                            "last_transition_at"
                        )
                    except ProviderError:
                        t = ""
                if t:
                    b["stopped"] = t
            boxes.append(b)
        return {"boxes": boxes}

    def op_extend(self, req: dict) -> dict:
        self.own(str(req["id"]))  # no native TTL: the ledger holds the new expiry
        return {}

    def op_pause(self, req: dict) -> dict:
        mid = str(req["id"])
        if self.phase(self.own(mid)) != "sleeping":
            self.api("POST", f"/v1/machines/{mid}/sleep")
        return {}

    def op_resume(self, req: dict) -> dict:
        self.wake(str(req["id"]))
        return {}


def _stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
