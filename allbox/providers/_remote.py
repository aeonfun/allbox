"""Shared plumbing for providers that reach a box over SSH or a plain REST API (nirvana, dedalus, azure,
blacksmith): JSON over HTTPS with the key in a header, tar.gz packing for put/get, an SSH runner that
streams and maps a timeout to exit 124, per-box SSH keys under the state dir, and this machine's public IP.

Keys are never put on a command line: HTTP keys go in a request header from this process, and SSH uses
key files made here (no agent, no user ssh config).
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import NAME, config, keys
from ..contract import CAP, OutputFn, ProviderError, cap_text, classify
from ._boxio import MKWORK as MKWORK  # one copy of the tar and prebuilt helpers, shared with the SDK providers
from ._boxio import pack as pack
from ._boxio import pack_remote_cmd, pack_req, unpack_local, unpack_remote_cmd
from ._boxio import prebuilt_ref as prebuilt_ref

USER_AGENT = f"{NAME}-client"  # some provider CDNs refuse Python-urllib's default agent (Cloudflare 1010)

# What ssh itself prints when the way to the box failed (exit 255), not the command.
SSH_FAIL = re.compile(
    r"(?i)ssh: |connection (refused|timed out|closed|reset)|kex_exchange|broken pipe|no route to host|"
    r"operation timed out|lost connection|permission denied \(publickey|host key verification failed"
)


# ------------------------------------------------------------------ HTTP


class HttpError(ProviderError):
    def __init__(self, message: str, kind: str, status: int = 0, body: object = None):
        super().__init__(message, kind)
        self.status = status
        self.body = body


def kind_of_status(status: int, text: str = "") -> str:
    t = (text or "").lower()
    if status in (401, 403):
        return "auth"
    if status == 402 or "insufficient funds" in t or "credit" in t:
        return "credit"
    if "quota" in t:
        return "quota"
    if status == 404:
        return "gone"
    if status == 429:
        return "rate"
    if status >= 500:
        return "outage"
    if status in (400, 422):
        return "bad_request"
    return "other"


def http_json(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: object = None,
    timeout: float = 60,
    what: str = "",
    opener=None,
) -> object:
    """One JSON request. Raises HttpError with a kind; the message is scrubbed of known keys.

    opener is the urlopen to use (tests pass a fake)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", USER_AGENT)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    label = what or f"{method} {url.split('?')[0]}"
    try:
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read()[:16384]
        text = raw.decode("utf-8", "replace").strip()
        parsed: object = None
        try:
            parsed = json.loads(raw)
        except ValueError:
            pass
        msg = text[:400]
        if isinstance(parsed, dict):
            parts = [
                str(parsed.get(k))
                for k in ("error_code", "type", "title", "message", "detail", "error")
                if parsed.get(k) and not isinstance(parsed.get(k), (dict, list))
            ]
            msg = ": ".join(parts) or msg
        raise HttpError(
            keys.scrub(f"{label}: HTTP {e.code} {msg}"), kind_of_status(e.code, msg), e.code, parsed
        ) from None
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
        raise HttpError(keys.scrub(f"{label}: {e}"), "outage") from None
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        raise HttpError(keys.scrub(f"{label}: answer is not JSON: {raw[:200]!r}"), "outage") from None


def my_ip(urls: list[str] | None = None, opener=None) -> str:
    """This machine's public IPv4 (for an SSH allow rule)."""
    last = ""
    for url in urls or ["https://api.ipify.org", "https://checkip.amazonaws.com", "https://ifconfig.me/ip"]:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with (opener or urllib.request.urlopen)(req, timeout=15) as r:
                ip = r.read(64).decode().strip()
        except (urllib.error.URLError, OSError) as e:
            last = str(e)
            continue
        parts = ip.split(".")
        if len(parts) == 4 and all(p.isdigit() and int(p) < 256 for p in parts):
            return ip
        last = f"{url} answered {ip[:40]!r}"
    raise ProviderError(f"cannot find this machine's public IPv4 (for the SSH rule): {last}", "outage")


# ------------------------------------------------------------------ state + SSH keys


def state(provider: str) -> Path:
    d = config.state_dir() / "providers" / provider
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def safe_name(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]", "_", str(s))
    if not s or s in (".", ".."):
        raise ProviderError(f"bad box name {s!r}", "bad_request")
    return s


