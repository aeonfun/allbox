"""Phron Sandboxes: the Standard Sandbox, the Standard Devbox and the Performance Devbox. See docs/providers/phron.md.

Plain HTTP (stdlib urllib), key PHRON_API_KEY. The control plane is Phron's E2B-compatible REST API at
https://api.phronsandbox.com (header `X-API-KEY`); commands and files go to the box's own agent at
https://49983-<id>.phronsandbox.com (header `X-Access-Token`). The E2B SDK is not used: an E2B create takes its
size from the template, a Phron create takes vCPU, memory and disk itself.

- Template = `--image`, else options.prebuilt, else options.template (default `base`, a Standard Sandbox).
  `computer` is a Standard Devbox (a full Linux machine), `computer@cpu=performance` a Performance Devbox;
  `base@hel1` picks Helsinki (default Falkenstein).
- Sizes, vCPU with GiB per vCPU: Standard Sandbox 1, 2, 4, 8, 16 or 24 with 2, 3 or 4; Standard Devbox the same up
  to 8 vCPU; Performance Devbox also 16 and 24, and 6 GiB up to 16 vCPU. An ask is rounded up to the first that fits.
- Labels = the box's metadata, sent with the create (at most 16 KiB); list filters on it, so allbox checks the live
  labels before it removes, extends or reaps a box.
- life_s = the box's timeout; Phron deletes the box then (native TTL). A pause ends that timeout: a paused box is
  deleted by allbox's reaper at its TTL, and by Phron after options.paused_retention_s (default 24 h) at the latest.
  resume sets the timeout again.
- A request to a paused box wakes it, so exec, put and get refuse one: resume it first.
- exec, put and get take the box's token from a connect with no timeout. On a running box that leaves its end time as
  it is; only a paused box would get a new one (5 min), and those are refused before the connect.
- One request to a box ends after 30 min, the command in it does not: exec connects to the command again by its pid.
- A create carries an Idempotency-Key, so one sent again after a lost answer makes no second box.
- network: only "open" (this API takes no egress rules).
"""

from __future__ import annotations

import base64
import codecs
import http.client
import json
import math
import os
import re
import secrets
import shlex
import time
import urllib.error
import urllib.parse
import urllib.request

from .. import LABEL, keys
from ..contract import Capabilities, OutputFn, Price, Provider, ProviderError, cap_text, need_mode
from . import _boxio as io
from . import _remote as R
from . import _safe

DOMAIN = "phronsandbox.com"
AGENT_PORT = 49983
CPUS = (1, 2, 4, 8, 16, 24)
GIB_PER_CPU = (2, 3, 4)
STANDARD, DEVBOX, PERFORMANCE = "Standard Sandbox", "Standard Devbox", "Performance Devbox"
DEVBOX_TEMPLATE = "computer"
DEVBOX_MAX_CPU = 8  # a Standard Devbox
DEVBOX_DISK_GIB = 10  # per vCPU, the disk either Devbox comes with
DISK_GIB = 4  # a Standard Sandbox's default disk
MIN_LIFE_S = 60
REPLAY = 1_000_000  # a reconnect to a command replays about its last 1 MiB of output (both streams together)
RECONNECTS = 5  # tries in a row that bring nothing before exec gives up
STEADY_S = 60  # a stream open this long got somewhere, whatever it carried
CHUNK = 64 << 20  # one request to a box carries at most 100 MB
_ID = re.compile(r"^[A-Za-z0-9-]+$")


def box_type(template: str) -> str:
    name, *suffixes = template.split("@")
    if "cpu=performance" in suffixes:  # only a Devbox takes it
        return PERFORMANCE
    return DEVBOX if name == DEVBOX_TEMPLATE else STANDARD


