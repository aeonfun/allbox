"""allbox sync: a one-way folder sync that moves only changed files, on every provider.

Built on the ops every provider has (exec, put, get), no new provider op. An endpoint is a local path or
BOX:/abs/path; at least one side is a box. Box to box goes through a local temp folder.

One pass:
1. List both sides: path, kind (file or symlink), mode and sha256 (a symlink's target stands in for the hash).
   A box side is listed by one exec (python3, else POSIX sh with sha256sum / shasum / openssl).
   A local source honors .gitignore (git ls-files when inside a repo, else a small matcher); .git is always left out.
2. Plan: add (only in the source), update (content or mode differs), delete (only in the destination, with
   --delete, never an ignored or skipped path), replace (a file where a folder must go, or the other way).
3. Move: the changed files go as one tar through the existing put (to a box) or get (from a box) into a staging
   folder in the box's $HOME, then one exec (or local code) puts them in place, sets modes and deletes.

Refused: two local endpoints, a filesystem root, overlapping folders on the same box, a symlink in the source
that points outside it (or is absolute), paths with a tab or newline. Empty folders are not synced.
"""

from __future__ import annotations

import errno
import hashlib
import os
import posixpath
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .contract import ProviderError
from .guard import Refused

STAGE = ".allbox-sync-"
POLL_S = 2.0
LIST_INLINE_MAX = 900_000  # a box listing bigger than this comes back by get, not exec stdout (capped at 1 MiB)
SHELL_ENV = "ALLBOX_SYNC_SHELL"  # set in the listing exec to force the POSIX sh lister (tests)


class SyncError(ProviderError):
    pass


@dataclass(frozen=True)
class Entry:
    kind: str  # "f" file, "l" symlink
    mode: int  # permission bits (0 for a symlink)
    size: int
    digest: str  # sha256 hex, or the link target


@dataclass
class Endpoint:
    box: str  # "" = local
    path: str

    def __str__(self) -> str:
        return f"{self.box}:{self.path}" if self.box else self.path


@dataclass
class Plan:
    add: list[str] = field(default_factory=list)
    update: list[str] = field(default_factory=list)
    chmod: list[str] = field(default_factory=list)  # same bytes, mode only
    delete: list[str] = field(default_factory=list)
    replace: list[str] = field(default_factory=list)  # removed first so a file or folder can take the path
    bytes: int = 0

    def moved(self) -> list[str]:
        return self.add + self.update

    def empty(self) -> bool:
        return not (self.add or self.update or self.chmod or self.delete or self.replace)


# ---------------------------------------------------------------- endpoints


def parse_endpoint(s: str) -> Endpoint:
    """BOX:/abs/path is a box side; anything else is a local path (a part before ':' with a '/' is local)."""
    s = str(s or "").strip()
    if not s:
        raise Refused("empty sync endpoint")
    box, sep, path = s.partition(":")
    if sep and box and "/" not in box and "\\" not in box and not (len(box) == 1 and os.name == "nt"):
        if not path.startswith("/"):
            raise Refused(f"{s}: a box path must be absolute (BOX:/work/dir)")
        return Endpoint(box, _norm_remote(path))
    return Endpoint("", os.path.abspath(os.path.expanduser(s)))


def _norm_remote(path: str) -> str:
    p = posixpath.normpath(path)
    return "/" + p.lstrip("/")


def _is_root(ep: Endpoint) -> bool:
    if ep.box:
        return ep.path == "/"
    p = os.path.realpath(ep.path)
    return os.path.dirname(p) == p


def _inside(a: str, b: str) -> bool:
    """a is b or under it (posix paths, normalized)."""
    return a == b or a.startswith(b.rstrip("/") + "/")


