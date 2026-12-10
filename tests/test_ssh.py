"""The ssh provider (your own host, one Docker container per box) through a fake `ssh` that runs the remote
line here and a fake `docker` (tests/fakes): no host, no Docker needed."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from allbox.contract import ProviderError
from allbox.providers import ssh as S

FAKES = Path(__file__).parent / "fakes"
KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAfakekeybody\n-----END OPENSSH PRIVATE KEY-----"

pytestmark = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("tar") and shutil.which("timeout")), reason="needs bash, tar, timeout"
)


@pytest.fixture
def host(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for f in ("ssh", "docker"):
        (bin_dir / f).symlink_to(FAKES / f)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("FAKE_DOCKER_ROOT", str(tmp_path / "docker"))
    monkeypatch.setenv("FAKE_SSH_LOG", str(tmp_path / "ssh.log"))
    monkeypatch.delenv("FAKE_DOCKER_DENY", raising=False)
    monkeypatch.delenv("FAKE_SSH_FAIL", raising=False)
    return tmp_path


def prov(**cfg) -> S.SshProvider:
    base = {"host": "vm.example", "user": "me", "port": 2222, "image": "python:3.12-slim", "max_boxes": 3}
    return S.SshProvider(secret=KEY, config={**base, **cfg})


def docker_calls(tmp: Path) -> list[list[str]]:
    return [json.loads(x) for x in (tmp / "docker" / "calls.log").read_text().splitlines()]


def run_argv(tmp: Path) -> list[str]:
    return [c for c in docker_calls(tmp) if c[0] == "run"][-1]


def test_round_trip(host):
    p = prov()
    box = p.call(
        "create",
        {
            "cpu": 2,
            "mem_gib": 4,
            "disk_gib": 10,
            "network": "none",
            "life_s": 600,
            "labels": {"myapp": "1", "case": "c1"},
        },
    )
    assert box["id"].startswith("allbox-ssh-") and box["cpu"] == 2 and box["mem_gib"] == 4 and box["disk_gib"] == 10
    argv = run_argv(host)
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--cpus") + 1] == "2" and argv[argv.index("--memory") + 1] == "4096m"
    assert argv[-2:] == ["python:3.12-slim", "600"]
    assert "--rm" in argv and "allbox.ssh=1" in argv and "allbox.label.case=c1" in argv
    bid = box["id"]
    assert (host / "docker" / bid / "fs" / "work").is_dir()

    r = p.call("exec", {"id": bid, "cmd": "pwd; echo hi > out.txt; echo err >&2; exit 3", "timeout_s": 30})
    assert r["exit"] == 3 and r["stdout"].strip().endswith("/work") and "err" in r["stderr"]

    src = host / "src"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("A")
    (src / "sub" / "b.txt").write_text("B")
    (src / ".git").mkdir()
    (src / ".git" / "x").write_text("x")
    p.call("put", {"id": bid, "local": str(src), "remote": "/work/repo", "skip": [".git"]})
    w = host / "docker" / bid / "fs" / "work"
    assert (w / "repo" / "sub" / "b.txt").read_text() == "B" and not (w / "repo" / ".git").exists()

    p.call("get", {"id": bid, "remote": "/work/repo", "local": str(host / "back")})
    assert (host / "back" / "a.txt").read_text() == "A" and (host / "back" / "sub" / "b.txt").read_text() == "B"
    p.call("get", {"id": bid, "remote": "/work/out.txt", "local": str(host / "one" / "out.txt"), "file": True})
    assert (host / "one" / "out.txt").read_text() == "hi\n"
    with pytest.raises(ProviderError) as e:
        p.call("get", {"id": bid, "remote": "/work/repo", "local": str(host / "dir"), "file": True})
    assert e.value.kind == "bad_request"

    lst = p.call("list", {"labels": {"myapp": "1"}})["boxes"]
    assert [b["id"] for b in lst] == [bid] and lst[0]["labels"] == {"myapp": "1", "case": "c1"} and lst[0]["created"]
    assert p.call("list", {"labels": {"case": "other"}})["boxes"] == []

    assert p.call("destroy", {"id": bid}) == {}
    assert not (host / "docker" / bid).exists()
    assert p.call("destroy", {"id": bid}) == {}  # already gone = success
    with pytest.raises(ProviderError) as e:
        p.call("exec", {"id": bid, "cmd": "true"})
    assert e.value.kind == "gone"


def test_ssh_argv_key_and_port(host):
    p = prov(known_hosts="ssh-ed25519 AAAAhostkey")
    seen = {}
    real = S.R.run_stream

    def spy(argv, timeout, on_output=None, stdin=None, stdout_file=None):
        k = Path(argv[argv.index("-i") + 1])
        kh = [x for x in argv if x.startswith("UserKnownHostsFile=")][0].split("=", 1)[1]
        seen.update(key=k.read_text(), mode=oct(k.stat().st_mode & 0o777), kh=Path(kh).read_text(), argv=argv)
        return (
            real(argv, timeout, on_output, stdin, stdout_file=stdout_file)
            if stdout_file
            else real(argv, timeout, on_output, stdin)
        )

    p.ssh_runner = spy
    p.call("list", {})
    a = seen["argv"]
    assert seen["key"] == KEY + "\n" and seen["mode"] == "0o600"
    assert seen["kh"].strip() == "[vm.example]:2222 ssh-ed25519 AAAAhostkey"
    assert a[a.index("-p") + 1] == "2222" and "StrictHostKeyChecking=yes" in a and "me@vm.example" in a
    assert "-F" in a and "IdentityAgent=none" in a
    # the key file lives for one call only
    assert not list((host / "state" / "providers" / "ssh").glob("run-*"))


def test_env_goes_over_stdin_and_timeout(host):
    p = prov()
    bid = p.call("create", {"network": "open"})["id"]
    assert run_argv(host)[run_argv(host).index("--network") + 1] == "bridge"
    r = p.call("exec", {"id": bid, "cmd": "echo $TOKEN", "env": {"TOKEN": "s3cr3t-value"}, "timeout_s": 30})
    assert r["stdout"].strip() == "s3cr3t-value"
    assert "s3cr3t-value" not in (host / "ssh.log").read_text()
    assert all("s3cr3t-value" not in json.dumps(c) for c in docker_calls(host))
    r = p.call("exec", {"id": bid, "cmd": "sleep 5", "timeout_s": 1})
    assert r["exit"] == 124


def test_refuses_what_it_cannot_enforce(host):
    p = prov()
    for req, kind in (
        ({"network": "package"}, "unsupported"),
        ({"network": "none", "arch": "arm64"}, "unsupported"),
        ({"network": "none", "from": "snap"}, "unsupported"),
    ):
        with pytest.raises(ProviderError) as e:
            p.call("create", req)
        assert e.value.kind == kind
    assert "network" in S.SshProvider.CAPS.to_json() and S.SshProvider.CAPS.network == ["none", "open"]


def test_docker_required(host, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_DENY", "1")
    with pytest.raises(ProviderError) as e:
        prov().call("create", {"network": "none"})
    assert e.value.kind == "other" and "docker group" in str(e.value)
    monkeypatch.delenv("FAKE_DOCKER_DENY")
    # hide only docker: a PATH folder holding one (on Linux that is /usr/bin, with bash, tar and timeout) is
    # swapped for a copy of its links without docker, so the host script still finds everything else
    shadow = host / "nodocker"
    shadow.mkdir()
    dirs = []
    for x in os.environ["PATH"].split(os.pathsep):
        if x == str(host / "bin") or not (Path(x) / "docker").exists():
            dirs.append(x)
            continue
        for f in Path(x).iterdir():
            if f.name != "docker" and not (shadow / f.name).exists():
                (shadow / f.name).symlink_to(f)
        if str(shadow) not in dirs:
            dirs.append(str(shadow))
    monkeypatch.setenv("PATH", os.pathsep.join(dirs))
    (host / "bin" / "docker").unlink()
    with pytest.raises(ProviderError) as e:
        prov().call("create", {"network": "none"})
    assert e.value.kind == "other" and "no docker" in str(e.value)


def test_max_boxes(host):
    p = prov(max_boxes=2)
    p.call("create", {"network": "none"})
    p.call("create", {"network": "none"})
    with pytest.raises(ProviderError) as e:
        p.call("create", {"network": "none"})
    assert e.value.kind == "quota"


def test_missing_image_leaves_nothing(host):
    with pytest.raises(ProviderError) as e:
        prov(image="nope/missing:1").call("create", {"network": "none"})
    assert e.value.kind == "image"
    assert prov().call("list", {})["boxes"] == []


def test_no_image_and_settings(host):
    with pytest.raises(ProviderError) as e:
        prov(image="").call("create", {"network": "none"})
    assert e.value.kind == "image"
    with pytest.raises(ProviderError) as e:
        prov(host="").call("list", {})
    assert "options.host" in str(e.value)
    p = prov()
    p.call("create", {"network": "none", "image": "alpine:3"})
    assert run_argv(host)[-2] == "alpine:3"


def test_foreign_containers_untouched(host):
    p = prov()
    bid = p.call("create", {"network": "none"})["id"]
    meta = host / "docker" / bid / "meta.json"
    c = json.loads(meta.read_text())
    del c["Config"]["Labels"]["allbox.ssh"]
    meta.write_text(json.dumps(c))
    with pytest.raises(ProviderError) as e:
        p.call("exec", {"id": bid, "cmd": "true"})
    assert e.value.kind == "gone"
    with pytest.raises(ProviderError):
        p.call("destroy", {"id": bid})
    assert meta.exists()
    assert p.call("list", {})["boxes"] == []
    assert p.call("destroy", {"id": "some-other-container"}) == {}  # never ours: not touched
    with pytest.raises(ProviderError) as e:
        p.call("exec", {"id": "some-other-container", "cmd": "true"})
    assert e.value.kind == "gone"


def test_key_forms(host, monkeypatch):
    with pytest.raises(ProviderError) as e:
        S.SshProvider(secret="", config={"host": "h", "user": "u"}).call("list", {})
    assert e.value.kind == "auth"
    with pytest.raises(ProviderError) as e:
        S.SshProvider(secret="not a key", config={"host": "h", "user": "u"}).call("list", {})
    assert e.value.kind == "auth" and "not a key" not in str(e.value)
    b64 = base64.b64encode(KEY.encode()).decode()
    assert S.SshProvider(secret=b64, config={"host": "h", "user": "u"}).call("list", {}) == {"boxes": []}
    kf = host / "k"
    kf.write_text(KEY + "\n")
    assert S.SshProvider(secret="", config={"host": "h", "user": "u", "key_file": str(kf)}).call("list", {}) == {
        "boxes": []
    }


def test_ssh_failures(host, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_FAIL", "me@vm.example: Permission denied (publickey).")
    with pytest.raises(ProviderError) as e:
        prov().call("list", {})
    assert e.value.kind == "auth"
    monkeypatch.setenv("FAKE_SSH_FAIL", "ssh: connect to host vm.example port 2222: Connection refused")
    with pytest.raises(ProviderError) as e:
        prov().call("create", {"network": "none"})
    assert e.value.kind == "outage"


def test_plugin_entry_with_multiline_secret(host, monkeypatch):
    env = {
        **os.environ,
        "ALLBOX_SECRET": KEY,
        "ALLBOX_CONFIG_JSON": json.dumps({"host": "vm.example", "user": "me", "image": "python:3.12-slim"}),
    }
    root = str(Path(S.__file__).parents[2])

    def call(op, req):
        p = subprocess.run(
            [sys.executable, "-m", "allbox.plugin", "ssh", op],
            input=json.dumps(req),
            capture_output=True,
            text=True,
            env=env,
            cwd=root,
        )
        assert KEY not in p.stdout + p.stderr
        return p.returncode, json.loads(p.stdout.strip().splitlines()[-1])

    rc, box = call("create", {"network": "none", "labels": {"myapp": "1"}})
    assert rc == 0, box
    rc, out = call("exec", {"id": box["id"], "cmd": "echo ok"})
    assert rc == 0 and out["stdout"] == "ok\n"
    rc, out = call("destroy", {"id": box["id"]})
    assert rc == 0
