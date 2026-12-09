"""Shared helpers for SDK and HTTP providers: tar based put/get, shell strings, error wrapping.

put/get move one tar.gz through the provider's file API (or its exec channel) and unpack it with one shell
command, so a file or a whole directory goes in one round trip. Paths follow the SPEC rules:
put local=/a/dir remote=/work/x -> /work/x holds dir's contents; a file lands at remote, parents made.
"""

from __future__ import annotations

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


def pack(local: str, skip: list | None = None) -> tuple[bytes, bool]:
    """local as one tar.gz: a folder's contents (minus skip paths) or one file. Returns (data, is_dir)."""
    p = Path(local)
    if not p.exists():
        raise ProviderError(f"no such local path: {local}", "bad_request")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        if p.is_dir():
            for c in sorted(p.iterdir()):
                t.add(str(c), arcname=c.name, filter=lambda ti: None if _skipped(ti.name, skip) else ti)
        else:
            t.add(str(p), arcname=p.name)
    return buf.getvalue(), p.is_dir()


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


def unpack_local(data: bytes, local: str, is_dir: bool, name: str) -> None:
    dst = Path(local)
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
        try:
            t.extractall(tmp, filter="data")
        except TypeError:  # Python < 3.10.12 has no filter argument
            check_members(t)
            t.extractall(tmp)  # noqa: S202
        if is_dir:
            dst.mkdir(parents=True, exist_ok=True)
            _merge(Path(tmp), dst)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(Path(tmp) / name, dst)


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
        os.replace(c, d)


def write_file(data: bytes, local: str) -> None:
    dst = Path(local)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)


def tmp_name(ext: str = ".tgz") -> str:
    return f"/tmp/allbox-{os.urandom(6).hex()}{ext}"