def check_endpoints(client, src: Endpoint, dst: Endpoint, delete: bool) -> None:
    if not src.box and not dst.box:
        raise Refused("sync needs a box on at least one side (BOX:/abs/path); two local folders: use rsync")
    for ep in (src, dst):
        if _is_root(ep):
            raise Refused(f"{ep}: refusing to sync a filesystem root")
    if not dst.box and delete and os.path.realpath(dst.path) == os.path.realpath(os.path.expanduser("~")):
        raise Refused(f"{dst}: refusing --delete into your home folder")
    if src.box and dst.box:
        a, b = client.resolve(src.box), client.resolve(dst.box)
        if a["key"] == b["key"] and (_inside(src.path, dst.path) or _inside(dst.path, src.path)):
            raise Refused(f"{src} and {dst} overlap on the same box")
    if not src.box and not os.path.isdir(src.path):
        raise Refused(f"{src}: not a local folder")
    if not dst.box and os.path.lexists(dst.path) and not os.path.isdir(dst.path):
        raise Refused(f"{dst}: exists and is not a folder")


def _check_rel(rel: str, where: str) -> str:
    if "\n" in rel or "\t" in rel:
        raise SyncError(f"{where}: a path with a tab or newline is not supported: {rel!r}", "bad_request")
    parts = rel.split("/")
    if not rel or rel.startswith("/") or any(p in ("", ".", "..") for p in parts):
        raise SyncError(f"{where}: bad path in listing: {rel!r}", "bad_request")
    return rel


def _skipped(rel: str, skip: list[str]) -> bool:
    if ".git" in rel.split("/") or any(p.startswith(STAGE) for p in rel.split("/")):
        return True
    return any(rel == s or rel.startswith(s + "/") for s in skip)


def _clean_skip(skip: list[str] | None) -> list[str]:
    out = []
    for s in skip or []:
        s = posixpath.normpath(str(s).replace(os.sep, "/").strip().strip("/"))
        if s and s not in (".", "..") and not s.startswith("../"):
            out.append(s)
    return out


def escaping_links(entries: dict[str, Entry]) -> list[str]:
    """Symlinks whose target is absolute or leads outside the synced folder."""
    bad = []
    for rel, e in entries.items():
        if e.kind != "l":
            continue
        t = e.digest
        if t.startswith("/") or not t:
            bad.append(f"{rel} -> {t}")
            continue
        n = posixpath.normpath(posixpath.join(posixpath.dirname(rel), t))
        if n == ".." or n.startswith("../"):
            bad.append(f"{rel} -> {t}")
    return bad


# ---------------------------------------------------------------- gitignore


def _glob_re(pat: str) -> str:
    out, i = "", 0
    while i < len(pat):
        c = pat[i]
        if pat.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pat.startswith("/**", i) and i + 3 == len(pat):
            out += "/.*"
            i += 3
        elif pat.startswith("**", i):
            out += ".*"
            i += 2
        elif c == "*":
            out += "[^/]*"
            i += 1
        elif c == "?":
            out += "[^/]"
            i += 1
        elif c == "[":
            j = pat.find("]", i + 2)
            if j < 0:
                out += re.escape(c)
                i += 1
            else:
                body = pat[i + 1 : j].replace("\\", "\\\\")
                if body.startswith("!"):
                    body = "^" + body[1:]
                out += f"[{body}]"
                i = j + 1
        elif c == "\\" and i + 1 < len(pat):
            out += re.escape(pat[i + 1])
            i += 2
        else:
            out += re.escape(c)
            i += 1
    return out


class Ignore:
    """A small .gitignore matcher: comments, !negation, trailing / (folders only), anchored paths, *, ?, **, [].
    Rules from deeper .gitignore files come later, so they win; a path under an ignored folder is ignored."""

    def __init__(self) -> None:
        self.rules: list[tuple[str, re.Pattern, bool, bool, bool]] = []  # base, regex, negate, dir_only, anchored

    def load(self, base: str, text: str) -> None:
        for raw in text.splitlines():
            line = raw.rstrip()
            if line.endswith("\\") and raw.endswith(" "):
                line += " "
            if not line or line.startswith("#"):
                continue
            neg = line.startswith("!")
            if neg:
                line = line[1:]
            elif line.startswith("\\"):
                line = line[1:]
            dir_only = line.endswith("/")
            line = line.rstrip("/")
            if not line:
                continue
            anchored = "/" in line
            line = line.lstrip("/")
            try:
                rx = re.compile(_glob_re(line) + r"\Z", re.S)
            except re.error:
                continue
            self.rules.append((base, rx, neg, dir_only, anchored))

    def match(self, rel: str, is_dir: bool) -> bool:
        hit = False
        for base, rx, neg, dir_only, anchored in self.rules:
            if base and not rel.startswith(base + "/"):
                continue
            sub = rel[len(base) + 1 :] if base else rel
            if dir_only and not is_dir:
                continue
            if rx.match(sub if anchored else sub.rsplit("/", 1)[-1]):
                hit = not neg
        return hit

    def ignored(self, rel: str) -> bool:
        parts = rel.split("/")
        for i in range(1, len(parts)):
            if self.match("/".join(parts[:i]), True):
                return True
        return self.match(rel, False)


