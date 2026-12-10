"""Shared plumbing for providers that reach a box over SSH or a plain REST API (nirvana, dedalus, azure,
blacksmith): JSON over HTTPS with the key in a header, tar.gz packing for put/get, an SSH runner that
streams and maps a timeout to exit 124, per-box SSH keys under the state dir, and this machine's public IP.

Keys are never put on a command line: HTTP keys go in a request header from this process, and SSH uses
key files made here (no agent, no user ssh config).
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import NAME, config, keys
from ..contract import CAP, OutputFn, ProviderError, cap_text, classify

USER_AGENT = f"{NAME}-client"  # some provider CDNs refuse Python-urllib's default agent (Cloudflare 1010)

# Shell that makes /work and hands it to the user exec runs as (run once at create).
MKWORK = (
    'if [ -d /work ] && [ -w /work ]; then :; elif [ "$(id -u)" = 0 ]; then mkdir -p /work; '
    'else sudo -n mkdir -p /work && sudo -n chown "$(id -u):$(id -g)" /work; fi'
)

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


def prebuilt_ref(cfg: dict, req: dict) -> str:
    """The image for the create request's "prebuilt" name from options.prebuilt (name -> image ref): "" when
    the request names none, starts from a snapshot or a registry image, or the name is not mapped (a plain box)."""
    name = str(req.get("prebuilt") or "")
    if not name or req.get("from") or req.get("image"):
        return ""
    ref = (cfg.get("prebuilt") or {}).get(name, "")
    return ref.strip() if isinstance(ref, str) else ""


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


class Ssh:
    """One box reached over ssh with a key file made here."""

    def __init__(self, user: str, host: str, key: Path, known_hosts: Path, runner=None):
        self.user, self.host, self.key, self.known_hosts = user, host, key, known_hosts
        self.runner = runner or run_stream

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
        if stdout_file:
            return self.runner(self.argv(remote), timeout, on_output, stdin, stdout_file=stdout_file)
        return self.runner(self.argv(remote), timeout, on_output, stdin)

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


def wait_ssh(s: Ssh, deadline: float, ready_cmd: str, alive=None, sleep=time.sleep) -> None:
    """Retry ready_cmd over ssh until it exits 0 (sshd comes up some seconds after the VM)."""
    last = b""
    while True:
        code, _, err = s.run(ready_cmd, 240)
        if code == 0:
            return
        last = err
        if code != 255 or time.time() > deadline:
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


def _skipped(rel: str, skip: list | None) -> bool:
    if not skip:
        return False
    rel = posixpath.normpath(rel.replace(os.sep, "/"))
    for s in skip:
        s = posixpath.normpath(str(s).strip().strip("/") or ".")
        if s not in (".", "..") and (rel == s or rel.startswith(s + "/")):
            return True
    return False


def _never(rel: str, never: list | None) -> bool:
    """rel holds one of never's folder paths (e.g. a/b) at any depth: a folder no box ever gets."""
    parts = Path(rel.replace(os.sep, "/")).parts
    for n in never or []:
        np = tuple(x for x in str(n).strip("/").split("/") if x)
        if np and any(parts[i : i + len(np)] == np for i in range(len(parts) - len(np) + 1)):
            return True
    return False


def pack(
    local: str, skip: list | None = None, cache: str | None = None, keep: int = 0, never: list | None = None
) -> tuple[bytes, bool]:
    """local as one tar.gz: a directory's contents (minus skip paths) or one file.

    never (options.put_never): folder paths left out at any depth of a folder put; a put of a path inside
    one is refused. cache + keep (a folder put's "cache" and "cache_keep" fields): the tarball is kept in
    the cache folder named by pack_digest and reused for a put of the same bytes; the newest keep stay. A
    cache that cannot be read or written is skipped."""
    p = Path(local)
    if not p.exists():
        raise ProviderError(f"no such local path: {local}", "bad_request")
    if never and _never(str(p.resolve()), never):
        raise ProviderError(f"{local} is in a put_never folder: never put in a box", "bad_request")
    if cache and int(keep or 0) > 0 and p.is_dir():
        key: Path | None
        try:
            key = Path(cache, pack_digest(p, skip, never) + ".tgz")
            if key.is_file():
                os.utime(key)
                return key.read_bytes(), True
        except OSError:
            key = None
        data, is_dir = pack(local, skip, never=never)
        if key is not None:
            _cache_put(key, data, int(keep))
        return data, is_dir
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        if p.is_dir():
            for c in sorted(p.iterdir()):
                t.add(
                    str(c),
                    arcname=c.name,
                    filter=lambda ti: None if _skipped(ti.name, skip) or _never(ti.name, never) else ti,
                )
        else:
            t.add(str(p), arcname=p.name)
    return buf.getvalue(), p.is_dir()