def box_key(provider: str, box: str) -> Path:
    """A per-box ed25519 key (made on first call) under STATE/providers/<provider>/keys/<box>/id_ed25519."""
    d = state(provider) / "keys" / safe_name(box)
    k = d / "id_ed25519"
    if k.exists() and Path(str(k) + ".pub").exists():
        return k
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = d / f"tmp-{os.getpid()}"
    p = subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", f"{NAME}-{provider}", "-f", str(tmp), "-q"],
        capture_output=True,
        text=True,
    )
    if p.returncode != 0:
        raise ProviderError(f"ssh-keygen failed: {p.stderr.strip()[-200:]}", "other")
    os.replace(str(tmp) + ".pub", str(k) + ".pub")
    os.replace(tmp, k)
    return k


def drop_box_key(provider: str, box: str) -> None:
    shutil.rmtree(state(provider) / "keys" / safe_name(box), ignore_errors=True)


def pub_key(k: Path) -> str:
    return Path(str(k) + ".pub").read_text().strip()


# ------------------------------------------------------------------ SSH


def ssh_opts(key: Path, known_hosts: Path) -> list[str]:
    return [
        "-F",
        "/dev/null",
        "-i",
        str(key),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "IdentityAgent=none",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f"UserKnownHostsFile={known_hosts}",
        "-o",
        "ConnectTimeout=20",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=4",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ForwardX11=no",
        "-o",
        "PermitLocalCommand=no",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
    ]


def run_stream(
    argv: list[str],
    timeout: float | None,
    on_output: OutputFn | None = None,
    stdin: bytes | None = None,
    stdout_file: str | None = None,
) -> tuple[int, bytes, bytes]:
    """Run argv, stream stdout/stderr to on_output, keep the last CAP bytes of each. Timeout = exit 124.

    stdout_file: write stdout there in full (no cap, nothing kept in memory, not streamed); for get."""
    p = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    bufs = {"stdout": bytearray(), "stderr": bytearray()}

    def pump(stream, name):
        if name == "stdout" and stdout_file:
            with open(stdout_file, "wb") as f:
                for chunk in iter(lambda: stream.read1(65536), b""):
                    f.write(chunk)
            return
        for chunk in iter(lambda: stream.read1(65536), b""):
            bufs[name] += chunk
            if len(bufs[name]) > 2 * CAP:
                del bufs[name][: len(bufs[name]) - CAP]
            if on_output:
                on_output(name, chunk.decode("utf-8", "replace"))

    ts = [
        threading.Thread(target=pump, args=(p.stdout, "stdout"), daemon=True),
        threading.Thread(target=pump, args=(p.stderr, "stderr"), daemon=True),
    ]
    for t in ts:
        t.start()
    if stdin is not None:

        def feed():
            try:
                p.stdin.write(stdin)
                p.stdin.close()
            except OSError:
                pass

        threading.Thread(target=feed, daemon=True).start()
    try:
        code = p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, 9)
        except OSError:
            p.kill()
        p.wait()
        code = 124
        bufs["stderr"] += f"\n[timed out after {timeout:g}s]".encode()
    for t in ts:
        t.join(timeout=None if stdout_file else 5)  # a file being written must be complete
    return code, bytes(bufs["stdout"]), bytes(bufs["stderr"])


GUARD_EXIT = 197  # exit code of a failed Ssh guard; counts only with GUARD_MARK on stderr
GUARD_MARK = f"{NAME}-guard:"


def guard_cmd(test: str, why: str) -> str:
    """An Ssh guard: shell run in the same ssh call before each remote command (no extra round trip). When
    test fails, the command does not run and Ssh.run raises kind "gone" with why."""
    return f"{test} || {{ echo {shlex.quote(GUARD_MARK + ' ' + why)} >&2; exit {GUARD_EXIT}; }}; "


