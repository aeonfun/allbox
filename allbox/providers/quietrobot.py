"""Quiet Robot Sandboxes (Linux microVMs) with an enforced network mode that can change on a running box.

Python SDK `quietrobot-sandboxes` 0.13+ (extra `allbox[quietrobot]`), key QR_API_KEY. See docs/providers/quietrobot.md.

- Sizes are fixed pairs per CPU class: create picks the smallest one of options.cpu_class (default eco) that fits.
- Labels = sandbox metadata; list filters server side and again here.
- life_s = the sandbox's time limit, and every box is made ephemeral, so Quiet Robot destroys it at that limit. That
  clock stops while a box is paused (a Free account pauses an idle one after 15 minutes, any account when its balance
  is empty), so native_ttl is false: allbox's reaper deletes the box at its TTL either way.
- network none = egress deny; package = egress allowlist (the hosts, on ports 80 and 443); open = egress open. The
  rules are applied outside the box, so root in it cannot lift them. create and `network` read the mode back.
- A create whose answer was lost is sent again with the same Idempotency-Key: it answers the box already made.
- exec streams through a background command, up to 24 h. A command an approval rule of the account holds is an error
  here, never a silent wait.
- No pause and no snapshot ops: a paused box's clock stops, and a snapshot keeps the home folder, not /work.
"""

from __future__ import annotations

import http.client
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from ..contract import Capabilities, OutputFn, Price, Provider, ProviderError, need_mode, package_hosts
from . import _boxio as io
from . import _safe

# (vCPU, GiB) each class sells, smallest first; any other pair is refused with size_not_offered
SIZES = {
    "eco": [(1, 2), (2, 4), (4, 8), (8, 16)],
    "performance": [(1, 2), (1, 4), (2, 4), (2, 8), (4, 8), (4, 16), (8, 16)],
}
DISKS = (8, 16, 32)
# quietrobot.ai/docs/sandboxes/plans-and-limits, checked 2026-12-29: list price, disk included while a box runs
PRICES = {
    "eco": Price(vcpu_hour=0.025, gib_hour=0.01),
    "performance": Price(vcpu_hour=0.05, gib_hour=0.0145),
}
EGRESS = {"none": "deny", "package": "allowlist", "open": "open"}
LIVE = ["starting", "running", "pausing", "paused", "archived"]
MAX_EXEC_S = 86400
LOST = (ConnectionError, TimeoutError, socket.gaierror, ssl.SSLError, http.client.HTTPException)


def _sdk():
    try:
        import quietrobot_sandboxes
    except ImportError as e:  # pragma: no cover - depends on the extra
        raise ProviderError("the Quiet Robot SDK is missing: pip install 'allbox[quietrobot]'", "unsupported") from e
    return quietrobot_sandboxes


def kind_of(status: int, code: str, message: str = "") -> str:
    """The error kind of an API answer: its code where that says more than the HTTP status."""
    by_code = {
        "size_not_offered": "size",
        "plan_limit": "quota",
        "rate_limited": "rate",
        "file_error": "bad_request",
        "egress_too_wide": "unsupported",
        "template_not_ready": "image",
        "template_archived": "image",
    }
    if code in by_code:
        return by_code[code]
    if "unknown template" in message.lower():
        return "image"
    if code == "not_running":
        return "gone" if "stopped" in message.lower() else "other"
    by_status = {400: "bad_request", 401: "auth", 402: "credit", 403: "auth", 404: "gone", 422: "bad_request"}
    if status == 429:  # limit_reached, daily_limit and the like: waiting a moment does not help
        return "quota"
    return "outage" if status >= 500 else by_status.get(status, "other")


def to_error(e: BaseException) -> BaseException:
    """An SDK or connection error as a ProviderError with its kind; anything else as it is."""
    status, code = getattr(e, "status", None), getattr(e, "code", None)
    if isinstance(status, int) and code:
        return ProviderError(f"quietrobot: {status} {code}: {e}", kind_of(status, str(code), str(e)))
    if isinstance(e, LOST):
        return ProviderError(f"quietrobot: {type(e).__name__}: {e}", "outage")
    return e


def life(req: dict) -> int:
    """The time limit in seconds: 0 = none (allbox --keep), else at least the API's 10."""
    s = int(req.get("life_s") or 0)
    return max(10, s) if s else 0


