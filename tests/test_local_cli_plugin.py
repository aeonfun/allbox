from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from allbox import cli
from allbox.contract import ProviderError
from allbox.core import Client
from allbox.plugin import ExternalProvider
from allbox.registry import Registry

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def local(tmp_path):
    return Client(registry=Registry(cfg={}, scan_path=False))


def test_local_box_end_to_end(local, tmp_path):
    box = local.create(provider="local", ttl_min=10)
    seen = []
    out = local.exec(box["id"], "echo hello; echo err >&2; pwd; exit 7", on_output=lambda s, d: seen.append((s, d)))
    assert out["exit"] == 7
    assert "hello" in out["stdout"] and "/work" in out["stdout"]
    assert "err" in out["stderr"]
    assert any(s == "stdout" and "hello" in d for s, d in seen)
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("A")
    (src / "sub" / "b.txt").write_text("B")
    (src / ".git").mkdir()
    local.put(box["id"], str(src), "/work/in", skip=[".git"])
    assert local.exec(box["id"], "cat /work/in/sub/b.txt; ls -a /work/in")["stdout"].startswith("B")
    assert ".git" not in local.exec(box["id"], "ls -a /work/in")["stdout"]
    local.exec(box["id"], "mkdir -p /work/out && echo res > /work/out/r.txt")
    local.get(box["id"], "/work/out", str(tmp_path / "back"))
    assert (tmp_path / "back" / "r.txt").read_text() == "res\n"
    assert local.rm([box["id"]])["removed"][0]["state"] == "deleted"
    assert local.ls()["boxes"] == []


def test_local_exec_timeout_and_no_host_keys(local, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "should-not-leak-1")
    for k in ("AWS_SECRET_ACCESS_KEY", "SSH_AUTH_SOCK", "DB_PASSWORD", "OPENAI_KEY"):
        monkeypatch.setenv(k, "should-not-leak-2")
    box = local.create(provider="local", ttl_min=10)
    assert local.exec(box["id"], "sleep 5", timeout_s=0.5)["exit"] == 124
    env = local.exec(box["id"], "env", env={"MINE": "yes"})["stdout"]
    assert "should-not-leak" not in env and "MINE=yes" in env and "PATH=" in env
    with pytest.raises(ProviderError):
        local.put(box["id"], "/etc/hosts", "/etc/evil")


def test_local_refuses_unenforced_network(local):
    with pytest.raises(ProviderError) as e:
        local.create(provider="local", network="none")
    assert e.value.kind == "unsupported"


def run_cli(argv, client):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.run(argv, client)
    return code, buf.getvalue()


def test_cli_json_flow(client):
    code, out = run_cli(["create", "--json", "-p", "fake", "--cpu", "2", "--ttl", "15"], client)
    assert code == 0
    box = json.loads(out)
    assert box["provider"] == "fake" and box["id"]
    code, out = run_cli(["exec", "--json", box["id"], "--", "echo", "hi there"], client)
    res = json.loads(out)
    assert code == 0 and res["exit"] == 0 and "echo 'hi there'" in res["stdout"]
    code, out = run_cli(["exec", "--json", box["id"], "--", "fail now"], client)
    assert code == 3
    for argv in (
        ["ls", "--json"],
        ["cost", "--json"],
        ["providers", "--json"],
        ["doctor", "--json"],
        ["reap", "--json"],
        ["route", "--json", "--cpu", "1"],
        ["extend", "--json", box["id"], "30"],
    ):
        code, out = run_cli(argv, client)
        json.loads(out)
    code, out = run_cli(["rm", "--json", box["id"]], client)
    assert json.loads(out)["removed"][0]["state"] == "deleted"


def test_cli_dry_run_creates_nothing(client):
    code, out = run_cli(["create", "--json", "-p", "fake", "--dry-run"], client)
    plan = json.loads(out)
    assert plan["dry_run"] and plan["provider"] == "fake"
    assert not client.ledger.rows()


def _allbox(args, env_extra=None):
    env = {**os.environ, **(env_extra or {}), "PYTHONPATH": str(ROOT)}
    return subprocess.run([sys.executable, "-m", "allbox", *args], capture_output=True, text=True, env=env, timeout=60)


def test_cli_process_exit_codes_and_json_errors():
    p = _allbox(["--json", "rm", "nope-box"])
    assert p.returncode == 2
    err = json.loads(p.stdout)
    assert err["kind"] == "refused"
    p = _allbox(["--json", "create", "-p", "local", "--ttl", "0"])
    assert p.returncode == 2 and "--keep" in json.loads(p.stdout)["error"]
    p = _allbox(["--json", "create", "-p", "e2b"])
    assert p.returncode == 1 and json.loads(p.stdout)["kind"] in ("unsupported", "auth")
    p = _allbox(["create", "--bogus"])
    assert p.returncode == 64