class Ssh:
    """One box reached over ssh with a key file made here. guard: a guard_cmd put before every remote command
    run through run/check/exec/put/get (not get_file, which is scp)."""

    def __init__(self, user: str, host: str, key: Path, known_hosts: Path, runner=None, guard: str = ""):
        self.user, self.host, self.key, self.known_hosts = user, host, key, known_hosts
        self.runner = runner or run_stream
        self.guard = guard

    def argv(self, remote: str) -> list[str]:
        return ["ssh", *ssh_opts(self.key, self.known_hosts), f"{self.user}@{self.host}", remote]

    def run(
        self,
        remote: str,
        timeout: float | None,
        on_output: OutputFn | None = None,
        stdin: bytes | None = None,
        stdout_file: str | None = None,
    ) -> tuple[int, bytes, bytes]:
        argv = self.argv(self.guard + remote)
        if stdout_file:
            code, out, err = self.runner(argv, timeout, on_output, stdin, stdout_file=stdout_file)
        else:
            code, out, err = self.runner(argv, timeout, on_output, stdin)
        if self.guard and code == GUARD_EXIT:
            mark = GUARD_MARK.encode()
            line = next((x for x in err.splitlines() if x.startswith(mark)), None)
            if line is not None:
                why = line[len(mark) :].decode("utf-8", "replace").strip()
                raise ProviderError(f"box at {self.host}: {why}", "gone")
        return code, out, err

    def check(self, remote: str, timeout: float = 300, stdin: bytes | None = None, kind: str = "other") -> bytes:
        code, out, err = self.run(remote, timeout, None, stdin)
        if code:
            e = err.decode("utf-8", "replace").strip()[-500:]
            if code == 255 and SSH_FAIL.search(e):
                kind = "transfer" if kind == "transfer" else "outage"
            raise ProviderError(keys.scrub(f"ssh {self.host}: exit {code}: {e}"), kind)
        return out

    def exec(self, req: dict, on_output: OutputFn | None = None, sudo: bool = False) -> dict:
        """The exec op over ssh: `timeout -k 10 N bash -lc CMD`, so a command past timeout_s exits 124.

        timeout_s 0 or missing = no timeout; fractions round up to whole seconds.
        env goes over ssh's stdin as export lines (never in the remote command line or the guest's argv).
        """
        t = math.ceil(float(req.get("timeout_s") or 0))
        env = env_lines(req.get("env"))
        line = shell_cmd(str(req["cmd"]), req.get("cwd") or "/work", None)
        if env:
            line = ENV_FROM_STDIN + line
        remote = f"timeout -k 10 {t} bash -lc {shlex.quote(line)}" if t > 0 else f"bash -lc {shlex.quote(line)}"
        code, out, err = self.run(remote, t + 60 if t > 0 else None, on_output, env.encode() if env else None)
        e = err.decode("utf-8", "replace")
        if code == 255 and SSH_FAIL.search(e):
            raise ProviderError(keys.scrub(f"ssh to {self.host} failed: {e.strip()[-300:]}"), "outage")
        if code == 124:
            e += f"\n[timed out after {t}s]"
        return {"exit": code, "stdout": cap_text(out), "stderr": cap_text(e)}

    def put(self, req: dict, config: dict | None = None) -> dict:
        """config: the provider's options (put_never); the request's cache fields are used too (pack_req)."""
        data, is_dir = pack_req(req, config)
        tgz = f"/tmp/.{NAME}-{os.urandom(6).hex()}.tgz"
        name = os.path.basename(str(req["local"]).rstrip("/"))
        cmd = f"cat > {tgz} && {{ {unpack_remote_cmd(tgz, str(req['remote']), is_dir, name)}; }}"
        self.check("bash -c " + shlex.quote(cmd), 1800, stdin=data, kind="transfer")
        return {}

    def get(self, req: dict) -> dict:
        """The tar.gz comes back on stdout into a local temp file (any size; never through the capped buffer)."""
        tgz = f"/tmp/.{NAME}-{os.urandom(6).hex()}.tgz"
        remote = str(req["remote"])
        cmd = f"{missing_check(remote)}; {{ {pack_remote_cmd(remote, tgz)}; }} >&2 && cat {tgz}; rc=$?; rm -f {tgz}; exit $rc"
        with tempfile.TemporaryDirectory(prefix=f".{NAME}-get-") as tmp:
            dl = os.path.join(tmp, "get.tgz")
            code, _, err = self.run("bash -c " + shlex.quote(cmd), 1800, stdout_file=dl)
            if code:
                e = err.decode("utf-8", "replace").strip()[-300:]
                if code == MISSING:
                    raise ProviderError(f"get {remote}: no such path in the box", "bad_request")
                kind = "transfer" if code in (124, 255) else "other"
                raise ProviderError(keys.scrub(f"get {remote}: copy failed (exit {code}): {e}"), kind)
            is_dir = err.strip().endswith(b"DIR")
            unpack_local(dl, str(req["local"]), is_dir, os.path.basename(remote.rstrip("/")))
        return {}

    def get_file(self, req: dict) -> dict:
        """get with "file": true: one regular file (symlinks followed) copied with scp (SFTP), no shell or tar
        in the box. Anything but a regular file fails (scp without -r refuses a folder)."""
        remote, local = str(req["remote"]), str(req["local"])
        Path(local).parent.mkdir(parents=True, exist_ok=True)
        argv = ["scp", "-q", *ssh_opts(self.key, self.known_hosts), f"{self.user}@{self.host}:{remote}", local]
        code, _, err = self.runner(argv, 1800, None, None)
        if code:
            e = err.decode("utf-8", "replace").strip()[-300:]
            kind = "transfer" if code in (124, 255) and (code == 124 or SSH_FAIL.search(e)) else "other"
            raise ProviderError(keys.scrub(f"get {remote}: scp failed (exit {code}): {e}"), kind)
        return {}


