"""local: boxes on this machine, for tests and offline use.

Two backends, picked by option `backend` (or env ALLBOX_LOCAL_BACKEND): "subprocess" (default) or "docker".

subprocess: NO ISOLATION. A box is a temp dir under the state dir (box/work, box/home). Commands run
as you with your files and network. "/work" in cmd, cwd and put/get paths maps to the box dir, HOME is
the box's home. Only network "open" is honest here, so it is the only mode declared.

docker: a container (`docker run -d`, image option `image`, default python:3.12-slim) labelled with
the box labels; exec = `docker exec`, put/get = `docker cp`. network none = `--network none`,
open = default bridge. package is not enforced. cpu and memory go to --cpus / --memory.

Neither backend ends a box on its own (native_ttl False): the reaper and `allbox reap` do.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .. import ENV, config
from ..contract import CAP, Capabilities, OutputFn, Price, Provider, ProviderError, cap_text

DEFAULT_IMAGE = "python:3.12-slim"

# The only host env vars a subprocess box sees (plus what the exec request sets). An allow list, so no
# key, token, password, cloud login or agent socket (SSH_AUTH_SOCK) gets in by an unexpected name.
SAFE_ENV = ("PATH", "LANG", "LANGUAGE", "TERM", "TZ", "TMPDIR", "SHELL", "USER", "LOGNAME")


def _safe_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in SAFE_ENV or k.startswith("LC_")}


def _docker_ok() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return (
            subprocess.run(
                ["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, timeout=10
            ).returncode
            == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False


class LocalProvider(Provider):
    name = "local"

    def __init__(self, secret: str = "", config: dict | None = None):
        super().__init__(secret, config)
        self.backend = str(self.config.get("backend") or os.environ.get(f"{ENV}_LOCAL_BACKEND") or "subprocess")
        if self.backend not in ("subprocess", "docker"):
            raise ProviderError(f"local backend {self.backend!r}: subprocess or docker", "bad_request")

    def capabilities(self) -> Capabilities:
        docker = self.backend == "docker"
        return Capabilities(
            name=self.name,
            network=["none", "open"] if docker else ["open"],
            arch=["arm64" if os.uname().machine in ("arm64", "aarch64") else "x64"],
            ops=["create", "exec", "put", "get", "destroy", "list", "extend"],
            docker=False,
            images=docker,
            labels=True,
            native_ttl=False,
            general=False,
            max_cpu=float(os.cpu_count() or 1),
            max_mem_gib=0,
            max_disk_gib=0,
            max_life_s=None,
            price=Price(),
            key_env=[],
            auth="none",
            needs=["bin:docker"] if docker else [],
            notes="tests and offline use; subprocess backend has no isolation",
        )

    # ------------------------------------------------------------ shared

    def root(self) -> Path:
        r = Path(self.config.get("root") or (config.state_dir() / "local"))
        r.mkdir(parents=True, exist_ok=True)
        return r

    def boxdir(self, sid: str) -> Path:
        if not sid.startswith("local-") or "/" in sid or ".." in sid:
            raise ProviderError(f"bad box id {sid!r}", "gone")
        d = self.root() / sid
        if not (d / "meta.json").exists():
            raise ProviderError(f"box {sid} is gone", "gone")
        return d

    def meta(self, sid: str) -> dict:
        return json.loads((self.boxdir(sid) / "meta.json").read_text())

    def op_create(self, req: dict) -> dict:
        mode = req.get("network") or "open"
        if mode not in self.capabilities().network:
            raise ProviderError(f"local ({self.backend}) cannot enforce network {mode!r}", "unsupported")
        sid = "local-" + secrets.token_hex(6)
        d = self.root() / sid
        d.mkdir(parents=True)
        (d / "work").mkdir()
        (d / "home").mkdir()
        meta = {
            "labels": {str(k): str(v) for k, v in (req.get("labels") or {}).items()},
            "network": mode,
            "backend": self.backend,
            "name": req.get("name", ""),
            "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if self.backend == "docker":
            argv = ["docker", "run", "-d", "--name", sid, "-w", "/work"]
            for k, v in meta["labels"].items():
                argv += ["--label", f"{k}={v}"]
            if mode == "none":
                argv += ["--network", "none"]
            if req.get("cpu"):
                argv += ["--cpus", str(req["cpu"])]
            if req.get("mem_gib"):
                argv += ["--memory", f"{int(float(req['mem_gib']) * 1024)}m"]
            argv += [req.get("image") or self.config.get("image") or DEFAULT_IMAGE, "sleep", "infinity"]
            p = subprocess.run(argv, capture_output=True, text=True)
            if p.returncode != 0:
                shutil.rmtree(d, ignore_errors=True)
                kind = "image" if "pull" in p.stderr.lower() or "not found" in p.stderr.lower() else "other"
                raise ProviderError(f"docker run: {p.stderr.strip()[-500:]}", kind)
            self._docker(sid, ["mkdir", "-p", "/work"])
        (d / "meta.json").write_text(json.dumps(meta))
        return {
            "id": sid,
            "cpu": req.get("cpu", 1),
            "mem_gib": req.get("mem_gib", 1),
            "disk_gib": req.get("disk_gib", 0),
        }

    def op_list(self, req: dict) -> dict:
        want = {str(k): str(v) for k, v in (req.get("labels") or {}).items()}
        boxes = []
        for m in sorted(self.root().glob("local-*/meta.json")):
            meta = json.loads(m.read_text())
            if all(meta["labels"].get(k) == v for k, v in want.items()):
                boxes.append({"id": m.parent.name, "labels": meta["labels"], "created": meta["created"]})
        return {"boxes": boxes}

    def op_destroy(self, req: dict) -> dict:
        try:
            d = self.boxdir(str(req["id"]))
        except ProviderError as e:
            if e.kind == "gone":
                return {}
            raise
        if json.loads((d / "meta.json").read_text()).get("backend") == "docker":
            subprocess.run(["docker", "rm", "-f", req["id"]], capture_output=True)
        shutil.rmtree(d, ignore_errors=True)
        return {}

    def op_extend(self, req: dict) -> dict:
        self.boxdir(str(req["id"]))  # nothing to do: no native TTL; the ledger holds the new expiry
        return {}

    # ------------------------------------------------------------ exec

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        sid = str(req["id"])
        d = self.boxdir(sid)
        timeout = req.get("timeout_s") or None
        envs = {str(k): str(v) for k, v in (req.get("env") or {}).items()}
        if self.meta(sid).get("backend") == "docker":
            argv = ["docker", "exec", "-w", req.get("cwd") or "/work"]
            for k, v in envs.items():
                argv += ["-e", f"{k}={v}"]
            argv += [sid, "sh", "-c", req["cmd"]]
            return _run(argv, None, None, timeout, on_output, {})
        work = str(d / "work")
        home = d / "home"
        cmd = str(req["cmd"]).replace("/work", work)
        cwd = self._map(d, req["cwd"]) if req.get("cwd") else work
        env = {**_safe_env(), "HOME": str(home), **envs}  # host keys and agent sockets stay out of a box
        repl = {w: "/work" for w in {work, os.path.realpath(work)}}
        return _run(["sh", "-c", cmd], cwd, env, timeout, on_output, repl)

    def _docker(self, sid: str, argv: list[str]) -> None:
        p = subprocess.run(["docker", "exec", sid, *argv], capture_output=True, text=True)
        if p.returncode != 0:
            raise ProviderError(f"docker exec: {p.stderr.strip()[-300:]}", "other")

    # ------------------------------------------------------------ files

    def _map(self, d: Path, path: str) -> str:
        if path == "/work" or path.startswith("/work/"):
            rest = path[len("/work") :]
            if ".." in rest.split("/"):
                raise ProviderError(f"path {path!r} leaves /work", "bad_request")
            return str(d / "work") + rest
        raise ProviderError(f"local (subprocess) only maps /work paths, got {path!r}", "bad_request")

    def op_put(self, req: dict) -> dict:
        sid = str(req["id"])
        d = self.boxdir(sid)
        src = str(req["local"])
        if not os.path.exists(src):
            raise ProviderError(f"no such local path: {src}", "bad_request")
        skip = [str(s).strip("/") for s in req.get("skip") or []]
        if self.meta(sid).get("backend") == "docker":
            with tempfile.TemporaryDirectory() as tmp:
                stage = os.path.join(tmp, "x")
                _copy(src, stage, skip)
                dst = req["remote"]
                self._docker(sid, ["mkdir", "-p", dst if os.path.isdir(src) else os.path.dirname(dst) or "/"])
                arg = stage + "/." if os.path.isdir(src) else stage
                p = subprocess.run(["docker", "cp", arg, f"{sid}:{dst}"], capture_output=True, text=True)
                if p.returncode != 0:
                    raise ProviderError(f"docker cp: {p.stderr.strip()[-300:]}", "transfer")
            return {}
        _copy(src, self._map(d, str(req["remote"])), skip)
        return {}

    def op_get(self, req: dict) -> dict:
        sid = str(req["id"])
        d = self.boxdir(sid)
        dst = str(req["local"])
        if self.meta(sid).get("backend") == "docker":
            with tempfile.TemporaryDirectory() as tmp:
                stage = os.path.join(tmp, "x")
                p = subprocess.run(["docker", "cp", f"{sid}:{req['remote']}", stage], capture_output=True, text=True)
                if p.returncode != 0:
                    raise ProviderError(
                        f"docker cp: {p.stderr.strip()[-300:]}", "gone" if "No such" in p.stderr else "transfer"
                    )
                _copy(stage, dst, [])
            return {}
        src = self._map(d, str(req["remote"]))
        if not os.path.exists(src):
            raise ProviderError(f"no such path in the box: {req['remote']}", "gone")
        _copy(src, dst, [])
        return {}


def _copy(src: str, dst: str, skip: list[str]) -> None:
    """Directory: its contents merge into dst. File: lands at dst. Parents are made."""
    if os.path.isdir(src):

        def ignore(dirpath, names):
            rel = os.path.relpath(dirpath, src)
            out = []
            for n in names:
                r = os.path.normpath(os.path.join(rel, n))
                if any(r == s or r.startswith(s + "/") for s in skip):
                    out.append(n)
            return out

        shutil.copytree(src, dst, dirs_exist_ok=True, ignore=ignore if skip else None, symlinks=True)
    else:
        os.makedirs(os.path.dirname(dst) or "/", exist_ok=True)
        shutil.copy2(src, dst)


def _run(argv, cwd, env, timeout, on_output: OutputFn | None, repl: dict) -> dict:
    def fix(b: bytes) -> str:
        s = b.decode("utf-8", "replace")
        for k in sorted(repl, key=len, reverse=True):
            s = s.replace(k, repl[k])
        return s

    p = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    bufs = {"stdout": bytearray(), "stderr": bytearray()}

    def pump(stream, name):
        for chunk in iter(lambda: stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536), b""):
            bufs[name] += chunk
            if len(bufs[name]) > 2 * CAP:
                del bufs[name][: len(bufs[name]) - CAP]
            if on_output:
                on_output(name, fix(chunk))

    ts = [
        threading.Thread(target=pump, args=(p.stdout, "stdout"), daemon=True),
        threading.Thread(target=pump, args=(p.stderr, "stderr"), daemon=True),
    ]
    for t in ts:
        t.start()
    code = 0
    try:
        code = p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, 9)
        except OSError:
            p.kill()
        p.wait()
        code = 124
    for t in ts:
        t.join(timeout=5)
    err = fix(bytes(bufs["stderr"]))
    if code == 124 and timeout:
        err += f"\n[timed out after {timeout}s]"
    return {"exit": code, "stdout": cap_text(fix(bytes(bufs["stdout"]))), "stderr": cap_text(err)}
