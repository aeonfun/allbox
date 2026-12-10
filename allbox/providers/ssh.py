"""Your own Linux host (a VM or server you run) over SSH, one Docker container per box. See docs/providers/ssh.md.

Nothing is made or billed by allbox: the host is yours. `ssh` on PATH here; on the host: sshd with key login,
Docker, and the login user able to run `docker` (in the `docker` group).

- Isolation is Docker: each box is a fresh container `allbox-ssh-<hex>` from options.image (or the request's
  image, or options.prebuilt[name]). A host without a usable `docker` is refused (kind other): a plain folder
  or a per-box user on the host is no isolation for untrusted code, so there is no fallback.
- The container runs `sleep life_s` (docker --init, --rm), so it is removed by the host's Docker at the end of
  its life even when this machine is gone (native TTL). life_s 0 = `sleep infinity` (until destroy or reap).
- Size: --cpus and --memory as asked (capped by options.max_cpu / max_mem_gib); disk is not enforced (the
  host's Docker disk is shared), the answer echoes the ask capped by options.max_disk_gib.
- Network: none = `docker run --network none` (loopback only); open = options.open_network (default the
  default `bridge`). package is refused: Docker has no host-name egress filter.
- Labels = Docker labels `allbox.label.<key>`; every container this provider makes carries `allbox.ssh=1`.
  exec, put, get and destroy refuse a container without that label (read as gone; destroy: kind other).
- At most options.max_boxes (default 2) containers with `allbox.ssh=1` on the host at once, counted on the
  host under a flock (when the host has flock), else kind quota.
- exec, put and get run in the container through `docker exec -i` over one ssh call (the image needs sh,
  bash, tar, gzip and coreutils `timeout`); get with "file": true is `docker cp -L` to a host temp folder,
  no command in the box.
- Key: the provider secret is the SSH private key itself (OpenSSH or PEM text, or base64 of it in one line),
  else options.key_file (a path). It is written to a 0600 file under STATE/providers/ssh/run-* for one call
  and removed after; no agent, no user ssh config (-F /dev/null). An encrypted key is not supported.
- Host key: options.known_hosts (the host's public key line, e.g. from `ssh-keyscan`) pins it
  (StrictHostKeyChecking=yes); without it the first key seen is kept in STATE/providers/ssh/known_hosts
  (accept-new).
- Options: host, user, port (22), image, max_boxes (2), known_hosts, key_file, open_network (bridge),
  pids_limit (4096), arch (x64: what the host runs), max_cpu, max_mem_gib, max_disk_gib, prebuilt, put_never.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import os
import re
import secrets
import shlex
import shutil
from pathlib import Path

from .. import LABEL, keys
from ..contract import Capabilities, OutputFn, Price, Provider, ProviderError, classify, need_mode
from . import _remote as R

PREFIX = f"{LABEL}-ssh-"
MARK = f"{LABEL}.ssh"  # Docker label (value 1) on every container this provider makes
LABEL_KEY = f"{LABEL}.label."  # a box label k=v is the Docker label allbox.label.k=v
TAG = f"{LABEL}-ssh:"  # starts every message the host scripts print for us

# Exit codes of the host scripts
NO_DOCKER = 98  # no docker, or the login user cannot use it
FULL = 96  # max_boxes reached
GONE = 97  # no such container, or not one of ours
HOST_ERR = 94  # docker on the host failed while checking a box
FOREIGN = 95  # destroy of a container without our label
NOT_FILE = 93  # get with file: the path is not a regular file
MISSING = R.MISSING

FMT_MARK = '{{index .Config.Labels "' + MARK + '"}}'
_ID = re.compile(r"^" + re.escape(PREFIX) + r"[0-9a-f]{6,32}$")
_LABEL_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@+-]*$")
_NET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_AUTH = re.compile(r"(?i)permission denied \(|host key verification failed|too many authentication failures")


def _q(s: str) -> str:
    return shlex.quote(s)


def check_box(name: str) -> str:
    """Shell that exits GONE when container name is missing or not ours, HOST_ERR when docker failed."""
    n = _q(name)
    return (
        f"if ! s=$(docker inspect -f {_q(FMT_MARK)} {n} 2>&1); then "
        f'case "$s" in *"No such"*) echo "{TAG} no such box {name}" >&2; exit {GONE};; '
        f'*) echo "{TAG} docker inspect failed: $s" >&2; exit {HOST_ERR};; esac; fi; '
        f'[ "$s" = 1 ] || {{ echo "{TAG} no such box {name} (not made by {LABEL})" >&2; exit {GONE}; }}; '
    )


def kind_of(code: int, err: str) -> str:
    if code == 255 and _AUTH.search(err):
        return "auth"
    if code == 255 and R.SSH_FAIL.search(err):
        return "outage"
    if code == 124:
        return "outage"
    if code == FULL:
        return "quota"
    if code == GONE:
        return "gone"
    if code == HOST_ERR:
        return "outage"
    if code == NO_DOCKER:
        return "other"
    if "range of cpus" in err.lower() or "minimum memory limit" in err.lower():
        return "size"
    return classify(Exception(err))


class HostSsh(R.Ssh):
    """ssh to the host with a port and, when the host key is pinned, StrictHostKeyChecking=yes."""

    def __init__(self, user, host, port, key, known_hosts, strict, runner=None):
        super().__init__(user, host, key, known_hosts, runner)
        self.port, self.strict = int(port), strict

    def opts(self) -> list[str]:
        o = R.ssh_opts(self.key, self.known_hosts)
        if self.strict:
            o = ["StrictHostKeyChecking=yes" if x == "StrictHostKeyChecking=accept-new" else x for x in o]
        return [*o, "-p", str(self.port)]

    def argv(self, remote: str) -> list[str]:
        return ["ssh", *self.opts(), f"{self.user}@{self.host}", remote]


class BoxSsh(HostSsh):
    """R.Ssh's exec/put/get, run inside one container: each remote line becomes
    `<check the box is ours>; exec docker exec -i BOX sh -c LINE` on the host."""

    def __init__(self, box: str, *a, **kw):
        super().__init__(*a, **kw)
        self.box = box

    def argv(self, remote: str) -> list[str]:
        return super().argv(f"{check_box(self.box)}exec docker exec -i {_q(self.box)} sh -c {_q(remote)}")

    def run(self, remote, timeout, on_output=None, stdin=None, stdout_file=None):
        code, out, err = super().run(remote, timeout, on_output, stdin, stdout_file)
        if code in (GONE, HOST_ERR) and TAG.encode() in err:
            e = err.decode("utf-8", "replace").strip()[-300:]
            raise ProviderError(keys.scrub(e), "gone" if code == GONE else "outage")
        return code, out, err


class SshProvider(Provider):
    name = "ssh"
    CAPS = Capabilities(
        name="ssh",
        network=["none", "open"],
        arch=["x64", "arm64"],
        ops=["create", "exec", "put", "get", "destroy", "list"],
        images=True,
        labels=True,
        native_ttl=True,
        general=False,
        max_life_s=None,
        key_env=["ALLBOX_SSH_KEY"],
        needs=["bin:ssh"],
        extra="ssh",
        notes="Your own host over SSH, one Docker container per box (Docker required). Network none or open; "
        "package refused. Name it to use it. The host should be a throwaway machine: boxes run untrusted code.",
        price=Price(),
    )

    ssh_runner = None  # tests swap this

    def __init__(self, secret: str = "", config: dict | None = None):
        super().__init__(secret, config)
        self._run: Path | None = None  # this call's folder for the key file, made on first ssh
        self._creds: tuple[Path, Path, bool] | None = None

    def capabilities(self) -> Capabilities:
        return self.CAPS

    def call(self, op: str, req: dict, on_output: OutputFn | None = None) -> dict:
        if op == "capabilities":
            return self.capabilities().to_json()
        try:
            return super().call(op, req, on_output)
        except Exception as e:  # noqa: BLE001 - every failure leaves with a kind and scrubbed text
            raise R.as_provider_error(e, op) from None
        finally:
            self._drop_creds()

    # ------------------------------------------------------------ settings

    def opt(self, k: str, default=None):
        v = self.config.get(k)
        return default if v in (None, "") else v

    def host_name(self) -> str:
        h = str(self.opt("host", ""))
        if not h or h.startswith("-") or not re.fullmatch(r"[A-Za-z0-9._:\[\]-]+", h):
            raise ProviderError("ssh: set options.host (the host name or IP of your machine)", "other")
        return h

    def user(self) -> str:
        u = str(self.opt("user", ""))
        if not u or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9._-]*", u):
            raise ProviderError("ssh: set options.user (the login user on the host, in its docker group)", "other")
        return u

    def port(self) -> int:
        try:
            p = int(self.opt("port", 22))
        except (TypeError, ValueError):
            p = 0
        if not 0 < p < 65536:
            raise ProviderError(f"ssh: bad options.port {self.config.get('port')!r}", "other")
        return p

    def key_text(self) -> str:
        s = (self.secret or "").strip()
        if s and "PRIVATE KEY" not in s:
            try:
                d = base64.b64decode("".join(s.split()), validate=True).decode().strip()
            except (binascii.Error, ValueError, UnicodeDecodeError):
                d = ""
            if "PRIVATE KEY" not in d:
                raise ProviderError(
                    "ssh: the secret is not an SSH private key (OpenSSH or PEM text, or base64 of it)", "auth"
                )
            s = d
        if not s and self.opt("key_file"):
            p = Path(str(self.config["key_file"])).expanduser()
            try:
                s = p.read_text().strip()
            except OSError:
                raise ProviderError(f"ssh: cannot read options.key_file {p}", "auth") from None
        if not s:
            raise ProviderError(
                "ssh: no SSH key: set the provider secret (the private key) or options.key_file", "auth"
            )
        keys.remember(s)
        return s

    def creds(self) -> tuple[Path, Path, bool]:
        """(key file, known_hosts file, strict): the key (and a pinned host key) in 0600 files under
        STATE/providers/ssh/run-*, made on first use in a call and removed when the call ends."""
        if self._creds:
            return self._creds
        text = self.key_text()
        base = R.state(self.name)
        self._run = base / f"run-{os.getpid()}-{secrets.token_hex(4)}"
        self._run.mkdir(mode=0o700)
        k = self._run / "id"
        fd = os.open(k, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text + "\n")  # OpenSSH wants the final newline
        pinned = str(self.opt("known_hosts", "")).strip()
        if not pinned:
            self._creds = (k, base / "known_hosts", False)
            return self._creds
        h, p = self.host_name(), self.port()
        pat = h if p == 22 else f"[{h}]:{p}"
        lines = []
        for line in pinned.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            bare = re.match(r"^(ssh-|ecdsa-|sk-)", line.split()[0])
            lines.append(f"{pat} {line}" if bare else line)
        kh = self._run / "known_hosts"
        kh.write_text("\n".join(lines) + "\n")
        self._creds = (k, kh, True)
        return self._creds

    def _drop_creds(self) -> None:
        if self._run is not None:
            shutil.rmtree(self._run, ignore_errors=True)
        self._run, self._creds = None, None

    def host_ssh(self) -> HostSsh:
        u, h, p = self.user(), self.host_name(), self.port()
        return HostSsh(u, h, p, *self.creds(), runner=self.ssh_runner)

    def box_ssh(self, box: str) -> BoxSsh:
        u, h, p = self.user(), self.host_name(), self.port()
        return BoxSsh(box, u, h, p, *self.creds(), runner=self.ssh_runner)

    def host(self, script: str, timeout: float = 300, what: str = "", stdout_file: str | None = None) -> bytes:
        """One POSIX sh script on the host; a failure is a ProviderError with its kind."""
        s = self.host_ssh()
        code, out, err = s.run("sh -c " + _q(script), timeout, stdout_file=stdout_file)
        if code:
            e = err.decode("utf-8", "replace").strip()[-500:]
            raise HostError(
                keys.scrub(f"ssh {s.host}: {what or 'host command'}: exit {code}: {e}"), kind_of(code, e), code
            )
        return out

    @staticmethod
    def box_id(v) -> str:
        b = str(v or "")
        if not _ID.match(b):
            raise ProviderError(f"box {b!r} is not an {PREFIX}* box", "gone")
        return b

    # ------------------------------------------------------------ ops

    def op_create(self, req: dict) -> dict:
        mode = req.get("network") or "open"
        need_mode(self.CAPS, mode)
        arch = str(self.opt("arch", "x64"))
        if req.get("arch") not in (None, "", arch):
            raise ProviderError(f"ssh: this host runs {arch} (options.arch), not {req.get('arch')}", "unsupported")
        if req.get("from"):
            raise ProviderError("ssh: snapshots are not supported", "unsupported")
        image = str(req.get("image") or R.prebuilt_ref(self.config, req) or self.opt("image", ""))
        if not image:
            raise ProviderError("ssh: set options.image (the Docker image boxes start from)", "image")
        if not _IMAGE.match(image):
            raise ProviderError(f"ssh: bad image name {image!r}", "bad_request")
        net = "none" if mode == "none" else str(self.opt("open_network", "bridge"))
        if not _NET.match(net):
            raise ProviderError(f"ssh: bad options.open_network {net!r}", "bad_request")
        try:
            max_boxes = int(self.opt("max_boxes", 2))
        except (TypeError, ValueError):
            raise ProviderError(f"ssh: bad options.max_boxes {self.config.get('max_boxes')!r}", "other") from None
        if max_boxes < 1:
            raise ProviderError("ssh: options.max_boxes must be 1 or more", "other")

        def cap(k: str, v: float) -> float:
            m = self.opt(k)
            return min(v, float(m)) if m else v

        cpu = cap("max_cpu", float(req.get("cpu") or 1))
        mem = cap("max_mem_gib", float(req.get("mem_gib") or 1))
        disk = cap("max_disk_gib", float(req.get("disk_gib") or 0))
        life = int(req.get("life_s") or 0)
        name = PREFIX + secrets.token_hex(6)
        argv = ["docker", "run", "-d", "--rm", "--init", "--name", name, "--label", f"{MARK}=1"]
        for k, v in sorted((req.get("labels") or {}).items()):
            if not _LABEL_KEY.match(str(k)):
                raise ProviderError(f"ssh: bad label key {k!r}", "bad_request")
            argv += ["--label", f"{LABEL_KEY}{k}={v}"]
        argv += [
            "--cpus",
            f"{cpu:g}",
            "--memory",
            f"{max(int(mem * 1024), 6)}m",
            "--pids-limit",
            str(int(self.opt("pids_limit", 4096))),
            "--network",
            net,
            "--security-opt",
            "no-new-privileges",
            "--entrypoint",
            "sleep",
            image,
            str(life) if life > 0 else "infinity",
        ]
        n = _q(name)
        script = (
            f"command -v docker >/dev/null 2>&1 || {{ echo '{TAG} no docker on this host: boxes need Docker for "
            f"isolation (no fallback)' >&2; exit {NO_DOCKER}; }}\n"
            f"if ! o=$(docker info --format '{{{{.ServerVersion}}}}' 2>&1); then echo \"{TAG} docker is not usable "
            f'by $(id -un) (add it to the docker group): $o" >&2; exit {NO_DOCKER}; fi\n'
            f'exec 9>>"${{TMPDIR:-/tmp}}/{LABEL}-ssh-$(id -u).lock"\n'
            "if command -v flock >/dev/null 2>&1; then flock -w 120 9; fi\n"
            f"c=$(docker ps -aq --filter label={MARK}=1 | wc -l | tr -d ' ')\n"
            f'[ "$c" -lt {max_boxes} ] || {{ echo "{TAG} host full: $c of {max_boxes} boxes (options.max_boxes)" >&2; '
            f"exit {FULL}; }}\n"
            f"{shlex.join(argv)} >/dev/null || exit $?\n"
            f"u=$(docker inspect -f '{{{{.Config.User}}}}' {n}) || exit $?\n"
            f'docker exec -u 0 {n} sh -c \'mkdir -p /work && if [ -n "$1" ]; then chown "$1" /work; fi\' sh "$u" '
            "|| exit $?\n"
        )
        try:
            self.host(script, 1800, "create")
        except HostError as e:
            if e.code in (NO_DOCKER, FULL, 255):
                raise
            R.cleanup_failed_create(lambda: self.op_destroy({"id": name}), name, e)
            raise
        out = {"id": name, "cpu": cpu, "mem_gib": mem, "host": self.host_name()}
        if disk:
            out["disk_gib"] = disk
        return out

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        return self.box_ssh(self.box_id(req.get("id"))).exec(req, on_output)

    def op_put(self, req: dict) -> dict:
        if not os.path.exists(str(req["local"])):
            raise ProviderError(f"no such local path: {req['local']}", "bad_request")
        return self.box_ssh(self.box_id(req.get("id"))).put(req, self.config)

    def op_get(self, req: dict) -> dict:
        box = self.box_id(req.get("id"))
        if not req.get("file"):
            return self.box_ssh(box).get(req)
        remote, local = str(req["remote"]), str(req["local"])
        script = (
            f"{check_box(box)}d=$(mktemp -d) || exit 1; trap 'rm -rf \"$d\"' EXIT; "
            f'docker cp -L {_q(box + ":" + remote)} "$d/f" >&2 || exit {MISSING}; '
            f'[ -f "$d/f" ] && [ ! -L "$d/f" ] || {{ echo "{TAG} {remote} is not a regular file" >&2; exit {NOT_FILE}; }}; '
            f'cat "$d/f"'
        )
        Path(local).parent.mkdir(parents=True, exist_ok=True)
        part = f"{local}.part-{secrets.token_hex(4)}"
        try:
            self.host(script, 1800, f"get {remote}", stdout_file=part)
        except HostError as e:
            with contextlib.suppress(OSError):
                os.unlink(part)
            if e.code in (MISSING, NOT_FILE):
                raise ProviderError(f"get {remote}: not a regular file in the box ({e})", "bad_request") from None
            if e.kind == "outage":
                raise ProviderError(str(e), "transfer") from None
            raise
        os.replace(part, local)
        return {}

    def op_destroy(self, req: dict) -> dict:
        box = self.box_id_or_none(req.get("id"))
        if box is None:
            return {}  # never one of ours: nothing to delete
        n = _q(box)
        script = (
            f"if ! s=$(docker inspect -f {_q(FMT_MARK)} {n} 2>&1); then "
            f'case "$s" in *"No such"*) exit 0;; *) echo "{TAG} docker inspect failed: $s" >&2; exit {HOST_ERR};; esac; fi\n'
            f'[ "$s" = 1 ] || {{ echo "{TAG} {box} was not made by {LABEL}: not removed" >&2; exit {FOREIGN}; }}\n'
            f'o=$(docker rm -f {n} 2>&1) || case "$o" in *"No such"*|*"already in progress"*) ;; '
            f'*) echo "$o" >&2; exit 1;; esac\n'
        )
        self.host(script, 300, f"destroy {box}")
        return {}

    def box_id_or_none(self, v) -> str | None:
        try:
            return self.box_id(v)
        except ProviderError:
            return None

    def op_list(self, req: dict) -> dict:
        if req.get("snapshots"):
            return {"snapshots": []}
        want = {str(k): str(v) for k, v in (req.get("labels") or {}).items()}
        script = (
            f"ids=$(docker ps -aq --filter label={MARK}=1) || exit $?\n"
            "if [ -z \"$ids\" ]; then echo '[]'; else docker inspect $ids || true; fi\n"
        )
        raw = self.host(script, 300, "list").decode("utf-8", "replace").strip() or "[]"
        try:
            rows = json.loads(raw)
        except ValueError:
            raise ProviderError(f"ssh list: docker inspect answered no JSON: {raw[:200]!r}", "outage") from None
        boxes = []
        for c in rows if isinstance(rows, list) else []:
            lab_all = (c.get("Config") or {}).get("Labels") or {}
            name = str(c.get("Name") or "").lstrip("/")
            if lab_all.get(MARK) != "1" or not _ID.match(name):
                continue
            lab = {k[len(LABEL_KEY) :]: str(v) for k, v in lab_all.items() if k.startswith(LABEL_KEY)}
            if not all(lab.get(k) == x for k, x in want.items()):
                continue
            st = c.get("State") or {}
            row = {"id": name, "labels": lab, "created": str(c.get("Created") or ""), "state": st.get("Status", "")}
            fin = str(st.get("FinishedAt") or "")
            if not st.get("Running") and fin and not fin.startswith("0001"):
                row["stopped"] = fin
            boxes.append(row)
        return {"boxes": boxes}


class HostError(ProviderError):
    def __init__(self, message: str, kind: str, code: int):
        super().__init__(message, kind)
        self.code = code