def wait_ssh(
    s: Ssh, deadline: float, ready_cmd: str, alive=None, sleep=time.sleep, retry_timeout: bool = False
) -> None:
    """Retry ready_cmd over ssh until it exits 0 (sshd comes up some seconds after the VM).
    retry_timeout: a try that hits its own 240 s limit (exit 124) is tried again until the deadline too,
    each try cut to the time left (at least 30 s), instead of failing the create."""
    last = b""
    while True:
        limit = max(30.0, min(240.0, deadline - time.time())) if retry_timeout else 240
        code, _, err = s.run(ready_cmd, limit)
        if code == 0:
            return
        last = err
        again = code == 255 or (retry_timeout and code == 124)
        if not again or time.time() > deadline:
            raise ProviderError(
                keys.scrub(
                    f"box at {s.host} not usable over ssh (exit {code}): {last.decode('utf-8', 'replace')[-300:]}"
                ),
                "outage",
            )
        if alive is not None:
            alive()
        sleep(3)


# ------------------------------------------------------------------ shell + tar


MISSING = 44  # exit code of missing_check: the path to get does not exist


def missing_check(remote: str) -> str:
    """Shell that exits MISSING when remote does not exist, so get can tell bad_request from a failed copy."""
    return f"test -e {shlex.quote(remote.rstrip('/') or '/')} || exit {MISSING}"


# Prefix for a shell line whose env arrives on stdin as `export K='v'` lines (env_lines): the values never
# appear in a command line, a provider request's command field or the guest's process list.
ENV_FROM_STDIN = 'eval "$(cat)"; exec </dev/null; '


def env_lines(env: dict | None) -> str:
    """env as `export K='v'` lines for ENV_FROM_STDIN; names checked."""
    out = ""
    for k, v in (env or {}).items():
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(k)):
            raise ProviderError(f"bad env name {k!r}", "bad_request")
        out += f"export {k}={shlex.quote(str(v))}\n"
    return out


def shell_cmd(cmd: str, cwd: str | None, env: dict | None) -> str:
    """One shell string with env and cwd applied."""
    pre = ""
    for k, v in (env or {}).items():
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(k)):
            raise ProviderError(f"bad env name {k!r}", "bad_request")
        pre += f"export {k}={shlex.quote(str(v))}; "
    if cwd:
        pre += f"cd {shlex.quote(cwd)} && "
    return pre + cmd


def as_provider_error(e: BaseException, op: str = "") -> ProviderError:
    """Any exception as a ProviderError with a kind; outage in put/get becomes transfer. Text scrubbed."""
    if isinstance(e, ProviderError):
        return e
    k = classify(e)
    if k == "outage" and op in ("put", "get"):
        k = "transfer"
    return ProviderError(keys.scrub(f"{type(e).__name__}: {e}"), k)


def cleanup_failed_create(destroy, box_id: str, err: BaseException, waits=(3, 10), sleep=time.sleep) -> None:
    """Delete the box a failed create made, tried again after each wait. When it still fails, raise a
    ProviderError carrying box_id (kind of the first error), so the host keeps the box's ledger row live and
    `allbox rm` / reap delete it later, instead of a box that bills with no record."""
    last: BaseException | None = None
    for i in range(len(waits) + 1):
        try:
            destroy()
            return
        except Exception as e:  # noqa: BLE001 - any failure: try again, then report with the id
            last = e
            if i < len(waits):
                sleep(waits[i])
    kind = err.kind if isinstance(err, ProviderError) else classify(err) if isinstance(err, Exception) else "other"
    raise ProviderError(
        keys.scrub(
            f"{err or type(err).__name__}; deleting box {box_id} after that failed too ({last}): "
            "it may still bill, it stays in the ledger for `rm` / reap"
        ),
        kind,
        box_id=box_id,
    ) from None


def retry(fn, waits=(2, 5, 15), sleep=time.sleep, kinds=("outage", "rate")):
    """fn() again after each wait while it fails with an outage or rate kind (reads, or idempotent writes)."""
    for i in range(len(waits) + 1):
        try:
            return fn()
        except ProviderError as e:
            if i == len(waits) or e.kind not in kinds:
                raise
            sleep(waits[i])
    return None