class QuietRobotProvider(Provider):
    name = "quietrobot"
    CAPS = Capabilities(
        name="quietrobot",
        network=["none", "package", "open"],
        arch=["x64"],
        ops=["create", "exec", "put", "get", "destroy", "list", "extend", "network", "url"],
        set_network=True,
        public_url=True,
        labels=True,
        native_ttl=False,  # the time limit is sent too, but its clock stops while a box is paused
        max_cpu=8,
        max_mem_gib=16,
        max_disk_gib=32,
        max_life_s=None,
        key_env=["QR_API_KEY"],
        needs=["py:quietrobot_sandboxes"],
        extra="quietrobot",
        notes=(
            "Sizes are fixed pairs (eco: 1/2, 2/4, 4/8, 8/16 vCPU/GiB): an ask is rounded up. A Free account has "
            "1 box at a time, 1 h per box and no open network."
        ),
        price=PRICES["eco"],
    )
    sleep = staticmethod(time.sleep)  # tests swap it

    def capabilities(self) -> Capabilities:
        return replace(self.CAPS, price=PRICES.get(str(self.config.get("cpu_class")).lower(), PRICES["eco"]))

    def call(self, op: str, req: dict, on_output: OutputFn | None = None) -> dict:
        try:
            return super().call(op, req, on_output)
        except Exception as e:  # noqa: BLE001 - every SDK error leaves scrubbed, with a kind
            err = to_error(e)
            if isinstance(err, ProviderError) and err.kind == "outage" and op in io.TRANSFER_OPS:
                err = ProviderError(str(err), "transfer")
            raise io.wrap(op, err, self.name) from None

    # ------------------------------------------------------------ helpers

    @property
    def cpu_class(self) -> str:
        c = str(self.config.get("cpu_class") or "eco").lower()
        if c not in SIZES:
            raise ProviderError(f"options.cpu_class {c!r}: want {' or '.join(SIZES)}", "bad_request")
        return c

    def client(self):
        kw = {"base_url": str(self.config["api_url"])} if self.config.get("api_url") else {}
        return _sdk().Sandboxes(api_key=self.secret, **kw)

    def box(self, qr, sid: str):
        """The sandbox by id, with no call: every op on it answers 404 when it does not exist."""
        return _sdk().Sandbox(qr, {"id": sid, "status": "running"})

    def retry(self, fn: Callable[[], Any]) -> Any:
        """fn() again after an outage: only for calls that are safe to send twice."""

        def one():
            try:
                return fn()
            except Exception as e:  # noqa: BLE001
                raise to_error(e) from None

        return io.retry(one, sleep=self.sleep)

    def pick_size(self, req: dict) -> tuple[int, int, int]:
        cpu, mem, disk = (float(req.get(k) or 0) for k in ("cpu", "mem_gib", "disk_gib"))
        size = next((s for s in SIZES[self.cpu_class] if s[0] >= cpu and s[1] >= mem), None)
        gb = next((d for d in DISKS if d >= disk), None)
        if size is None or gb is None:
            raise ProviderError(f"no {self.cpu_class} size fits {cpu:g} vCPU / {mem:g} GiB / {disk:g} GiB disk", "size")
        return size[0], size[1], gb

    def egress(self, mode: str, req: dict) -> dict:
        need_mode(self.CAPS, mode)
        rules: dict[str, Any] = {"mode": EGRESS[mode]}
        if mode == "package":
            rules["allow"] = package_hosts(self.config, req)
        return rules

    @staticmethod
    def check_egress(info: dict, want: dict) -> None:
        """The box's own record must show the rules asked for (the allow list counts only in package mode)."""
        have = info.get("egress") or {}
        if have.get("mode") != want["mode"]:
            raise ProviderError(f"asked for egress {want['mode']}, the box has {have.get('mode')}", "other")
        if "allow" in want and set(have.get("allow") or []) != set(want["allow"]):
            raise ProviderError("the box's egress allow list is not the one asked for", "other")

    def bash(self, qr, sid: str, cmd: str, timeout_s: float = 600) -> tuple[int, str, str]:
        r = self.run(qr, sid, cmd, timeout_s, io.Collector())
        return r["exit"], r["stdout"], r["stderr"]

    def run(self, qr, sid: str, cmd: str, timeout_s: float, col: io.Collector, cwd=None, env=None) -> dict:
        """One command, started in the background and read as it runs."""
        limit = min(MAX_EXEC_S, max(1, timeout_s)) if timeout_s else 0
        p = self.box(qr, sid).spawn(
            cmd, cwd=cwd or None, env=env or None, timeout_ms=int(limit * 1000) or None, wait_for_approval=False
        )
        if p.execution.get("status") == "pending_approval":
            why = (p.execution.get("approval") or {}).get("reason") or "an approval rule"
            raise ProviderError(
                f"an approval rule of this Quiet Robot account holds the command ({why}): it has not run, and runs only "
                "if someone approves it on the dashboard",
                "other",
            )
        while not p.done:
            t = time.monotonic()
            c = self.retry(p.read)  # a read asks from an offset, so it is safe to send again
            col.add("stdout", c.get("stdout"))
            col.add("stderr", c.get("stderr"))
            if not (p.done or c.get("stdout") or c.get("stderr")) and time.monotonic() - t < 1:
                self.sleep(1)  # a box that is paused answers at once with nothing
        code, err = p.exit_code, col.text("stderr")
        if code in (None, 137):  # killed: by the time limit, out of memory, or with the box
            e = self.finished(qr, p.id)
            if e.get("timedOut"):
                code, err = 124, err + f"\n[timed out after {limit:g}s]"
            elif e.get("exitCode") is None:
                raise ProviderError(f"the command ended with no exit code ({e.get('status')}): box stopped?", "outage")
            else:
                code = e["exitCode"]
        if p.missed:
            err += f"\n[{p.missed} bytes of output were dropped before they were read]"
        return {"exit": int(code), "stdout": col.text("stdout"), "stderr": err}

    def finished(self, qr, execution_id: str) -> dict:
        """The execution's record once it is written, which can be a moment after its output ends."""
        e: dict = {}
        for _ in range(10):
            e = self.retry(lambda: qr.execution(execution_id))
            if e.get("status") != "running":
                break
            self.sleep(0.3)
        return e

    # ------------------------------------------------------------ ops

    def op_create(self, req: dict) -> dict:
        if req.get("from"):
            raise ProviderError("quietrobot has no allbox snapshots to start from", "unsupported")
        from ..guard import REF_LABEL

        cpu, mem, disk = self.pick_size(req)
        rules = self.egress(req.get("network") or "open", req)
        labels = io.create_labels(req)
        template = str(req.get("image") or io.prebuilt_ref(self.config, req) or self.config.get("template") or "base")
        qr = self.client()

        def make():
            return qr.create(
                template=template,
                cpu_class=self.cpu_class,
                cpus=cpu,
                memory_mb=mem * 1024,
                disk_gb=disk,
                timeout_sec=life(req),
                ephemeral=True,
                egress=rules,
                metadata=labels,
                idempotency_key="allbox-" + labels[REF_LABEL],
            )

        try:
            sbx = self.create_once(make)
        except ProviderError as e:
            if e.kind == "gone":
                raise ProviderError(f"template {template} not found", "image") from None
            made = self.find_ref(labels[REF_LABEL])  # the box may exist although the call failed
            if made:
                _safe.cleanup_or_raise(e, made, lambda: self.op_destroy({"id": made}))
            raise
        try:
            self.check_egress(sbx.info, rules)
            code, _, err = self.bash(qr, sbx.id, io.MKWORK, 60)
            if code:
                raise ProviderError("mkdir /work failed: " + err[-300:], "other")
        except BaseException as e:  # never leave a half made box billing
            _safe.cleanup_or_raise(e, sbx.id, lambda: self.op_destroy({"id": sbx.id}))
            raise
        i = sbx.info
        return {
            "id": sbx.id,
            "cpu": i.get("cpus") or cpu,
            "mem_gib": (i.get("memoryMb") or mem * 1024) / 1024,
            "disk_gib": i.get("diskGb") or disk,
        }

    def create_once(self, make: Callable[[], Any]) -> Any:
        """make() again after a lost answer. Its Idempotency-Key makes that the same box, never a second one."""
        for wait in (2, 4, 8, None):
            try:
                return make()
            except Exception as e:  # noqa: BLE001
                again = isinstance(e, LOST) or getattr(e, "code", "") == "idempotency_in_progress"
                if wait is None or not again:
                    raise to_error(e) from None
            self.sleep(wait)
        raise AssertionError("unreachable")

    def find_ref(self, ref: str) -> str | None:
        from ..guard import REF_LABEL

        try:
            boxes = self.op_list({"labels": {REF_LABEL: ref}})["boxes"]
        except Exception:  # noqa: BLE001 - the pending ledger row still finds it by ref later
            return None
        return boxes[0]["id"] if boxes else None

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        env = _safe.check_env(req.get("env"))  # sent in the API's env field, not the command
        col = io.Collector(on_output)
        return self.run(
            self.client(), str(req["id"]), str(req["cmd"]), req.get("timeout_s") or 0, col, req.get("cwd"), env
        )

    def op_put(self, req: dict) -> dict:
        qr, sid = self.client(), str(req["id"])
        box = self.box(qr, sid)
        data, is_dir = io.pack_req(req, self.config)
        tgz = io.tmp_name()
        self.retry(lambda: box.files.write(tgz, data))
        name = str(req["local"]).rstrip("/").rsplit("/", 1)[-1]
        code, _, err = self.bash(qr, sid, io.unpack_remote_cmd(tgz, str(req["remote"]), is_dir, name))
        if code:
            raise ProviderError(f"unpack into {req['remote']} failed: {err[-300:]}", "transfer")
        return {}

    def op_get(self, req: dict) -> dict:
        qr, sid = self.client(), str(req["id"])
        box = self.box(qr, sid)
        remote, local = str(req["remote"]), str(req["local"])
        if req.get("file"):  # one file through the file API, no tar in the box
            io.write_file(self.retry(lambda: box.files.read(remote)), local)
            return {}
        tgz = io.tmp_name()
        code, out, err = self.bash(qr, sid, _safe.pack_cmd(io.pack_remote_cmd, remote, tgz))
        if code == 3:
            raise ProviderError(f"no such path in the box: {remote}", "bad_request")
        if code:
            raise ProviderError(f"tar of {remote} failed: {err[-300:]}", "transfer")
        data = self.retry(lambda: box.files.read(tgz))
        self.bash(qr, sid, f"rm -f {tgz}", 60)
        io.unpack_local(data, local, out.strip().endswith("DIR"), remote.rstrip("/").rsplit("/", 1)[-1])
        return {}

    def op_destroy(self, req: dict) -> dict:
        """Destroying a box that already stopped answers its record again; one never seen here answers 404."""
        box = self.box(self.client(), str(req["id"]))
        try:
            self.retry(box.destroy)
        except ProviderError as e:
            if e.kind != "gone":
                raise
        return {}

    def op_list(self, req: dict) -> dict:
        want = io.labels_of(req)
        qr = self.client()
        rows = self.retry(lambda: qr.list(LIVE, metadata=want or None, limit=500))
        return {
            "boxes": [
                {
                    "id": r["id"],
                    "labels": dict(r.get("metadata") or {}),
                    "created": r.get("createdAt") or "",
                    "state": r.get("status") or "",
                }
                for r in rows
                if io.matches(r.get("metadata"), want)  # filtered again here: never trust the server filter alone
            ]
        }

    def op_extend(self, req: dict) -> dict:
        box = self.box(self.client(), str(req["id"]))
        self.retry(lambda: box.set_timeout(life(req)))  # counted from now
        return {}

    def op_network(self, req: dict) -> dict:
        """The rules change on the running box, connections already open included. Read back before it answers."""
        rules = self.egress(str(req["network"]), req)
        box = self.box(self.client(), str(req["id"]))
        self.retry(lambda: box.set_egress(rules["mode"], allow=rules.get("allow")))
        self.check_egress(self.retry(box.refresh), rules)
        return {}

    def op_url(self, req: dict) -> dict:
        """A private address: it opens with the token in the URL, which allbox hides unless --show-token."""
        access = str(self.config.get("url_access") or "private")
        if access not in ("private", "public"):
            raise ProviderError(f"options.url_access {access!r}: want private or public", "bad_request")
        p = self.box(self.client(), str(req["id"])).ports.expose(int(req["port"]), access)
        return {"url": p["url"] + (f"/?qr_token={p['token']}" if p.get("token") else "")}