def pack_digest(p: Path, skip: list | None, never: list | None = None) -> str:
    """sha256 of every member pack() puts of folder p, in its order: path, type, mode, bytes, link target (the
    same filter, so equal digests mean an equal tarball but for file times)."""
    h = hashlib.sha256()

    def walk(path: Path, rel: str) -> None:
        if _skipped(rel, skip) or _never(rel, never):
            return
        st = path.lstat()
        h.update(f"{rel}\0{st.st_mode:o}\0".encode())
        if path.is_symlink():
            h.update(os.readlink(path).encode() + b"\0")
        elif path.is_dir():
            for c in sorted(os.listdir(path)):
                walk(path / c, f"{rel}/{c}")
        elif path.is_file():
            h.update(f"{st.st_size}\0".encode())
            with open(path, "rb") as f:
                for b in iter(lambda: f.read(1 << 20), b""):
                    h.update(b)
        h.update(b"\1")

    for c in sorted(p.iterdir()):
        walk(c, c.name)
    return h.hexdigest()


CACHE_PART_AGE = 3600  # a cache .part file older than this (seconds) is a write that died


def _cache_put(key: Path, data: bytes, keep: int) -> None:
    """Write key (atomic rename), then drop all but the newest keep tarballs and old .part files. Errors skipped."""
    tmp = None
    try:
        key.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=key.parent, suffix=".part")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, key)
            tmp = None
        finally:
            if tmp is not None:
                Path(tmp).unlink(missing_ok=True)
    except OSError:
        pass

    def age(q: Path) -> float:
        try:
            return q.stat().st_mtime
        except OSError:
            return 0.0

    try:
        for q in sorted(key.parent.glob("*.tgz"), key=age, reverse=True)[keep:]:
            q.unlink(missing_ok=True)
        cut = time.time() - CACHE_PART_AGE
        for q in key.parent.glob("*.part"):
            if age(q) < cut:
                q.unlink(missing_ok=True)
    except OSError:
        pass


def pack_req(req: dict, config: dict | None = None) -> tuple[bytes, bool]:
    """pack() for a put request: its skip, cache and cache_keep fields, and the provider's options.put_never."""
    return pack(
        str(req["local"]),
        req.get("skip"),
        req.get("cache"),
        int(req.get("cache_keep") or 0),
        (config or {}).get("put_never"),
    )


def unpack_remote_cmd(tgz: str, remote: str, is_dir: bool, name: str) -> str:
    q, t = shlex.quote(remote), shlex.quote(tgz)
    if is_dir:
        return f"mkdir -p {q} && tar --no-same-owner -xzf {t} -C {q} && rm -f {t}"
    d = shlex.quote(os.path.dirname(remote) or "/")
    return f'set -e; x=$(mktemp -d); tar --no-same-owner -xzf {t} -C "$x"; mkdir -p {d}; mv "$x"/{shlex.quote(name)} {q}; rm -rf "$x" {t}'


def pack_remote_cmd(remote: str, tgz: str) -> str:
    q = remote.rstrip("/") or "/"
    qq, tq = shlex.quote(q), shlex.quote(tgz)
    return (
        f"set -e; test -e {qq}; "
        f"if [ -d {qq} ]; then tar -czf {tq} -C {qq} .; "
        f"else tar -czf {tq} -C {shlex.quote(os.path.dirname(q) or '/')} {shlex.quote(os.path.basename(q))}; fi; "
        f"if [ -d {qq} ]; then echo DIR; else echo FILE; fi"
    )


def unpack_local(data: bytes | str | Path, local: str, is_dir: bool, name: str) -> None:
    """Unpack a tar.gz (bytes, or a path to the file) to local: a directory merges in, a file lands at local."""
    dst = Path(local)
    src = {"fileobj": io.BytesIO(data)} if isinstance(data, bytes) else {"name": str(data)}
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(mode="r:gz", **src) as t:
        try:
            t.extractall(tmp, filter="data")
        except TypeError:  # Python < 3.10.12 has no filter
            for m in t.getmembers():
                if m.name.startswith("/") or ".." in m.name.split("/"):
                    raise ProviderError(f"unsafe path in archive: {m.name}", "transfer") from None
            t.extractall(tmp)
        if is_dir:
            dst.mkdir(parents=True, exist_ok=True)
            _merge(Path(tmp), dst)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(Path(tmp) / name), str(dst))  # move, not rename: tmp may be another disk


def _merge(src: Path, dst: Path) -> None:
    for c in src.iterdir():
        if c.is_dir() and (dst / c.name).is_dir():
            _merge(c, dst / c.name)
        else:
            if (dst / c.name).is_dir() and not c.is_dir():
                shutil.rmtree(dst / c.name)
            elif (dst / c.name).exists() and c.is_dir():
                (dst / c.name).unlink()
            shutil.move(str(c), str(dst / c.name))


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