def _git(root: str, *args: str, data: bytes | None = None) -> subprocess.CompletedProcess | None:
    if not shutil.which("git"):
        return None
    try:
        return subprocess.run(["git", "-C", root, *args], input=data, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None


def in_git(root: str) -> bool:
    p = _git(root, "rev-parse", "--is-inside-work-tree")
    return bool(p and p.returncode == 0 and p.stdout.strip() == b"true")


# ---------------------------------------------------------------- local side


class LocalTree:
    def __init__(self, root: str, gitignore: bool, skip: list[str], cache: dict | None = None):
        self.root = root
        self.gitignore = gitignore
        self.skip = skip
        self.git = gitignore and os.path.isdir(root) and in_git(root)
        self.cache = cache if cache is not None else {}  # rel -> (size, mtime_ns, ino, mode, sha)
        self._ign: Ignore | None = None

    def _matcher(self) -> Ignore:
        """Every .gitignore under root (folders it ignores are not walked), for trees outside git."""
        if self._ign is None:
            self._ign = Ignore()
            self._walk(self._ign, collect=False)
        return self._ign

    def _walk(self, ign: Ignore | None, collect: bool = True) -> list[str]:
        out = []
        for d, ds, fs in os.walk(self.root):
            rel_d = os.path.relpath(d, self.root).replace(os.sep, "/")
            rel_d = "" if rel_d == "." else rel_d
            if ign is not None and ".gitignore" in fs:
                try:
                    with open(os.path.join(d, ".gitignore"), encoding="utf-8", errors="replace") as f:
                        ign.load(rel_d, f.read())
                except OSError:
                    pass
            keep = []
            for n in sorted(ds):
                r = f"{rel_d}/{n}" if rel_d else n
                if _skipped(r, self.skip) or (ign is not None and ign.match(r, True)):
                    continue
                if os.path.islink(os.path.join(d, n)):
                    fs.append(n)  # a symlink to a folder is synced as a link
                else:
                    keep.append(n)
            ds[:] = keep
            if not collect:
                continue
            for n in fs:
                r = f"{rel_d}/{n}" if rel_d else n
                if _skipped(r, self.skip) or (ign is not None and ign.match(r, False)):
                    continue
                out.append(r)
        return out

    def _git_files(self, root: str, prefix: str) -> list[str]:
        p = _git(root, "ls-files", "-z", "--others", "--cached", "--exclude-standard")
        if p is None or p.returncode != 0:
            raise SyncError(f"git ls-files in {root} failed: {(p.stderr if p else b'').decode()[-300:]}", "other")
        out = []
        for raw in sorted(set(p.stdout.split(b"\0"))):
            if not raw:
                continue
            rel = os.fsdecode(raw)
            full = os.path.join(root, rel)
            r = f"{prefix}/{rel}" if prefix else rel
            if _skipped(r, self.skip) or not os.path.lexists(full):
                continue
            if os.path.isdir(full) and not os.path.islink(full):
                if os.path.exists(os.path.join(full, ".git")):  # a submodule: its own files
                    out += self._git_files(full, r)
                continue
            out.append(r)
        return out

    def files(self, honor_ignore: bool) -> list[str]:
        if honor_ignore and self.gitignore:
            if self.git:
                return self._git_files(self.root, "")
            return self._walk(self._matcher())
        return self._walk(None)

    def ignored(self, rels: list[str]) -> set[str]:
        """Which of rels (paths that may not exist here) this tree's .gitignore rules leave out."""
        if not self.gitignore or not rels:
            return set()
        if self.git:
            p = _git(self.root, "check-ignore", "--stdin", "-z", data=b"\0".join(os.fsencode(r) for r in rels) + b"\0")
            if p is None:
                return set()
            return {os.fsdecode(x) for x in p.stdout.split(b"\0") if x}
        ign = self._matcher()
        return {r for r in rels if ign.ignored(r)}

    def entries(self, honor_ignore: bool) -> dict[str, Entry]:
        out = {}
        for rel in self.files(honor_ignore):
            _check_rel(rel, self.root)
            full = os.path.join(self.root, rel)
            try:
                st = os.lstat(full)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode):
                out[rel] = Entry("l", 0, 0, os.readlink(full))
            elif stat.S_ISREG(st.st_mode):
                mode = st.st_mode & 0o777
                c = self.cache.get(rel)
                if c and c[:4] == (st.st_size, st.st_mtime_ns, st.st_ino, mode):
                    digest = c[4]
                else:
                    digest = _sha256(full)
                    self.cache[rel] = (st.st_size, st.st_mtime_ns, st.st_ino, mode, digest)
                out[rel] = Entry("f", mode, st.st_size, digest)
        return out


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _copy_out(root: str, rels: list[str], dst: str) -> None:
    """The source files (symlinks as links, modes kept) into dst, same relative paths."""
    for rel in rels:
        s, d = os.path.join(root, rel), os.path.join(dst, rel)
        os.makedirs(os.path.dirname(d), exist_ok=True)
        if os.path.islink(s):
            os.symlink(os.readlink(s), d)
        else:
            shutil.copy2(s, d)


