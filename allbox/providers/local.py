"""local: boxes on this machine, for tests and offline use.

Two backends, picked by option `backend` (or env ALLBOX_LOCAL_BACKEND): "subprocess" (default) or "docker".

subprocess: NO ISOLATION. A box is a temp dir under the state dir (box/work, box/home). Commands run
as you with your files and network. "/work" in cmd, cwd and put/get paths maps to the box dir, HOME is
the box's home. Only network "open" is honest here, so it is the only mode declared.

docker: a container (`docker run -d`, image option `image`, default python:3.12-slim) labelled with
the box labels; exec = `docker exec`, put/get = `docker cp`. network none = `--network none`,
open = default bridge. package is not enforced. cpu and memory go to --cpus / --memory.

Neither backend ends a box on its own (native_ttl False): the reaper and `allbox reap` do.

subprocess only (tests of a host that drives boxes, e.g. a host's own loop tests):
- allow_unenforced = true takes network "none" and "package" too, still fully online (plumbing tests only).
  Capabilities keep declaring "open" only.
- network op: records the mode in the box's meta.json; exec shows it in env ALLBOX_LOCAL_NETWORK (option
  network_env names the variable). Nothing is enforced; the same allow_unenforced rule as create.
- Snapshots: `snapshot` copies the box's work and home to root/snap-ID; a create with `from` starts from that
  copy. One call {"id"} saves and answers {"snapshot", "ready": true}; {"id", "start": true, "labels", "tail"}
  answers at once; with async_snapshots = true that answer is ready = false and the copy counts as saving (a
  create from it fails kind "image") until a wait {"id", "snapshot"} marks it active. Test hooks:
  snapshot_wait_s (the wait sleeps that long), fail_snapshot_wait, snapshot_wait_hang, fail_snapshot_start
  (fails after the copy is made). A "tail" (8 hex) ends the name and is a label. drop_snapshot removes the copy
  (none = kind "gone"); list {"snapshots": true} lists them with the labels the save got.
- prebuilt: options.prebuilt maps a create's `prebuilt` name to a host folder copied into the box's home (a
  stand-in for a provider's prebuilt image); a missing folder fails kind "image", a MIN-CPU file in it with a
  number above the asked cpu fails kind "size"; a name not mapped (or a create with `from` or `image`) makes a
  plain box.
- Paths: /work maps to the box's work dir; a path in the box's home (as $HOME prints it) is taken as is.
  get with "file": true copies one regular file (symlinks followed).
- pause / resume: record the state in meta.json (processes are not frozen); exec on a paused box fails kind
  "other" until resume. url: http://127.0.0.1:PORT (a subprocess box shares the host's ports); option
  url_token (tests) adds ?token=VALUE, a URL that needs its token.
- Test hooks: fail_network (the network op fails), fail_destroy (destroy fails).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .. import ENV, config
from ..contract import CAP, NETWORK_MODES, Capabilities, OutputFn, Price, Provider, ProviderError, cap_text
from . import _boxio as io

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
        ops = ["create", "exec", "put", "get", "destroy", "list", "extend"]
        if not docker:
            ops += ["snapshot", "drop_snapshot", "network", "pause", "resume", "url"]
        return Capabilities(
            name=self.name,
            network=["none", "open"] if docker else ["open"],
            arch=["arm64" if os.uname().machine in ("arm64", "aarch64") else "x64"],
            ops=ops,
            snapshots=not docker,
            pause=not docker,
            set_network=not docker,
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

    def _check_mode(self, mode: str) -> None:
        if mode in self.capabilities().network:
            return
        if self.backend == "subprocess" and mode in NETWORK_MODES and self.config.get("allow_unenforced"):
            return  # tests of the plumbing only: the box stays fully online
        raise ProviderError(f"local ({self.backend}) cannot enforce network {mode!r}", "unsupported")

    def _snapdir(self, name: str, kind: str = "image") -> Path:
        if not name.startswith("snap-") or "/" in name or ".." in name or not (self.root() / name).is_dir():
            raise ProviderError(f"no snapshot {name!r}", kind)
        return self.root() / name

    def _prebuilt(self, req: dict) -> Path | None:
        """The host folder options.prebuilt maps the create's `prebuilt` name to, checked; None = a plain box."""
        name = str(req.get("prebuilt") or "")
        if not name or req.get("from") or req.get("image"):
            return None
        ref = (self.config.get("prebuilt") or {}).get(name)
        if not isinstance(ref, str) or not ref.strip():
            return None
        pre = Path(ref.strip())
        if not pre.is_dir():
            raise ProviderError(f"no prebuilt image {name!r} ({pre} is gone)", "image")
        floor = pre / "MIN-CPU"
        if floor.is_file() and int(floor.read_text().strip() or 0) > float(req.get("cpu") or 1):
            raise ProviderError(f"prebuilt image {name!r} needs a bigger box than cpu {req.get('cpu') or 1}", "size")
        return pre

    def op_create(self, req: dict) -> dict:
        mode = req.get("network") or "open"
        self._check_mode(mode)
        src = pre = None
        if self.backend == "subprocess":
            if req.get("from"):
                src = self._snapdir(str(req["from"]))
                sm = src / "meta.json"
                if sm.is_file() and json.loads(sm.read_text()).get("state") == "saving":
                    raise ProviderError(f"snapshot {req['from']!r} is still saving", "image")
            pre = self._prebuilt(req)
        elif req.get("from"):
            raise ProviderError("local (docker) has no snapshots", "unsupported")
        sid = "local-" + secrets.token_hex(6)
        d = self.root() / sid
        d.mkdir(parents=True)
        for part in ("work", "home"):
            if src is not None and (src / part).is_dir():
                shutil.copytree(src / part, d / part, symlinks=True)
            elif part == "home" and pre is not None:
                shutil.copytree(pre, d / part, symlinks=True)
            else:
                (d / part).mkdir()
        meta = {
            "labels": {str(k): str(v) for k, v in (req.get("labels") or {}).items()},
            "network": mode,
            "backend": self.backend,
            "name": req.get("name", ""),
            "created": _now(),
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
        if req.get("snapshots"):
            snaps = []
            for s in sorted(self.root().glob("snap-*")):
                m = json.loads((s / "meta.json").read_text()) if (s / "meta.json").is_file() else {}
                lab = m.get("labels", {})
                if all(lab.get(k) == v for k, v in want.items()):
                    snaps.append(
                        {
                            "name": s.name,
                            "created": m.get("created", ""),
                            "state": m.get("state", "active"),
                            "labels": lab,
                        }
                    )
            return {"snapshots": snaps}
        boxes = []
        for m in sorted(self.root().glob("local-*/meta.json")):
            meta = json.loads(m.read_text())
            if all(meta["labels"].get(k) == v for k, v in want.items()):
                boxes.append({"id": m.parent.name, "labels": meta["labels"], "created": meta["created"]})
        return {"boxes": boxes}

    def op_destroy(self, req: dict) -> dict:
        if self.config.get("fail_destroy"):  # tests: a provider that cannot delete a box right now
            raise ProviderError("destroy refused (fail_destroy)", "other")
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

    def _subprocess_only(self, sid: str, op: str) -> Path:
        d = self.boxdir(sid)
        if self.meta(sid).get("backend") == "docker":
            raise ProviderError(f"local (docker) has no {op} op", "unsupported")
        return d

    def op_network(self, req: dict) -> dict:
        """Records the mode (nothing is enforced); exec shows it in env ALLBOX_LOCAL_NETWORK (option network_env)."""
        sid = str(req["id"])
        d = self._subprocess_only(sid, "network")
        mode = req.get("network") or "open"
        self._check_mode(mode)
        if self.config.get("fail_network"):  # tests: a provider that cannot narrow the box
            raise ProviderError("network change refused (fail_network)", "other")
        meta = self.meta(sid)
        meta["network"] = mode
        (d / "meta.json").write_text(json.dumps(meta))
        return {}

    def _set_paused(self, sid: str, paused: bool) -> None:
        d = self._subprocess_only(sid, "pause" if paused else "resume")
        meta = self.meta(sid)
        meta["paused"] = paused
        (d / "meta.json").write_text(json.dumps(meta))

    def op_pause(self, req: dict) -> dict:
        self._set_paused(str(req["id"]), True)
        return {}

    def op_resume(self, req: dict) -> dict:
        self._set_paused(str(req["id"]), False)
        return {}

    def op_url(self, req: dict) -> dict:
        self._subprocess_only(str(req["id"]), "url")
        port = int(req["port"])
        tok = self.config.get("url_token")
        return {"url": f"http://127.0.0.1:{port}/" + (f"?token={tok}" if tok else "")}

    def op_snapshot(self, req: dict) -> dict:
        if req.get("snapshot"):  # the wait for a save started with "start"
            name = str(req["snapshot"])
            s = self._snapdir(name, "gone")
            if self.config.get("snapshot_wait_hang"):  # tests: a save that outlives the caller's deadline
                time.sleep(3600)
            time.sleep(float(self.config.get("snapshot_wait_s") or 0))  # tests: a save that takes a while
            if self.config.get("fail_snapshot_wait"):  # tests: a save that never turns ready
                raise ProviderError(f"snapshot {name} did not turn ready (fail_snapshot_wait)", "other")
            m = json.loads((s / "meta.json").read_text()) if (s / "meta.json").is_file() else {}
            m["state"] = "active"
            (s / "meta.json").write_text(json.dumps(m))
            return {"snapshot": name, "ready": True}
        d = self._subprocess_only(str(req["id"]), "snapshot")
        tail = str(req.get("tail") or "")
        ok_tail = re.fullmatch(r"[0-9a-f]{8}", tail) is not None
        name = "snap-" + secrets.token_hex(2) + (tail if ok_tail else secrets.token_hex(4))
        s = self.root() / name
        s.mkdir()
        for part in ("work", "home"):
            if (d / part).is_dir():
                shutil.copytree(d / part, s / part, symlinks=True)
        later = bool(req.get("start") and self.config.get("async_snapshots"))
        labels = {str(k): str(v) for k, v in (req.get("labels") or {}).items()}
        if ok_tail:
            labels["tail"] = tail
        meta = {"labels": labels, "state": "saving" if later else "active", "created": _now()}
        (s / "meta.json").write_text(json.dumps(meta))
        if req.get("start") and self.config.get("fail_snapshot_start"):  # tests: the start fails after the save began
            raise ProviderError("snapshot start timed out (fail_snapshot_start)", "other")
        return {"snapshot": name, "ready": not later}

    def op_drop_snapshot(self, req: dict) -> dict:
        shutil.rmtree(self._snapdir(str(req.get("snapshot") or ""), "gone"))
        return {}

    # ------------------------------------------------------------ exec

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        sid = str(req["id"])
        d = self.boxdir(sid)
        timeout = req.get("timeout_s") or None
        envs = {str(k): str(v) for k, v in (req.get("env") or {}).items()}
        if self.meta(sid).get("paused"):
            raise ProviderError(f"box {sid} is paused: resume it first", "other")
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
        net = {str(self.config.get("network_env") or f"{ENV}_LOCAL_NETWORK"): str(self.meta(sid).get("network", ""))}
        env = {**_safe_env(), "HOME": str(home), **net, **envs}  # host keys and agent sockets stay out of a box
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
        for h in {str(d / "home"), os.path.realpath(d / "home")}:  # the box's home, as $HOME prints it
            if path.startswith(h + "/") and ".." not in path.split("/"):
                return path
        raise ProviderError(f"local (subprocess) only maps /work and box home paths, got {path!r}", "bad_request")

    def op_put(self, req: dict) -> dict:
        """The same tar as every provider (_boxio.pack_req): skip, cache/cache_keep and options.put_never."""
        sid = str(req["id"])
        d = self.boxdir(sid)
        data, is_dir = io.pack_req(req, self.config)
        name = os.path.basename(str(req["local"]).rstrip("/"))
        if self.meta(sid).get("backend") == "docker":
            with tempfile.TemporaryDirectory() as tmp:
                stage = os.path.join(tmp, "x")
                io.unpack_local(data, stage, is_dir, name)
                dst = req["remote"]
                self._docker(sid, ["mkdir", "-p", dst if is_dir else os.path.dirname(dst) or "/"])
                arg = stage + "/." if is_dir else stage
                p = subprocess.run(["docker", "cp", arg, f"{sid}:{dst}"], capture_output=True, text=True)
                if p.returncode != 0:
                    raise ProviderError(f"docker cp: {p.stderr.strip()[-300:]}", "transfer")
            return {}
        io.unpack_local(data, self._map(d, str(req["remote"])), is_dir, name)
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
        if req.get("file"):  # one regular file, symlinks followed (as a provider's file API reads it)
            if not os.path.isfile(src):
                raise ProviderError(f"not a regular file in the box: {req['remote']}", "bad_request")
            with open(src, "rb") as f:
                data = f.read()
            os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
            with open(dst, "wb") as f:
                f.write(data)
            return {}
        if not os.path.exists(src):
            raise ProviderError(f"no such path in the box: {req['remote']}", "bad_request")
        _copy(src, dst, [])
        return {}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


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