def test_cli_process_local_exec_streams_and_exits():
    p = _allbox(["--json", "create", "-p", "local", "--ttl", "5"])
    assert p.returncode == 0, p.stdout + p.stderr
    box = json.loads(p.stdout)
    p = _allbox(["exec", box["id"], "--", "echo out; echo bad >&2; exit 5"])
    assert p.returncode == 5
    assert p.stdout.strip() == "out" and "bad" in p.stderr
    p = _allbox(["--json", "rm", "--mine"])
    assert p.returncode == 0 and json.loads(p.stdout)["removed"]


PLUGIN = """#!{py}
import sys
sys.path.insert(0, {root!r})
sys.path.insert(0, {tests!r})
from conftest import FakeProvider
from allbox.plugin import serve_env
sys.exit(serve_env(FakeProvider))
"""


@pytest.fixture
def plugin_exe(tmp_path):
    exe = tmp_path / "bin" / "allbox-provider-ext"
    exe.parent.mkdir()
    exe.write_text(PLUGIN.format(py=sys.executable, root=str(ROOT), tests=str(ROOT / "tests")))
    exe.chmod(0o755)
    return exe


def test_external_plugin_protocol(plugin_exe):
    p = ExternalProvider("ext", str(plugin_exe), secret="plug-secret-999")
    assert p.capabilities().name == "fake"
    box = p.call("create", {"cpu": 1, "mem_gib": 1, "disk_gib": 0, "labels": {"a": "b"}})
    assert box["id"].startswith("fb-")
    seen = []
    out = p.call("exec", {"id": "any", "cmd": "echo"}, on_output=lambda s, d: seen.append((s, d)))
    assert out["exit"] == 0 and seen == [("stdout", "ran: echo\n")]
    with pytest.raises(ProviderError) as e:  # a fresh process has no boxes: kind gone travels back
        p.call("exec", {"id": "fb-x", "cmd": "echo"})
    assert e.value.kind == "gone"
    with pytest.raises(ProviderError) as e:
        p.call("create", {"image": "boom", "cpu": 1, "mem_gib": 1, "disk_gib": 0})
    assert "plug-secret-999" not in str(e.value)
    assert "<secret>" in str(e.value)


def test_external_plugin_found_on_path(plugin_exe, monkeypatch):
    monkeypatch.setenv("PATH", str(plugin_exe.parent) + os.pathsep + os.environ["PATH"])
    reg = Registry(cfg={})
    assert "ext" in reg.names()
    assert reg.source("ext").startswith("plugin:")


def test_builtin_runs_as_plugin(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    p = subprocess.run(
        [sys.executable, "-m", "allbox.plugin", "e2b", "capabilities"], capture_output=True, text=True, env=env
    )
    assert p.returncode == 0 and json.loads(p.stdout)["name"] == "e2b"
    p = subprocess.run(
        [sys.executable, "-m", "allbox.plugin", "local", "list"],
        input="{}",
        capture_output=True,
        text=True,
        env=env,
    )
    assert p.returncode == 0 and "boxes" in json.loads(p.stdout)


def _docker_running():
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _docker_running(), reason="docker daemon not running")
def test_local_docker_backend(tmp_path):
    c = Client(
        registry=Registry(
            cfg={"providers": {"local": {"options": {"backend": "docker", "image": "alpine:3"}}}}, scan_path=False
        )
    )
    box = c.create(provider="local", network="none", ttl_min=5)
    try:
        assert c.exec(box["id"], "echo hi")["stdout"].strip() == "hi"
        f = tmp_path / "f.txt"
        f.write_text("data")
        c.put(box["id"], str(f), "/work/f.txt")
        c.get(box["id"], "/work/f.txt", str(tmp_path / "g.txt"))
        assert (tmp_path / "g.txt").read_text() == "data"
        assert (
            c.exec(box["id"], "wget -q -T 3 -O- http://example.com || echo offline")["stdout"]
            .strip()
            .endswith("offline")
        )
    finally:
        c.rm([box["id"]])


def test_detached_reaper_deletes_expired_local_box(local, monkeypatch):
    from datetime import timedelta

    from allbox.ledger import iso, now

    box = local.create(provider="local", ttl_min=10)
    local.ledger.append({"key": box["key"], "expires": iso(now() - timedelta(seconds=1))})
    monkeypatch.delenv("ALLBOX_NO_REAPER")
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    pid = local.spawn_reaper(box["key"], "local")
    assert pid
    os.waitpid(pid, 0) if False else None
    import time

    for _ in range(100):
        if local.ledger.get(box["key"]).get("deleted"):
            break
        time.sleep(0.1)
    row = local.ledger.get(box["key"])
    assert row.get("deleted") and row.get("note") == "TTL reached"
    assert local.ls()["boxes"] == []
