"""Shared helpers for SDK and HTTP providers: tar based put/get, shell strings, error wrapping.

put/get move one tar.gz through the provider's file API (or its exec channel) and unpack it with one shell
command, so a file or a whole directory goes in one round trip. Paths follow the SPEC rules:
put local=/a/dir remote=/work/x -> /work/x holds dir's contents; a file lands at remote, parents made.
"""

from __future__ import annotations

import errno
import hashlib
import io
import os
import posixpath
import re
import shlex
import shutil
import tarfile
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import keys
from ..contract import CAP, OutputFn, ProviderError, classify

# Shell that makes /work and hands it to the user exec runs as (run once at create).
MKWORK = (
    'if [ -d /work ] && [ -w /work ]; then :; elif [ "$(id -u)" = 0 ]; then mkdir -p /work; '
    'else sudo -n mkdir -p /work && sudo -n chown "$(id -u):$(id -g)" /work; fi'
)

TRANSFER_OPS = ("put", "get")


def labels_of(req: dict) -> dict[str, str]:
    return {str(k): str(v) for k, v in (req.get("labels") or {}).items()}


def create_labels(req: dict) -> dict[str, str]:
    """A create's labels plus a fresh allbox-ref when it has none (a plug-in caller such as nimrod sends none), so
    a create that fails after the box was made (a wait that ran out) still finds that box by its ref and deletes it."""
    from ..guard import REF_LABEL

    labels = labels_of(req)
    if not labels.get(REF_LABEL):
        labels[REF_LABEL] = os.urandom(6).hex()
    return labels


def matches(have: dict | None, want: dict[str, str]) -> bool:
    have = have or {}
    return all(str(have.get(k)) == v for k, v in want.items())


ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def shell_cmd(cmd: str, cwd: str | None = None, env: dict | None = None) -> str:
    """One sh string with env and cwd applied (for providers whose exec lacks them). Env names are checked."""
    pre = ""
    for k, v in (env or {}).items():
        if not ENV_NAME.match(str(k)):
            raise ProviderError(f"bad env name {k!r}", "bad_request")
        pre += f"export {k}={shlex.quote(str(v))}; "
    if cwd:
        pre += f"cd {shlex.quote(cwd)} && "
    return pre + cmd


def wrap(op: str, e: BaseException, name: str) -> ProviderError:
    """Any SDK or HTTP error as a ProviderError: scrubbed text, kind from classify(), outage in put/get = transfer."""
    if isinstance(e, ProviderError):
        out = ProviderError(keys.scrub(str(e)), e.kind)
        if getattr(e, "box_id", None):  # a failed create whose box is still there (see _safe.orphan)
            out.box_id = e.box_id
        return out
    kind = classify(e)
    if kind == "outage" and op in TRANSFER_OPS:
        kind = "transfer"
    text = str(e).strip().splitlines()[0][:500] if str(e).strip() else ""
    return ProviderError(keys.scrub(f"{name} {op}: {type(e).__name__}: {text}"), kind)


def retry(fn: Callable[[], Any], waits=(2, 6), sleep: Callable[[float], None] = time.sleep) -> Any:
    """fn() again after each wait while it fails with an outage-kind error; any other error, or the last try's, raises."""
    for i in range(len(waits) + 1):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            if i == len(waits) or classify(e) != "outage":
                raise
            sleep(waits[i])
    return None


class Collector:
    """Keeps the tail of stdout/stderr (CAP each) and forwards chunks to on_output."""

    def __init__(self, on_output: OutputFn | None = None):
        self.on_output = on_output
        self.bufs = {"stdout": [], "stderr": []}
        self.sizes = {"stdout": 0, "stderr": 0}

    def add(self, stream: str, data: Any) -> None:
        if isinstance(data, bytes):
            data = data.decode("utf-8", "replace")
        data = str(data or "")
        if not data:
            return
        self.bufs[stream].append(data)
        self.sizes[stream] += len(data)
        if self.sizes[stream] > 2 * CAP:
            joined = "".join(self.bufs[stream])[-CAP:]
            self.bufs[stream] = [joined]
            self.sizes[stream] = len(joined)
        if self.on_output:
            self.on_output(stream, data)

    def text(self, stream: str) -> str:
        s = "".join(self.bufs[stream])
        return s[-CAP:] if len(s) > CAP else s


# ---------------------------------------------------------------- tar put/get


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
    """local as one tar.gz: a folder's contents (minus skip paths) or one file. Returns (data, is_dir).

    never (options.put_never): folder paths left out at any depth of a folder put; a put of a path inside one
    is refused. cache + keep (a folder put's "cache" and "cache_keep" fields): the tarball is kept in the cache
    folder named by pack_digest and reused for a put of the same bytes; the newest keep stay. A cache that
    cannot be read or written is skipped."""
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


def pack_req(req: dict, config: dict | None = None) -> tuple[bytes, bool]:
    """pack() for a put request: its skip, cache and cache_keep fields, and the provider's options.put_never."""
    return pack(
        str(req["local"]),
        req.get("skip"),
        req.get("cache"),
        int(req.get("cache_keep") or 0),
        (config or {}).get("put_never"),
    )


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


# ---------------------------------------------------------------- create from a prebuilt image, snapshot names


def prebuilt_ref(config: dict, req: dict) -> str:
    """The provider's own image for the create request's `prebuilt` name, from options.prebuilt (name -> ref):
    "" when the request names none, starts from a snapshot or a registry image, or the name is not mapped (then
    the box is the plain base: a prebuilt image is only a cache)."""
    name = str((req or {}).get("prebuilt") or "")
    if not name or req.get("from") or req.get("image"):
        return ""
    ref = (config.get("prebuilt") or {}).get(name, "")
    return ref.strip() if isinstance(ref, str) else ""


