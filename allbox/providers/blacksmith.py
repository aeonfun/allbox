"""Blacksmith Testboxes (a warm GitHub Actions job on a Blacksmith runner). CI only, not a general box.
See docs/providers/blacksmith.md.

Driven through the `blacksmith` CLI on your own login (`blacksmith auth login`; auth "cli", no key handled
here). Needs `blacksmith` and `git`. Options: repo (owner/name, required), workflow (a Testbox workflow on
that repo, default blacksmith-testbox.yml; template in docs/providers/blacksmith-testbox.yml), ref (main),
org (the repo's owner), job, max_label, workflows, size {cpu, mem_gib, disk_gib} (the runner label's size; it sets the caps, so a
bigger label raises them and config max can only lower them), arch (x64), wait (a command's wait for a fresh
box, 15m), cli.

Sizes per box: `testbox warmup` has no flag to pass workflow inputs (only --idle-timeout, --job, --ref,
--ssh-public-key; CLI v0.7.169, docs.blacksmith.sh/blacksmith-cli/testbox, 2026-12-16), so runs-on can not
be a dispatch input. Instead options.max_label (e.g. blacksmith-16vcpu-ubuntu-2404, -arm for arm64) turns on
one Testbox workflow per runner label: create takes the smallest label of that family up to max_label that
fits the asked vCPU, RAM and disk, and warms up that label's workflow (options.workflows = {label = file},
default blacksmith-testbox-<N>vcpu.yml, -arm added for arm64). With options.workflows alone, only its labels
are used. Caps follow the biggest label allowed; options.size and options.workflow are then not used.

- create = `testbox warmup <workflow> --ref R --idle-timeout MIN` (prints a tbx_ id), then a setup run that
  makes /work. exec = `testbox run --id ID SCRIPT`; get = `testbox download`; destroy = `testbox stop`;
  list = `testbox list`.
- Every CLI call runs in a fresh temp git repo (origin = repo, one empty commit on ref) holding only the
  files this call sends, so nothing else of this machine is ever synced. `testbox run` syncs that folder into
  the box's working directory: the script (no argv length limit) and, for put, the tar.gz. The script moves
  them out first and prints a marker on stdout and stderr; the CLI's own lines before it are cut.
- A Testbox has no labels: caps.labels is False and the allbox ledger is the owner record. This provider
  also keeps its own record (STATE/providers/blacksmith/boxes.json) and acts only on tbx_ ids; list shows
  others' running boxes on the workflow with no labels (read only).
- Life: native_ttl is False, so the host's reaper stops the box at its TTL (testbox stop). The warmup's idle
  timeout is a backstop that never runs past the TTL (life_s rounded down to minutes, at least 1); the
  workflow's timeout-minutes (120 in the template) is the hard end. network open only (an Actions runner).
- get with "file": true is `testbox download` (scp) of that one path alone (no box shell or tar); anything
  but a regular file fails. create ignores a "prebuilt" name (the workflow's runner image is the only image;
  a prebuilt image is a cache) and refuses "image" and "from". list {"snapshots": true} = [] (none here).
- exec env goes in its own file next to the script (both in a fresh 0700 dir in the box), sourced and removed
  before the command: no value is ever on a command line or in the CLI's argv.
- Price (www.blacksmith.sh/pricing, checked 2026-12-09): x64 $0.004 a minute per 2 vCPU = 0.12 per
  vCPU-hour; arm64 $0.0025 a minute per 2 vCPU = 0.075 per vCPU-hour.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import threading
import time

from .. import LABEL, keys
from ..contract import CAP, Capabilities, OutputFn, Price, Provider, ProviderError, cap_text, need_mode
from . import _remote as R
from . import _safe

BOX_ID = re.compile(r"\btbx_[A-Za-z0-9_-]+\b")
LIVE = {"queued", "pending", "starting", "in_progress", "ready", "running", "hydrating"}
DEFAULT_SIZE = {"cpu": 2, "mem_gib": 7, "disk_gib": 74}  # blacksmith-2vcpu-ubuntu-2404
RUNNER = re.compile(r"blacksmith-(2|4|8|16|32)vcpu-ubuntu-(\d{4})(-arm)?")
# Runner sizes, docs.blacksmith.sh/blacksmith-runners/overview (checked 2026-12-16): vCPU, RAM GB, disk GB,
# here in GiB rounded down like DEFAULT_SIZE (8 GB = 7 GiB, 80 GB = 74 GiB). Same for every Ubuntu version.
RUNNER_SIZES = {
    "x64": {2: (7, 74), 4: (14, 74), 8: (29, 149), 16: (59, 698), 32: (119, 1396)},
    "arm64": {2: (5, 69), 4: (11, 69), 8: (22, 149), 16: (44, 698), 32: (89, 1396)},
}


def label_size(label: str) -> tuple[str, dict]:
    """(arch, size) of a Blacksmith Ubuntu runner label; bad_request for any other label."""
    m = RUNNER.fullmatch(label)
    if not m:
        raise ProviderError(
            f"blacksmith: {label!r} is not a runner label like blacksmith-16vcpu-ubuntu-2404 (or -arm)", "bad_request"
        )
    arch, cpu = ("arm64" if m.group(3) else "x64"), int(m.group(1))
    mem, disk = RUNNER_SIZES[arch][cpu]
    return arch, {"cpu": cpu, "mem_gib": mem, "disk_gib": disk}


# Per vCPU-hour, www.blacksmith.sh/pricing (checked 2026-12-09): x64 $0.004/min and arm64 $0.0025/min per 2 vCPU.
VCPU_HOUR = {"x64": 0.12, "arm64": 0.075}
NO_PATH = 3  # get: exit code of the box script when the path is missing


def run_cli(argv: list[str], cwd: str | None, timeout: float) -> tuple[int, str, str]:
    env = {**os.environ, "BLACKSMITH_DISABLE_AUTO_UPDATE": "1"}
    try:
        p = subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False, errors="replace", env=env
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"blacksmith {' '.join(argv[1:3])} timed out after {timeout:g}s"
    except FileNotFoundError:
        return 127, "", f"the blacksmith CLI {argv[0]!r} is not on PATH (install it, then blacksmith auth login)"
    return p.returncode, p.stdout, p.stderr


def bs_kind(text: str) -> str:
    t = text.lower()
    if "not authenticated" in t or "auth login" in t or "401" in t or "unauthorized" in t:
        return "auth"
    if "not found" in t and "workflow" in t:
        return "image"
    if "spend limit" in t or "payment" in t:
        return "credit"
    if "rate limit" in t or "429" in t:
        return "rate"
    if "timed out" in t or " 502" in t or " 503" in t or "unavailable" in t:
        return "outage"
    if "not on path" in t:
        return "auth"
    return "other"


class BlacksmithProvider(Provider):
    name = "blacksmith"
    CAPS = Capabilities(
        name="blacksmith",
        network=["open"],
        arch=["x64", "arm64"],
        ops=["create", "exec", "put", "get", "destroy", "list"],
        labels=False,
        docker=True,
        native_ttl=False,
        general=False,
        max_cpu=2,
        max_mem_gib=7,
        max_disk_gib=74,
        max_life_s=7200,
        key_env=[],
        auth="cli",
        needs=["bin:blacksmith", "bin:git"],
        extra="blacksmith",
        notes="Caps follow options.size (the workflow's runner label) and options.arch; config max only lowers them.",
        price=Price(vcpu_hour=VCPU_HOUR["x64"]),
    )

    runner = staticmethod(run_cli)  # tests swap these
    popen = staticmethod(subprocess.Popen)

    def capabilities(self) -> Capabilities:
        """Caps from options.size and options.arch: a bigger runner label raises them, config max lowers them."""
        from dataclasses import replace

        labels = self.labels()
        if labels:
            arch, size = labels[-1][1], labels[-1][2]
        elif not (self.config.get("size") or self.config.get("arch")):
            return self.CAPS
        else:
            size, arch = self.size(), self.arch()
        return replace(
            self.CAPS,
            arch=[arch],
            max_cpu=size["cpu"],
            max_mem_gib=size["mem_gib"],
            max_disk_gib=size["disk_gib"],
            price=Price(vcpu_hour=VCPU_HOUR.get(arch, VCPU_HOUR["x64"])),
        )

    def call(self, op: str, req: dict, on_output: OutputFn | None = None) -> dict:
        try:
            return super().call(op, req, on_output)
        except Exception as e:  # noqa: BLE001
            raise R.as_provider_error(e, op) from None

    # ------------------------------------------------------------ config + CLI

    def repo(self) -> str:
        r = str(self.config.get("repo") or "").strip().strip("/")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", r):
            raise ProviderError(
                "blacksmith: set options.repo = 'owner/name' (a repo with the Testbox workflow)", "bad_request"
            )
        return r

    def org(self) -> str:
        return str(self.config.get("org") or self.repo().split("/")[0])

    def workflow(self) -> str:
        return str(self.config.get("workflow") or "blacksmith-testbox.yml")

    def ref(self) -> str:
        return str(self.config.get("ref") or "main")

    def size(self) -> dict:
        s = {**DEFAULT_SIZE, **(self.config.get("size") or {})}
        return {k: float(s[k]) if float(s[k]) % 1 else int(float(s[k])) for k in DEFAULT_SIZE}

    def arch(self) -> str:
        a = str(self.config.get("arch") or "x64")
        if a not in VCPU_HOUR:
            raise ProviderError(f"blacksmith: options.arch must be x64 or arm64, not {a!r}", "bad_request")
        return a

    def labels(self) -> list[tuple[str, str, dict, str]]:
        """options.max_label / options.workflows: the runner labels to pick from, smallest first, as
        (label, arch, size, workflow). [] = the one-label mode (options.workflow, options.size)."""
        top, wfs = self.config.get("max_label"), self.config.get("workflows") or {}
        if not top and not wfs:
            return []
        if wfs:
            names = [str(k) for k in wfs]
        else:
            m = RUNNER.fullmatch(str(top))
            if not m:
                label_size(str(top))  # raises the bad_request
            names = [f"blacksmith-{n}vcpu-ubuntu-{m.group(2)}{m.group(3) or ''}" for n in RUNNER_SIZES["x64"]]
        out = []
        for name in names:
            arch, size = label_size(name)
            arm = "-arm" if arch == "arm64" else ""
            out.append((name, arch, size, str(wfs.get(name) or f"blacksmith-testbox-{size['cpu']}vcpu{arm}.yml")))
        if top:
            top_arch, top_size = label_size(str(top))
            out = [x for x in out if x[2]["cpu"] <= top_size["cpu"]]
        if not out:
            raise ProviderError("blacksmith: options.workflows has no label up to options.max_label", "bad_request")
        arches = {x[1] for x in out} | ({top_arch} if top else set())
        if len(arches) > 1:
            raise ProviderError(
                "blacksmith: the runner labels mix x64 and arm64 (use one arch per block)", "bad_request"
            )
        if self.config.get("arch") and str(self.config["arch"]) not in arches:
            raise ProviderError(
                f"blacksmith: options.arch {self.config['arch']!r} does not match the labels", "bad_request"
            )
        return sorted(out, key=lambda x: x[2]["cpu"])

    def pick_label(self, req: dict) -> tuple[str, dict, str]:
        """The smallest allowed label that fits the asked vCPU, RAM and disk: (label, size, workflow)."""
        labels = self.labels()
        for name, _, size, wf in labels:
            if all(float(req.get(k) or 0) <= float(size[k]) for k in ("cpu", "mem_gib", "disk_gib")):
                return name, size, wf
        top = labels[-1]
        ask = ", ".join(f"{k} {req.get(k) or 0:g}" for k in ("cpu", "mem_gib", "disk_gib"))
        raise ProviderError(f"asked {ask}: over the biggest allowed runner {top[0]} {top[2]}", "size")

    def workflows(self) -> set[str]:
        """Basenames of every Testbox workflow this block dispatches (list shows boxes of these only)."""
        labels = self.labels()
        return {os.path.basename(x[3]) for x in labels} if labels else {os.path.basename(self.workflow())}

    def exe(self) -> str:
        return str(self.config.get("cli") or "blacksmith")

    def bs(self, *args: str, cwd: str | None = None, timeout: float = 300) -> tuple[int, str, str]:
        return self.runner([self.exe(), *args, "--org", self.org()], cwd, timeout)

    def fail(self, what: str, text: str, kind: str = "") -> ProviderError:
        return ProviderError(keys.scrub(f"{what}: {text.strip()[-800:]}"), kind or bs_kind(text))

    def repo_dir(self, files: dict | None = None) -> str:
        """A fresh temp git repo, origin = repo, one empty commit on ref, holding only `files`."""
        d = tempfile.mkdtemp(prefix=f"{LABEL}-bs-")
        git = ["git", "-C", d, "-c", f"user.name={LABEL}", "-c", f"user.email={LABEL}@localhost"]
        git += ["-c", "commit.gpgsign=false"]
        for args in (
            ["init", "-q", "-b", self.ref()],
            ["remote", "add", "origin", f"https://github.com/{self.repo()}.git"],
            ["commit", "-q", "--allow-empty", "-m", LABEL],
        ):
            p = subprocess.run(git + args, capture_output=True, text=True, check=False)
            if p.returncode:
                shutil.rmtree(d, ignore_errors=True)
                raise ProviderError(f"git {args[0]} failed: {p.stderr.strip()[-300:]}", "other")
        for name, data in (files or {}).items():
            with open(os.path.join(d, name), "wb") as f:
                f.write(data)
        return d

    # ------------------------------------------------------------ own record

    def _rec_path(self):
        return R.state(self.name) / "boxes.json"

    def records(self) -> dict:
        try:
            return json.loads(self._rec_path().read_text())
        except (OSError, ValueError):
            return {}

    def _write_records(self, fn) -> None:
        p = self._rec_path()
        with open(str(p) + ".lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            recs = self.records()
            fn(recs)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(recs))
            os.replace(tmp, p)

    @staticmethod
    def check_id(bid: str) -> str:
        if not BOX_ID.fullmatch(bid):
            raise ProviderError(f"refused {bid!r}: not a Testbox id (tbx_...)", "bad_request")
        return bid

    def lock_file(self, bid: str):
        """The per-box lock, in our 0700 state dir (never a shared /tmp path), opened without following links."""
        d = R.state(self.name) / "locks"
        d.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(str(d / f"{self.check_id(bid)}.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        return os.fdopen(fd, "r+")

    # ------------------------------------------------------------ box status

    def status(self, bid: str) -> str:
        """The box's status word ("" when not known); kind gone when Blacksmith does not know it."""
        code, out, err = self.bs("testbox", "status", "--id", bid, timeout=60)
        if code:
            if "not found" in (out + err).lower():
                raise ProviderError(f"box {bid} is gone (not found)", "gone")
            raise self.fail(f"testbox status {bid}", out + err)
        for line in out.splitlines():
            f = line.split()
            if f and f[0] == bid and len(f) > 1:
                return f[1].lower()
        m = re.search(r"(?i)status:?\s+(\w+)", out)
        return m.group(1).lower() if m else ""

    def gone_or(self, bid: str, what: str, text: str) -> ProviderError:
        """After a failed call on a box: kind gone when it is not running any more, else the error itself."""
        try:
            st = self.status(bid)
        except ProviderError as e:
            if e.kind == "gone":
                return e
            st = ""
        if st and st not in LIVE:
            return ProviderError(f"box {bid} is gone ({st})", "gone")
        return self.fail(what, text)

    # ------------------------------------------------------------ run a script in the box

    def run_box(
        self, bid: str, script: str, timeout_s: int = 0, extra: dict | None = None, on_output: OutputFn | None = None
    ) -> tuple[int, str, str]:
        """Run a bash script in the box via `testbox run`. Returns (exit, stdout, stderr), CLI lines cut.
        extra = more files (name -> bytes) sent with it; the script runs in the folder they land in."""
        mark = f"{LABEL.upper()}-" + secrets.token_hex(8)
        name = f".{LABEL}-{secrets.token_hex(6)}.sh"
        names = [name, *(extra or {})]
        move = "; ".join(f'mv -f ./{shlex.quote(n)} "$d"/' for n in names)
        lim = f"timeout -k 10 {int(timeout_s)} " if timeout_s and timeout_s > 0 else ""
        wrapper = (
            f'd=$(mktemp -d /var/tmp/{LABEL}-run.XXXXXX) && {move} && cd "$d" && '
            f"printf '\\n%s\\n' {mark} && printf '\\n%s\\n' {mark} >&2 && "
            f'{{ {lim}bash "$d"/{name}; rc=$?; cd /; rm -rf "$d"; exit $rc; }}'
        )
        d = self.repo_dir({name: script.encode(), **(extra or {})})
        lk = self.lock_file(bid)
        fcntl.flock(lk, fcntl.LOCK_EX)
        argv = [self.exe(), "testbox", "run", "--id", bid, "--org", self.org()]
        argv += ["--wait-timeout", str(self.config.get("wait") or "15m"), wrapper]
        bmark = mark.encode()
        try:
            env = {**os.environ, "BLACKSMITH_DISABLE_AUTO_UPDATE": "1"}
            try:
                p = self.popen(argv, cwd=d, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            except FileNotFoundError:
                raise ProviderError(f"the blacksmith CLI {self.exe()!r} is not on PATH", "auth") from None
            bufs = {"stdout": bytearray(), "stderr": bytearray()}
            past = {"stdout": False, "stderr": False}
            seen = threading.Event()

            def pump(src, key):
                for chunk in iter(lambda: src.read1(65536), b""):
                    buf = bufs[key]
                    buf.extend(chunk)
                    if past[key]:
                        if on_output:
                            on_output(key, chunk.decode("utf-8", "replace"))
                    elif bmark in buf:
                        past[key] = True
                        if key == "stderr":
                            seen.set()
                        tail = bytes(buf).split(bmark, 1)[1].removeprefix(b"\n")
                        if on_output and tail:
                            on_output(key, tail.decode("utf-8", "replace"))
                    if len(buf) > 4 * CAP and past[key]:
                        del buf[: len(buf) - 2 * CAP]
                if key == "stderr":
                    seen.set()  # stream closed: the CLI ended with or without the marker

            ts = [
                threading.Thread(target=pump, args=(p.stdout, "stdout"), daemon=True),
                threading.Thread(target=pump, args=(p.stderr, "stderr"), daemon=True),
            ]
            for t in ts:
                t.start()
            seen.wait()
            fcntl.flock(lk, fcntl.LOCK_UN)  # the box holds its files now: another call may sync
            timed_out = False
            try:
                code = p.wait(timeout=timeout_s + 120 if timeout_s and timeout_s > 0 else None)
            except subprocess.TimeoutExpired:
                p.kill()
                code, timed_out = p.wait(), True
            for t in ts:
                t.join(30)
        finally:
            lk.close()
            shutil.rmtree(d, ignore_errors=True)
        o = bytes(bufs["stdout"]).decode("utf-8", "replace")
        e = bytes(bufs["stderr"]).decode("utf-8", "replace")
        if mark not in e:
            raise self.gone_or(bid, f"testbox run on {bid} failed (exit {code})", f"{e.strip()[-800:]} {o[-300:]}")
        o = o.split(mark, 1)[-1].removeprefix("\n") if mark in o else o
        e = e.split(mark, 1)[-1].removeprefix("\n")
        if timed_out:
            return 124, o, e + f"\n[timed out after {timeout_s}s]"
        return code, o, e

    # ------------------------------------------------------------ ops

    def op_create(self, req: dict) -> dict:
        need_mode(self.CAPS, req.get("network") or "open")
        labels = self.labels()
        have = labels[0][1] if labels else self.arch()
        arch = req.get("arch") or have
        if arch != have:
            raise ProviderError(f"the Testbox workflow's runner is not {arch} (options.arch)", "unsupported")
        if req.get("image") or req.get("from"):
            raise ProviderError("a Testbox runs the workflow's runner image only (no image or snapshot)", "image")
        label = ""
        if labels:
            label, size, workflow = self.pick_label(req)
        else:
            size, workflow = self.size(), self.workflow()
            for k in ("cpu", "mem_gib", "disk_gib"):
                if float(req.get(k) or 0) > float(size[k]):
                    raise ProviderError(f"asked {k} {req.get(k)} > the Testbox runner's {size[k]}", "size")
        idle = max(1, int(req.get("life_s") or 3600) // 60)  # backstop only: never past the TTL
        args = ["testbox", "warmup", workflow, "--ref", self.ref(), "--idle-timeout", str(idle)]
        if self.config.get("job"):
            args += ["--job", str(self.config["job"])]
        d = self.repo_dir()
        try:
            code, out, err = self.bs(*args, cwd=d, timeout=300)
        finally:
            shutil.rmtree(d, ignore_errors=True)
        if code:
            raise self.fail("testbox warmup", out + err)
        m = BOX_ID.search(out) or BOX_ID.search(err)
        if not m:
            raise ProviderError(
                f"warmup printed no Testbox id ({out.strip()[:300]!r}); see `blacksmith testbox list`: one may "
                f"run until its idle timeout ({idle} min)",
                "other",
            )
        bid = m.group(0)
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        labels = {str(k): str(v) for k, v in (req.get("labels") or {}).items()}
        rec = {"labels": labels, "created": created, "workflow": workflow, **({"runner": label} if label else {})}
        self._write_records(lambda r: r.__setitem__(bid, rec))
        try:
            c, _, e = self.run_box(bid, f"set -e\n{R.MKWORK}\n", 300)
            if c:
                raise ProviderError(f"box setup (mkdir /work) failed: {e[-300:]}", "other")
        except BaseException as e:  # never leave a half made box: stop it, or hand its id back
            _safe.cleanup_or_raise(e, bid, lambda: self.op_destroy({"id": bid}))
            raise
        return {"id": bid, **size, **({"runner": label} if label else {})}

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        bid = self.check_id(str(req["id"]))
        t = int(req.get("timeout_s") or 600)
        env = _safe.check_env(req.get("env"))
        extra, line = {}, R.shell_cmd(str(req["cmd"]), req.get("cwd") or "/work", None)
        if env:  # values in a file beside the script (the run's 0700 dir), sourced and removed first
            name = f".{LABEL}-{secrets.token_hex(6)}.env"
            extra[name] = _safe.env_file(env)
            line = f". ./{name} || exit 125; rm -f ./{name}; {line}"
        code, out, err = self.run_box(bid, line, t, extra, on_output=on_output)
        return {"exit": code, "stdout": cap_text(out), "stderr": cap_text(err)}

    def op_put(self, req: dict) -> dict:
        bid = self.check_id(str(req["id"]))
        data, is_dir = R.pack_req(req, self.config)
        tgz = f".{LABEL}-{secrets.token_hex(6)}.tgz"
        name = os.path.basename(str(req["local"]).rstrip("/"))
        cmd = R.unpack_remote_cmd(tgz, str(req["remote"]), is_dir, name)
        code, _, err = self.run_box(bid, cmd, 1800, {tgz: data})
        if code:
            raise ProviderError(keys.scrub(f"unpack into {req['remote']} failed: {err[-500:]}"), "transfer")
        return {}

    def download(self, bid: str, remote: str, local: str) -> None:
        code, out, err = self.bs("testbox", "download", "--id", bid, remote, local, timeout=1800)
        if code:
            e = self.gone_or(bid, f"download {remote}", err or out)
            raise e if e.kind == "gone" else ProviderError(str(e), "transfer")

    def op_get(self, req: dict) -> dict:
        bid = self.check_id(str(req["id"]))
        remote = str(req["remote"])
        if req.get("file"):
            return self.get_file(bid, remote, str(req["local"]))
        tgz = f"/var/tmp/{LABEL}-{secrets.token_hex(6)}.tgz"
        q = shlex.quote(remote.rstrip("/") or "/")
        code, out, err = self.run_box(bid, f"test -e {q} || exit {NO_PATH}; " + R.pack_remote_cmd(remote, tgz), 1800)
        if code == NO_PATH:
            raise ProviderError(keys.scrub(f"no such path in the box: {remote}"), "bad_request")
        if code:
            raise ProviderError(keys.scrub(f"get {remote}: tar failed: {err[-300:]}"), "transfer")
        tmp = tempfile.mkdtemp(prefix=f"{LABEL}-bs-get-")
        try:
            try:
                self.download(bid, tgz, os.path.join(tmp, "x.tgz"))
            finally:
                self.run_box(bid, f"rm -f {shlex.quote(tgz)}", 60)
            with open(os.path.join(tmp, "x.tgz"), "rb") as f:
                data = f.read()
            R.unpack_local(data, str(req["local"]), out.strip().endswith("DIR"), os.path.basename(remote.rstrip("/")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return {}

    def get_file(self, bid: str, remote: str, local: str) -> dict:
        """get with "file": true: `testbox download` (scp) of the one path, no box shell or tar. Anything but a
        regular file fails (bad_request), and nothing is written to local then."""
        tmp = tempfile.mkdtemp(prefix=f"{LABEL}-bs-get-")
        try:
            got = os.path.join(tmp, "f")
            self.download(bid, os.path.normpath(remote), got)
            if not os.path.isfile(got) or os.path.islink(got):
                raise ProviderError(keys.scrub(f"get {remote}: not a regular file"), "bad_request")
            os.makedirs(os.path.dirname(os.path.abspath(local)), exist_ok=True)
            shutil.move(got, local)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return {}

    def op_destroy(self, req: dict) -> dict:
        bid = self.check_id(str(req["id"]))
        last = ""
        for _ in range(3):
            code, out, err = self.bs("testbox", "stop", "--id", bid, timeout=120)
            t = (out + err).lower()
            if code == 0 or "already stopped" in t or "not found" in t or "(http 409)" in t:
                self._write_records(lambda r: r.pop(bid, None))
                return {}
            last = out + err
            if bs_kind(last) == "auth":
                break
        raise self.fail(f"testbox stop {bid}", last)

    def op_list(self, req: dict) -> dict:
        if req.get("snapshots"):
            return {"snapshots": []}  # a Testbox has no snapshots
        want = {str(k): str(v) for k, v in (req.get("labels") or {}).items()}
        code, out, err = self.bs("testbox", "list", timeout=60)
        if code:
            raise self.fail("testbox list", out + err)
        lines = out.splitlines()
        if not lines or not lines[0].split() or lines[0].split()[0] != "ID":
            return {"boxes": []}  # "No active testboxes"
        head = lines[0].split()
        rows = [dict(zip(head, ln.split(), strict=False)) for ln in lines[1:] if BOX_ID.match(ln.strip())]
        wfs = self.workflows()
        recs = self.records()
        boxes = []
        for r in rows:
            if "WORKFLOW" in r and os.path.basename(r["WORKFLOW"]) not in wfs:
                continue
            st = r.get("STATUS", "").lower()
            if st and st not in LIVE:
                continue
            rec = recs.get(r["ID"]) or {}
            labels = rec.get("labels") or {}
            if all(labels.get(k) == v for k, v in want.items()):
                boxes.append(
                    {
                        "id": r["ID"],
                        "labels": labels,
                        "created": rec.get("created") or r.get("CREATED", ""),
                        "state": st,
                    }
                )
        return {"boxes": boxes}