def pick_size(cpu: float, mem_gib: float, kind: str = STANDARD) -> tuple[int, int]:
    """The first size (vCPU, GiB) of this type that holds the ask."""
    top = 0, 0
    for n in CPUS:
        if kind == DEVBOX and n > DEVBOX_MAX_CPU:
            break
        for per in (*GIB_PER_CPU, 6) if kind == PERFORMANCE and n <= 16 else GIB_PER_CPU:
            top = n, n * per
            if n >= cpu and n * per >= mem_gib:
                return top
    raise ProviderError(
        f"{cpu:g} vCPU / {mem_gib:g} GiB is past the largest {kind} ({top[0]} vCPU / {top[1]} GiB)", "size"
    )


class PhronProvider(Provider):
    name = "phron"
    CAPS = Capabilities(
        name="phron",
        network=["open"],
        arch=["x64"],
        ops=["create", "exec", "put", "get", "destroy", "list", "extend", "pause", "resume"],
        pause=True,
        labels=True,
        native_ttl=True,
        max_cpu=24,
        max_mem_gib=96,
        max_disk_gib=320,
        max_life_s=365 * 86400,
        key_env=["PHRON_API_KEY"],
        needs=[],
        extra="phron",
        notes=(
            "Standard Sandbox by default; --image computer makes a Standard Devbox and computer@cpu=performance a "
            "Performance Devbox (full Linux machines). Price = Standard Sandbox rate, too low for a Devbox."
        ),
        # https://phron.net/pricing/sandboxes/, checked 2026-12-30: Standard Sandbox, billed per second
        price=Price(vcpu_hour=0.001, gib_hour=0.00095, disk_gib_hour=0.000096),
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

    @property
    def domain(self) -> str:
        return str(self.config.get("domain") or DOMAIN)

    def api(
        self, method: str, path: str, body: object = None, headers: dict | None = None, timeout: float = 90, opener=None
    ) -> object:
        """One control plane call."""
        if not self.secret:
            raise ProviderError("no Phron key: set PHRON_API_KEY", "auth")
        url = str(self.config.get("api_url") or f"https://api.{self.domain}").rstrip("/") + path
        hdr = {"X-API-KEY": self.secret, **(headers or {})}
        try:
            return R.http_json(
                method, url, hdr, body, timeout, f"phron {method} {path.split('?')[0]}", opener or self.opener
            )
        except R.HttpError as e:
            msg = str(e).lower()
            if e.status in (400, 429) and ("balance" in msg or "wallet" in msg):
                raise R.HttpError(str(e), "credit", e.status, e.body) from None
            raise

    def retried(self, fn):
        """fn() again while it fails with outage or rate: for reads and calls that are safe to repeat."""
        return R.retry(fn, sleep=self.sleep)

    @staticmethod
    def box_id(value: object) -> str:
        """A box id, checked: it becomes part of a host name the box's token is sent to."""
        sid = str(value or "")
        if not _ID.match(sid):
            raise ProviderError(f"bad box id {sid!r}", "bad_request")
        return sid

    def info(self, sid: str) -> dict:
        try:
            out = self.retried(lambda: self.api("GET", f"/sandboxes/{sid}"))
        except ProviderError as e:
            if e.kind == "gone":
                raise ProviderError(f"box {sid} is gone", "gone") from None
            raise
        return out if isinstance(out, dict) else {}

    def token(self, sid: str) -> str:
        """The access token of a running box. A paused one is refused: connect would resume it."""
        if self.info(sid).get("state") == "paused":
            raise ProviderError(f"box {sid} is paused: resume it first", "other")
        out = self.retried(lambda: self.api("POST", f"/v2/sandboxes/{sid}/connect", {}))
        tok = str((out or {}).get("envdAccessToken") or "")
        if not tok:
            raise ProviderError(f"phron connect {sid}: answer has no access token", "outage")
        return keys.remember(tok)

    # ------------------------------------------------------------ the box's agent

    def agent(
        self,
        sid: str,
        token: str,
        path: str,
        data: bytes | None = None,
        headers: dict | None = None,
        timeout: float = 120,
    ):
        """An open response from the box's own agent (POST with data, else GET)."""
        url = f"https://{AGENT_PORT}-{sid}.{self.domain}{path}"
        req = urllib.request.Request(url, data=data, method="GET" if data is None else "POST")
        req.add_header("User-Agent", R.USER_AGENT)
        req.add_header("X-Access-Token", token)
        user = self.config.get("user")  # default: the box's `user` account
        if user:
            req.add_header("Authorization", "Basic " + base64.b64encode(f"{user}:".encode()).decode())
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        what = f"phron box {sid} {path.split('?')[0]}"
        try:
            return (self.opener or urllib.request.urlopen)(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            text = e.read()[:2048].decode("utf-8", "replace").strip()
            kind = R.kind_of_status(e.code, text)
            raise R.HttpError(keys.scrub(f"{what}: HTTP {e.code} {text[:400]}"), kind, e.code) from None
        except OSError as e:
            raise ProviderError(keys.scrub(f"{what}: {e}"), "outage") from None

    def run(
        self,
        sid: str,
        token: str,
        cmd: str,
        cwd: str | None = None,
        env: dict | None = None,
        timeout_s: int = 600,
        col: io.Collector | None = None,
    ) -> tuple[int, str, str]:
        """process.Process/Start over connect+json: 5 byte frame header (flags, length), JSON events.

        A stream that ends before the command does (Phron ends every request after 30 min) is taken up again with
        process.Process/Connect. That replays the last REPLAY bytes of output, so what was already read is skipped.
        """
        col = col or io.Collector()
        if timeout_s:  # ended in the box, so a command past its time exits 124
            cmd = f"exec timeout -k 10 {int(timeout_s)} /bin/bash -c {shlex.quote(cmd)}"
        process: dict = {"cmd": "/bin/bash", "args": ["-l", "-c", cmd]}
        if cwd:
            process["cwd"] = cwd
        if env:
            process["envs"] = env  # a field of its own: no value lands in the command
        limit = {"Connect-Timeout-Ms": str((int(timeout_s) + 30) * 1000)} if timeout_s else {}
        state = _Command(col)
        why = self._follow(sid, token, "Start", {"process": process, "stdin": False}, limit, state)
        fails = 0
        while state.end is None:
            if state.pid is None:  # never started, as far as we know: not safe to send again
                raise ProviderError(keys.scrub(f"phron exec on {sid}: {why}"), "outage")
            if fails >= RECONNECTS:
                raise ProviderError(
                    keys.scrub(f"phron exec on {sid}: lost the command (pid {state.pid}, it may still run): {why}"),
                    "outage",
                )
            if fails:
                self.sleep(2**fails)
            token = self.token(sid)  # refuses a box that was paused meanwhile: a connect would wake it
            state.reconnected()
            before, opened = state.events, time.monotonic()
            try:
                why = self._follow(sid, token, "Connect", {"process": {"pid": state.pid}}, {}, state)
            except ProviderError as e:
                if e.kind not in ("outage", "rate"):
                    raise
                why = str(e)
            # A replay that cannot be matched looks new, so bytes alone do not show that the command was reached again.
            progressed = state.exact and state.events > before
            fails = 0 if progressed or time.monotonic() - opened >= STEADY_S else fails + 1
        if state.end.get("exited"):
            code = int(state.end.get("exitCode") or 0)
        else:  # ended by a signal: "signal: N"
            sig = re.search(r"\d+", str(state.end.get("status") or ""))
            code = 128 + int(sig.group()) if sig else 255
        return code, col.text("stdout"), col.text("stderr")

    def _follow(self, sid: str, token: str, call: str, body: dict, headers: dict, state: _Command) -> str:
        """Read one stream of a command into state; returns why it ended when the command had not."""
        msg = json.dumps(body).encode()
        headers = {
            "Content-Type": "application/connect+json",
            "Connect-Protocol-Version": "1",
            "Keepalive-Ping-Interval": "50",
            **headers,
        }
        frame = b"\0" + len(msg).to_bytes(4, "big") + msg
        try:
            with self.agent(sid, token, f"/process.Process/{call}", frame, headers) as r:
                while True:
                    head = _read(r, 5)
                    if not head:
                        break
                    ev = json.loads(_read(r, int.from_bytes(head[1:5], "big")))
                    if head[0] & 2:  # the end of the stream, with its error
                        err = ev.get("error")
                        if not err:
                            break
                        text = keys.scrub(f"phron exec: {err.get('code')}: {err.get('message', '')}")
                        if err.get("code") in ("invalid_argument", "not_found"):
                            raise ProviderError(text, "bad_request" if err["code"] == "invalid_argument" else "other")
                        if state.pid is None:
                            raise ProviderError(text, "other")
                        return text
                    state.take(ev.get("event") or {})
        except (OSError, ValueError, http.client.HTTPException) as e:
            return f"the stream broke: {e}"
        return "no exit status (the stream ended)"

    def upload(self, sid: str, token: str, path: str, data: bytes) -> None:
        q = {"path": path, **({"username": self.config["user"]} if self.config.get("user") else {})}
        headers = {"Content-Type": "application/octet-stream"}
        with self.agent(sid, token, "/files?" + urllib.parse.urlencode(q), data, headers, 900) as r:
            r.read()

    def download(self, sid: str, token: str, path: str) -> bytes:
        q = {"path": path, **({"username": self.config["user"]} if self.config.get("user") else {})}
        try:
            with self.agent(sid, token, "/files?" + urllib.parse.urlencode(q), timeout=900) as r:
                return r.read()
        except (OSError, http.client.HTTPException) as e:
            raise ProviderError(f"phron get {path}: {e}", "transfer") from None

    # ------------------------------------------------------------ ops

    def op_create(self, req: dict) -> dict:
        need_mode(self.CAPS, req.get("network") or "open")
        if req.get("arch") not in (None, "", "x64"):
            raise ProviderError("phron has x64 boxes only", "unsupported")
        if req.get("from"):
            raise ProviderError("phron has no snapshots", "image")
        template = str(req.get("image") or R.prebuilt_ref(self.config, req) or self.config.get("template") or "base")
        kind = box_type(template)
        cpu, mem = pick_size(float(req.get("cpu") or 1), float(req.get("mem_gib") or 2), kind)
        own_disk = DISK_GIB if kind == STANDARD else DEVBOX_DISK_GIB * cpu
        disk = math.ceil(float(req.get("disk_gib") or 0))
        retention = int(self.config.get("paused_retention_s", 86400))
        labels = io.create_labels(req)
        body: dict = {
            "templateID": template,
            "metadata": labels,
            "cpuCount": cpu,
            "memoryMB": mem * 1024,
            "timeout": max(MIN_LIFE_S, int(req.get("life_s") or 3600)),
            "autoPause": False,  # the timeout deletes the box
        }
        if disk > own_disk:
            body["diskSizeMB"] = disk * 1024
        if retention:
            body["pausedRetentionSeconds"] = max(3600, retention)
        idem = {"Idempotency-Key": f"{LABEL}-{labels[f'{LABEL}-ref']}"}
        try:
            # sent again under the same key: a box made while the answer was lost is then learned, not made twice
            made = self.retried(lambda: self.api("POST", "/v2/sandboxes", body, idem, 120))
        except ProviderError as e:
            if e.kind == "gone":  # the only 404 a create has
                raise ProviderError(f"phron template {template} not found: {e}", "image") from None
            raise
        sid = self.box_id((made or {}).get("sandboxID"))
        try:
            token = keys.remember(str(made.get("envdAccessToken") or ""))
            code, _, err = self.run(sid, token, io.MKWORK, timeout_s=60)
            if code:
                raise ProviderError("mkdir /work failed: " + err[-300:], "other")
            info = self.info(sid)
        except BaseException as e:  # never leave a half made box billing
            _safe.cleanup_or_raise(e, sid, lambda: self._delete(sid))
            raise
        disk_mb = info.get("diskSizeMB") or max(disk, own_disk) * 1024
        return {
            "id": sid,
            "cpu": int(made.get("cpuCount") or cpu),
            "mem_gib": (made.get("memoryMB") or mem * 1024) / 1024,
            "disk_gib": disk_mb / 1024,
        }

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        sid = self.box_id(req["id"])
        env = _safe.check_env(req.get("env"))
        timeout = req.get("timeout_s")
        timeout = 600 if timeout is None else max(0, math.ceil(float(timeout)))
        col = io.Collector(on_output)
        code, out, err = self.run(sid, self.token(sid), str(req["cmd"]), req.get("cwd"), env, timeout, col)
        if code == 124 and timeout:
            err += f"\n[timed out after {timeout}s]"
        return {"exit": code, "stdout": cap_text(out), "stderr": cap_text(err)}

    def op_put(self, req: dict) -> dict:
        sid = self.box_id(req["id"])
        data, is_dir = io.pack_req(req, self.config)
        token = self.token(sid)
        tgz = f"/tmp/{LABEL}-{secrets.token_hex(6)}.tgz"
        parts = []
        for off in range(0, len(data), CHUNK):
            parts.append(f"{tgz}.{len(parts):05d}")
            self.upload(sid, token, parts[-1], data[off : off + CHUNK])
        joined = " ".join(shlex.quote(p) for p in parts)
        name = os.path.basename(str(req["local"]).rstrip("/"))
        cmd = (
            f"cat {joined} > {tgz} && rm -f {joined} && "
            + "{ "
            + io.unpack_remote_cmd(tgz, str(req["remote"]), is_dir, name)
            + "; }"
        )
        code, _, err = self.run(sid, token, cmd)
        if code:
            raise ProviderError(f"unpack into {req['remote']} failed: {err[-300:]}", "transfer")
        return {}

    def op_get(self, req: dict) -> dict:
        sid = self.box_id(req["id"])
        remote = str(req["remote"])
        token = self.token(sid)
        if req.get("file"):  # one file through the file API, no tar in the box
            try:
                data = self.download(sid, token, remote)
            except ProviderError as e:
                if e.kind == "gone":
                    raise ProviderError(f"no such path in the box: {remote}", "bad_request") from None
                raise
            io.write_file(data, str(req["local"]))
            return {}
        tgz = f"/tmp/{LABEL}-{secrets.token_hex(6)}.tgz"
        code, out, err = self.run(sid, token, _safe.pack_cmd(io.pack_remote_cmd, remote, tgz))
        if code == 3:
            raise ProviderError(f"no such path in the box: {remote}", "bad_request")
        if code:
            raise ProviderError(f"tar of {remote} failed: {err[-300:]}", "transfer")
        data = self.download(sid, token, tgz)
        self.run(sid, token, f"rm -f {tgz}", timeout_s=60)
        name = os.path.basename(remote.rstrip("/"))
        io.unpack_local(data, str(req["local"]), out.strip().endswith("DIR"), name)
        return {}

    def _delete(self, sid: str) -> None:
        try:
            self.retried(lambda: self.api("DELETE", f"/sandboxes/{sid}"))
        except ProviderError as e:
            if e.kind != "gone":
                raise

    def op_destroy(self, req: dict) -> dict:
        self._delete(self.box_id(req["id"]))
        return {}

    def op_list(self, req: dict) -> dict:
        if req.get("snapshots"):
            return {"snapshots": []}  # no snapshots here
        want = io.labels_of(req)
        narrow = {}
        if want:  # each half URL-encoded, then the pairs as one query value (encoded twice, as the E2B SDK sends it)
            pairs = {urllib.parse.quote(k, safe=""): urllib.parse.quote(v, safe="") for k, v in want.items()}
            narrow = {"metadata": urllib.parse.urlencode(pairs)}
        boxes: list[dict] = []
        cursor = ""
        seen: dict[str, str] = {}

        def opener(request, timeout=None):  # the next page's token is an answer header
            r = (self.opener or urllib.request.urlopen)(request, timeout=timeout)
            seen["next"] = (getattr(r, "headers", None) or {}).get("x-next-token") or ""
            return r

        for _ in range(500):
            query = {"limit": "100", **narrow, **({"nextToken": cursor} if cursor else {})}
            path = "/v2/sandboxes?" + urllib.parse.urlencode(query)
            page = self.retried(lambda path=path: self.api("GET", path, opener=opener))
            for s in page if isinstance(page, list) else []:
                md = dict(s.get("metadata") or {})
                if io.matches(md, want):  # filtered again here: never trust the server filter alone
                    boxes.append(
                        {
                            "id": s.get("sandboxID"),
                            "labels": md,
                            "created": s.get("startedAt", ""),
                            "state": s.get("state", ""),
                        }
                    )
            nxt = seen.get("next", "")
            if not nxt or nxt == cursor:
                return {"boxes": boxes}
            cursor = nxt
        raise ProviderError("phron list: too many pages", "outage")

    def op_extend(self, req: dict) -> dict:
        sid = self.box_id(req["id"])
        life = int(req.get("life_s") or 0)
        if life <= 0:
            raise ProviderError("phron extend needs a life_s", "unsupported")
        if self.info(sid).get("state") == "paused":
            return {}  # a paused box has no timeout: the ledger holds the new expiry, resume sets it
        self.retried(lambda: self.api("POST", f"/sandboxes/{sid}/timeout", {"timeout": max(MIN_LIFE_S, life)}))
        return {}

    def op_pause(self, req: dict) -> dict:
        sid = self.box_id(req["id"])
        if self.info(sid).get("state") == "paused":
            return {}
        try:  # 503 (busy) and 504 (not paused yet) are asked again
            self.retried(lambda: self.api("POST", f"/sandboxes/{sid}/pause", {"memory": True}))
        except R.HttpError as e:
            if e.status != 409:  # already paused: read back below
                raise
        deadline = self.clock() + 300
        while self.info(sid).get("state") != "paused":
            if self.clock() > deadline:
                raise ProviderError(f"box {sid} did not pause within 5 min", "outage")
            self.sleep(1)
        return {}

    def op_resume(self, req: dict) -> dict:
        sid = self.box_id(req["id"])
        life = max(MIN_LIFE_S, int(req.get("life_s") or 300))
        self.retried(lambda: self.api("POST", f"/v2/sandboxes/{sid}/connect", {"timeout": life}))
        return {}


class _Command:
    """What was read of one command, over as many streams as it took."""

    def __init__(self, col: io.Collector):
        self.col = col
        self.pid: int | None = None
        self.end: dict | None = None
        self.events = 0  # events that brought something new
        self.got = {"stdout": 0, "stderr": 0}  # bytes passed on
        self.exact = True  # the current stream's replay can be matched against what was read
        self.skip = {"stdout": 0, "stderr": 0}  # bytes of a replay still to drop
        self.decoders = {s: codecs.getincrementaldecoder("utf-8")("replace") for s in self.got}

    def reconnected(self) -> None:
        """The next stream starts with a replay."""
        self.exact = sum(self.got.values()) < REPLAY
        if self.exact:
            self.skip = dict(self.got)  # the replay starts at the first byte
        else:  # it starts somewhere in what was read: say so rather than guess where
            self.skip = dict.fromkeys(self.got, 0)
            self.col.add("stderr", "\n[allbox: reconnected to the command, up to 1 MiB of its output may repeat]\n")

    def take(self, ev: dict) -> None:
        if "start" in ev:
            self.pid = ev["start"].get("pid") or self.pid
        for stream, decoder in self.decoders.items():
            chunk = base64.b64decode((ev.get("data") or {}).get(stream) or "")
            old = min(self.skip[stream], len(chunk))
            self.skip[stream] -= old
            if chunk[old:]:
                self.got[stream] += len(chunk) - old
                self.events += 1
                self.col.add(stream, decoder.decode(chunk[old:]))
        if "keepalive" in ev:
            self.events += 1
        if "end" in ev:
            self.end = ev["end"] or {}


def _read(r, n: int) -> bytes:
    """Exactly n bytes of a response, or b"" at its end; a stream cut inside a frame is an error."""
    buf = bytearray()
    while len(buf) < n:
        chunk = r.read(n - len(buf))
        if not chunk:
            if buf:
                raise ValueError("stream cut inside a frame")
            break
        buf += chunk
    return bytes(buf)