SNAP_PREFIX = "allbox-snap-"
_SNAP = re.compile(r"^([a-z0-9]{8})-([a-z0-9]{8})-([0-9a-f]{8})-([0-9a-f]{8})$")


def _id8(v) -> str:
    """The first 8 of a label value's [a-z0-9] characters, padded with 0 (fits every provider's name rules)."""
    return (re.sub(r"[^a-z0-9]", "", str(v or "").lower()) + "00000000")[:8]


def snap_name(labels: dict | None, tail: str | None, now: float | None = None, prefix: str = SNAP_PREFIX) -> str:
    """A snapshot name that carries its labels, for providers with no labels on snapshots:
    PREFIX + install8-folder8-<created, unix seconds hex>-tail. tail is the request's 8 hex (the core logs it
    before the call, so a save made after a failed request is still known), else random."""
    lab = labels or {}
    tail = str(tail or "")
    if not re.fullmatch(r"[0-9a-f]{8}", tail):
        tail = os.urandom(4).hex()
    ts = int(time.time() if now is None else now)
    return f"{prefix}{_id8(lab.get('install'))}-{_id8(lab.get('folder'))}-{ts:08x}-{tail}"


def snap_labels(name: str, prefix: str = SNAP_PREFIX) -> tuple[dict[str, str], str]:
    """(labels {install, folder, tail}, created RFC3339) a snap_name carries; ({}, "") for any other name.
    A namespaced id (team/name:tag) is read by its name part."""
    base = str(name or "").rsplit("/", 1)[-1].split(":", 1)[0]
    if not base.startswith(prefix):
        return {}, ""
    m = _SNAP.match(base[len(prefix) :])
    if not m:
        return {}, ""
    created = datetime.fromtimestamp(int(m.group(3), 16), timezone.utc).isoformat(timespec="seconds")
    return {"install": m.group(1), "folder": m.group(2), "tail": m.group(4)}, created


def unpack_remote_cmd(tgz: str, remote: str, is_dir: bool, name: str) -> str:
    q, t = shlex.quote(remote), shlex.quote(tgz)
    if is_dir:
        return f"set -e; mkdir -p {q}; tar --no-same-owner -xzf {t} -C {q}; rm -f {t}"
    d = shlex.quote(posixpath.dirname(remote) or "/")
    return (
        f'set -e; x=$(mktemp -d); tar --no-same-owner -xzf {t} -C "$x"; mkdir -p {d}; '
        f'mv "$x"/{shlex.quote(name)} {q}; rm -rf "$x" {t}'
    )


def pack_remote_cmd(remote: str, tgz: str) -> str:
    """Shell that tars remote into tgz and prints DIR or FILE last. Exit 3 when remote does not exist."""
    q = shlex.quote(remote.rstrip("/") or "/")
    base = remote.rstrip("/") or "/"
    return (
        f"set -e; test -e {q} || exit 3; "
        f"if [ -d {q} ]; then tar -czf {shlex.quote(tgz)} -C {q} .; "
        f"else tar -czf {shlex.quote(tgz)} -C {shlex.quote(posixpath.dirname(base) or '/')} "
        f"{shlex.quote(posixpath.basename(base))}; fi; "
        f"if [ -d {q} ]; then echo DIR; else echo FILE; fi"
    )


def unpack_local(data: bytes | str | Path, local: str, is_dir: bool, name: str) -> None:
    """Unpack a tar.gz (bytes, or a path to the file) to local: a folder merges in, a file lands at local (inside
    it when local is a folder already)."""
    dst = Path(local)
    src = {"fileobj": io.BytesIO(data)} if isinstance(data, bytes) else {"name": str(data)}
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(mode="r:gz", **src) as t:
        try:
            t.extractall(tmp, filter="data")
        except TypeError:  # Python < 3.10.12 has no filter argument
            check_members(t)
            t.extractall(tmp)  # noqa: S202
        if is_dir:
            dst.mkdir(parents=True, exist_ok=True)
            _merge(Path(tmp), dst)
        else:
            if dst.is_dir() and not dst.is_symlink():
                dst = dst / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            _move(Path(tmp) / name, dst)


def _move(src: Path, dst: Path) -> None:
    """os.replace, or a copy when the temp folder is on another disk than dst."""
    try:
        os.replace(src, dst)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        shutil.move(str(src), str(dst))


def check_members(t: tarfile.TarFile) -> None:
    """The safe-extract rules for Pythons without tarfile filters: plain files and folders only, no escapes."""
    for m in t.getmembers():
        if m.name.startswith("/") or ".." in m.name.split("/"):
            raise ProviderError(f"unsafe path in archive: {m.name}", "transfer")
        if m.issym() or m.islnk() or not (m.isfile() or m.isdir()):
            raise ProviderError(f"link or special file in archive refused: {m.name}", "transfer")


def _merge(src: Path, dst: Path) -> None:
    for c in src.iterdir():
        d = dst / c.name
        if c.is_dir() and d.is_dir() and not d.is_symlink():
            _merge(c, d)
            continue
        if d.is_symlink():
            d.unlink()  # replace the link itself, never write through it
        elif c.is_dir() != d.is_dir() and d.exists():
            shutil.rmtree(d) if d.is_dir() else d.unlink()
        _move(c, d)


def write_file(data: bytes, local: str) -> None:
    dst = Path(local)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)


def tmp_name(ext: str = ".tgz") -> str:
    return f"/tmp/allbox-{os.urandom(6).hex()}{ext}"