def _remove_local(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.unlink(path)


def _apply_local(root: str, plan: Plan, staged: str, src: dict[str, Entry]) -> None:
    real_root = os.path.realpath(root)

    def target(rel: str) -> str:
        p = os.path.join(root, rel)
        parent = os.path.realpath(os.path.dirname(p))
        if parent != real_root and not parent.startswith(real_root + os.sep):
            raise SyncError(f"{rel}: its folder leads outside {root} (a symlink in the way)", "bad_request")
        return p

    os.makedirs(root, exist_ok=True)
    for rel in plan.replace + plan.delete:
        _remove_local(target(rel))
    for d in _parents_deepest_first(plan.delete):
        try:
            os.rmdir(os.path.join(root, d))
        except OSError:
            pass
    for rel in plan.moved():
        d = target(rel)
        if os.path.lexists(d):
            _remove_local(d)
        os.makedirs(os.path.dirname(d), exist_ok=True)
        s = os.path.join(staged, rel)
        try:
            os.replace(s, d)
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
            shutil.move(s, d)
    for rel in plan.moved() + plan.chmod:
        if src[rel].kind == "f":
            os.chmod(target(rel), src[rel].mode)


def _parents_deepest_first(rels: list[str]) -> list[str]:
    seen = set()
    for r in rels:
        p = posixpath.dirname(r)
        while p:
            seen.add(p)
            p = posixpath.dirname(p)
    return sorted(seen, key=lambda x: (-x.count("/"), x))


# ---------------------------------------------------------------- box side

_PY_LIST = r"""
import hashlib, os, stat, sys
r = sys.argv[1]
o = open(1, "w", encoding="utf-8", errors="surrogateescape", closefd=False)
for d, ds, fs in os.walk(r):
    rel = os.path.relpath(d, r)
    keep = []
    for n in ds:
        if n == ".git" or n.startswith(".allbox-sync-"):
            continue
        if os.path.islink(os.path.join(d, n)):
            fs.append(n)
        else:
            keep.append(n)
    ds[:] = keep
    for n in fs:
        if n == ".git" or n.startswith(".allbox-sync-"):
            continue
        p = os.path.join(d, n)
        q = n if rel == "." else rel + "/" + n
        st = os.lstat(p)
        if stat.S_ISLNK(st.st_mode):
            o.write("l\t0\t0\t" + os.readlink(p) + "\t" + q + "\n")
        elif stat.S_ISREG(st.st_mode):
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for b in iter(lambda: f.read(1 << 20), b""):
                    h.update(b)
            o.write("f\t%o\t%d\t%s\t%s\n" % (st.st_mode & 0o777, st.st_size, h.hexdigest(), q))
o.flush()
"""

_SH_ONE = (
    'for f; do q=${f#./}; if [ -L "$f" ]; then printf "l\\t0\\t0\\t%s\\t%s\\n" "$(readlink "$f")" "$q"; '
    'else printf "f\\t%s\\t%s\\t%s\\t%s\\n" "$($SM "$f")" "$(wc -c < "$f" | tr -d " ")" '
    '"$($H < "$f" | cut -d" " -f1)" "$q"; fi; done'
)


def list_cmd(root: str, tag: str) -> str:
    """One exec: a HOME= line, then LIST + the listing, BIG (the listing is in $HOME/.allbox-sync-TAG.list, too big
    for stdout), NOROOT or NOTDIR."""
    r = shlex.quote(root)
    sh_list = (
        "cd " + r + " || exit 5; "
        'if command -v sha256sum >/dev/null 2>&1; then H="sha256sum"; '
        'elif command -v shasum >/dev/null 2>&1; then H="shasum -a 256"; '
        'elif command -v openssl >/dev/null 2>&1; then H="openssl dgst -sha256 -r"; '
        'else echo "allbox sync: the box has no python3, sha256sum, shasum or openssl to hash files" >&2; exit 6; fi; '
        'if stat -c %a . >/dev/null 2>&1; then SM="stat -c %a"; elif stat -f %Lp . >/dev/null 2>&1; '
        'then SM="stat -f %Lp"; else echo "allbox sync: no python3 and no stat on the box" >&2; exit 6; fi; '
        "export H SM; "
        "find . \\( -name .git -o -name '.allbox-sync-*' \\) -prune -o \\( -type f -o -type l \\) "
        "-exec sh -c " + shlex.quote(_SH_ONE) + " sh {} +"
    )
    return (
        'AH="${HOME:-/tmp}"; [ "$AH" = / ] && AH=/tmp; '
        f'L="$AH/{STAGE}{tag}.list"; echo "HOME=$AH"; '
        f"if [ ! -e {r} ]; then echo NOROOT; exit 0; fi; "
        f"if [ ! -d {r} ]; then echo NOTDIR; exit 0; fi; "
        'mkdir -p "$AH" || exit 5; '
        f'if [ -z "${SHELL_ENV}" ] && command -v python3 >/dev/null 2>&1; then '
        f'python3 -c {shlex.quote(_PY_LIST)} {r} > "$L" || exit 5; '
        f'else ( {sh_list} ) > "$L" || exit 5; fi; '
        'n=$(wc -c < "$L" | tr -d " "); '
        f'if [ "$n" -le {LIST_INLINE_MAX} ]; then echo LIST; cat "$L"; rm -f "$L"; else echo BIG; fi'
    )


def parse_listing(text: str, where: str) -> dict[str, Entry]:
    out = {}
    for line in text.splitlines():
        if not line:
            continue
        parts = line.split("\t", 4)
        if len(parts) != 5 or parts[0] not in ("f", "l"):
            raise SyncError(f"{where}: bad listing line {line[:200]!r}", "other")
        kind, mode, size, digest, rel = parts
        rel = _check_rel(rel[2:] if rel.startswith("./") else rel, where)
        out[rel] = Entry(kind, int(mode, 8) & 0o777 if kind == "f" else 0, int(size or 0), digest)
    return out


class BoxTree:
    def __init__(self, client, ep: Endpoint, skip: list[str], env: dict | None = None):
        self.c = client
        self.box = ep.box
        self.root = ep.path
        self.skip = skip
        self.env = env or {}
        self.home = "/tmp"
        self.exists = False

    def stage(self) -> str:
        return posixpath.join(self.home, STAGE + os.urandom(6).hex())

    def _exec(self, cmd: str, what: str, timeout: float = 1800) -> str:
        out = self.c.exec(self.box, cmd, env=self.env, timeout_s=timeout)
        if out["exit"] != 0:
            raise SyncError(f"{self.box}: {what} failed (exit {out['exit']}): {out['stderr'][-400:]}", "other")
        return out["stdout"]

    def entries(self) -> dict[str, Entry]:
        tag = os.urandom(6).hex()
        out = self.c.exec(self.box, list_cmd(self.root, tag), env=self.env, timeout_s=1800)
        text = out["stdout"]
        head, _, rest = text.partition("\n")
        if head.startswith("HOME="):
            h = head[5:].strip()
            self.home = h if h.startswith("/") and h != "/" else "/tmp"
        else:
            rest = text
        if out["exit"] != 0:
            raise SyncError(
                f"{self.box}: listing {self.root} failed (exit {out['exit']}): {out['stderr'][-400:]}", "other"
            )
        mark, _, body = rest.partition("\n")
        mark = mark.strip()
        if mark == "NOROOT":
            self.exists = False
            return {}
        if mark == "NOTDIR":
            raise Refused(f"{self.box}:{self.root} exists and is not a folder")
        self.exists = True
        if mark == "BIG":
            lst = posixpath.join(self.home, STAGE + tag + ".list")
            with tempfile.TemporaryDirectory() as tmp:
                local = os.path.join(tmp, "list")
                self.c.get(self.box, lst, local)
                with open(local, encoding="utf-8", errors="surrogateescape") as f:
                    body = f.read()
            self._exec(f"rm -f {shlex.quote(lst)}", "removing the listing file", 120)
        elif mark != "LIST":
            raise SyncError(f"{self.box}: unexpected listing answer {mark[:100]!r}", "other")
        ents = parse_listing(body, f"{self.box}:{self.root}")
        return {r: e for r, e in ents.items() if not _skipped(r, self.skip)}

    def export(self, rels: list[str], dst: str) -> None:
        """The box's rels into local folder dst: a list file goes up by put, one tar exec, get, cleanup."""
        stage = self.stage()
        with tempfile.TemporaryDirectory() as tmp:
            up = os.path.join(tmp, "up")
            os.makedirs(up)
            with open(os.path.join(up, "list"), "w", encoding="utf-8", errors="surrogateescape") as f:
                f.write("".join("./" + r + "\n" for r in rels))
            self.c.put(self.box, up, stage)
        s = shlex.quote(stage)
        try:
            self._exec(
                f"set -e; mkdir -p {s}/files; cd {shlex.quote(self.root)}; "
                f"tar -cf - -T {s}/list | (cd {s}/files && tar -xf -)",
                "packing the changed files",
            )
            self.c.get(self.box, stage + "/files", dst)
        finally:
            self._cleanup(stage)

    def apply(self, plan: Plan, staged: str | None, src: dict[str, Entry]) -> None:
        """One put (changed files + a script) into a staging folder, one exec that puts them in place."""
        stage = self.stage()
        lines = [
            "set -e",
            'R="$1"; S="$2"',
            'mkdir -p "$R"',
            'cd "$R"',
        ]
        q = shlex.quote
        for rel in plan.replace + plan.delete:
            lines.append(f"rm -rf {q('./' + rel)}")
        for d in _parents_deepest_first(plan.delete):
            lines.append(f"rmdir {q('./' + d)} 2>/dev/null || true")
        for rel in plan.update:
            lines.append(f"rm -rf {q('./' + rel)}")
        if plan.moved():
            lines.append('(cd "$S/files" && tar -cf - .) | tar -xf -')
        for rel in plan.moved() + plan.chmod:
            if src[rel].kind == "f":
                lines.append(f"chmod {src[rel].mode:o} {q('./' + rel)}")
        lines.append('rm -rf "$S"')
        with tempfile.TemporaryDirectory() as tmp:
            up = os.path.join(tmp, "up")
            os.makedirs(up)
            if staged and plan.moved():
                shutil.move(staged, os.path.join(up, "files"))
            with open(os.path.join(up, "run.sh"), "w", encoding="utf-8", errors="surrogateescape") as f:
                f.write("\n".join(lines) + "\n")
            self.c.put(self.box, up, stage)
        try:
            self._exec(f"sh {q(stage + '/run.sh')} {q(self.root)} {q(stage)}", "putting files in place")
        except Exception:
            self._cleanup(stage)
            raise

    def _cleanup(self, stage: str) -> None:
        try:
            self.c.exec(self.box, f"rm -rf {shlex.quote(stage)}", timeout_s=120)
        except Exception:  # noqa: BLE001 - best effort; the box's TTL ends it anyway
            pass


# ---------------------------------------------------------------- plan and run


def make_plan(
    src: dict[str, Entry], dst: dict[str, Entry], delete: bool, keep: Callable[[list[str]], set[str]]
) -> Plan:
    """keep(paths) -> the subset of destination-only paths --delete must leave (ignored ones)."""
    p = Plan()
    for rel in sorted(src):
        s, d = src[rel], dst.get(rel)
        if d is None:
            p.add.append(rel)
        elif s.kind != d.kind or s.digest != d.digest:
            p.update.append(rel)
        elif s.kind == "f" and s.mode != d.mode:
            p.chmod.append(rel)
    moved = p.add + p.update
    dst_dirs: dict[str, list[str]] = {}
    for rel in dst:
        parts = rel.split("/")
        for i in range(1, len(parts)):
            dst_dirs.setdefault("/".join(parts[:i]), []).append(rel)
    replace = set()
    for rel in moved:
        parts = rel.split("/")
        for i in range(1, len(parts)):
            pre = "/".join(parts[:i])
            if pre in dst:  # a file (or link) in the destination where the source has a folder
                replace.add(pre)
        if rel in dst_dirs:  # a folder in the destination where the source has a file
            replace.add(rel)
    p.replace = sorted(replace)
    gone = set()
    for r in replace:
        gone.add(r)
        gone.update(dst_dirs.get(r, []))
    if delete:
        only = sorted(r for r in dst if r not in src and r not in gone)
        kept = keep(only) if only else set()
        p.delete = [r for r in only if r not in kept]
    p.update = [r for r in p.update if r not in replace]
    p.bytes = sum(src[r].size for r in p.moved() if src[r].kind == "f")
    return p


class Syncer:
    """One sync job; pass() runs one pass. Keeps the local hash cache across passes (for --watch)."""

    def __init__(
        self,
        client,
        src: str,
        dst: str,
        delete: bool = False,
        skip: list[str] | None = None,
        gitignore: bool = True,
        env: dict | None = None,
    ):
        self.c = client
        self.src, self.dst = parse_endpoint(src), parse_endpoint(dst)
        self.delete = delete
        self.skip = _clean_skip(skip)
        self.gitignore = gitignore
        self.env = env or {}
        self.cache: dict = {}
        check_endpoints(client, self.src, self.dst, delete)

    def _local(self, ep: Endpoint) -> LocalTree:
        return LocalTree(ep.path, self.gitignore, self.skip, self.cache if ep is self.src else None)

    def local_state(self) -> dict[str, Entry] | None:
        """The local source listing (cheap with the hash cache), or None for a box source."""
        if self.src.box:
            return None
        return self._local(self.src).entries(honor_ignore=True)

    def run_pass(self, dry_run: bool = False) -> dict:
        t0 = time.monotonic()
        if self.src.box:
            src_tree: BoxTree | LocalTree = BoxTree(self.c, self.src, self.skip, self.env)
            src_ents = src_tree.entries()
            if not src_tree.exists:
                raise Refused(f"{self.src}: no such folder in the box")
        else:
            src_tree = self._local(self.src)
            src_ents = src_tree.entries(honor_ignore=True)
        bad = escaping_links(src_ents)
        if bad:
            raise Refused(
                "symlinks in the source point outside it (absolute or ../ past its top), skip them with --skip: "
                + "; ".join(bad[:10])
                + (f" (+{len(bad) - 10} more)" if len(bad) > 10 else "")
            )
        if self.dst.box:
            dst_tree: BoxTree | LocalTree = BoxTree(self.c, self.dst, self.skip, self.env)
            dst_ents = dst_tree.entries()
        else:
            dst_tree = self._local(self.dst)
            dst_ents = dst_tree.entries(honor_ignore=False) if os.path.isdir(self.dst.path) else {}

        def keep(paths: list[str]) -> set[str]:
            out: set[str] = set()
            for t in (src_tree, dst_tree):
                if isinstance(t, LocalTree):
                    out |= t.ignored(paths)
            return out

        plan = make_plan(src_ents, dst_ents, self.delete, keep)
        if not dry_run and not plan.empty():
            self._move(plan, src_tree, dst_tree, src_ents)
        out = {
            "src": str(self.src),
            "dst": str(self.dst),
            "dry_run": dry_run,
            "add": plan.add,
            "update": plan.update + plan.chmod,
            "delete": plan.delete,
            "replace": plan.replace,
            "counts": {
                "add": len(plan.add),
                "update": len(plan.update) + len(plan.chmod),
                "delete": len(plan.delete),
                "replace": len(plan.replace),
                "unchanged": len(src_ents) - len(plan.add) - len(plan.update) - len(plan.chmod),
            },
            "moved": 0 if dry_run else len(plan.moved()),
            "bytes": plan.bytes,
            "seconds": round(time.monotonic() - t0, 3),
        }
        return out

    def _move(self, plan: Plan, src_tree, dst_tree, src_ents: dict[str, Entry]) -> None:
        with tempfile.TemporaryDirectory(prefix="allbox-sync-") as tmp:
            staged = os.path.join(tmp, "files")
            os.makedirs(staged)
            rels = plan.moved()
            if rels:
                if isinstance(src_tree, BoxTree):
                    src_tree.export(rels, staged)
                else:
                    _copy_out(src_tree.root, rels, staged)
                missing = [r for r in rels if not os.path.lexists(os.path.join(staged, r))]
                if missing:
                    raise SyncError(f"files changed or went away during the sync: {', '.join(missing[:5])}", "transfer")
            if isinstance(dst_tree, BoxTree):
                dst_tree.apply(plan, staged, src_ents)
            else:
                _apply_local(dst_tree.root, plan, staged, src_ents)


def sync(
    client,
    src: str,
    dst: str,
    delete: bool = False,
    dry_run: bool = False,
    skip: list[str] | None = None,
    gitignore: bool = True,
) -> dict:
    return Syncer(client, src, dst, delete=delete, skip=skip, gitignore=gitignore).run_pass(dry_run=dry_run)


def watch(
    syncer: Syncer,
    on_pass: Callable[[dict], None],
    on_error: Callable[[BaseException], None] | None = None,
    poll_s: float = POLL_S,
    stop: threading.Event | None = None,
    sleep: Callable[[float], None] | None = None,
) -> int:
    """A pass, then every poll_s: a local source is re-listed (cheap) and a pass runs only when it changed; a box
    source gets a pass each time. One pass at a time. The first Ctrl-C lets the running pass finish, then stops;
    a second one stops at once. Transfer and outage errors are reported and retried next poll. Returns passes run."""
    stop = stop or threading.Event()
    old = None
    if threading.current_thread() is threading.main_thread():

        def on_int(signum, frame):
            if stop.is_set():
                raise KeyboardInterrupt
            stop.set()

        old = signal.signal(signal.SIGINT, on_int)
    passes, last = 0, None
    wait = sleep or (lambda s: stop.wait(s))
    try:
        while not stop.is_set():
            state = syncer.local_state()
            if passes == 0 or state is None or state != last:
                try:
                    on_pass(syncer.run_pass())
                    last = state
                except ProviderError as e:
                    if e.kind not in ("transfer", "outage", "rate") or on_error is None:
                        raise
                    on_error(e)
                passes += 1
            if stop.is_set():
                break
            wait(poll_s)
    finally:
        if old is not None:
            signal.signal(signal.SIGINT, old)
    return passes


__all__ = ["Syncer", "sync", "watch", "parse_endpoint", "Ignore", "make_plan", "Entry", "Plan", "SyncError"]
