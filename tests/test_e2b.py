"""e2b provider with a fake `e2b` SDK: request shapes, label filtering, foreign refusal, scrubbing."""

from __future__ import annotations

import types
from datetime import datetime, timezone

import pytest

from allbox import keys
from allbox.contract import ProviderError
from allbox.providers import e2b as mod

KEY = "e2b_" + "a1b2c3d4e5f6a7b8c9d0"


class NotFoundException(Exception):
    pass


class TimeoutException(Exception):
    pass


class SandboxUnreachableException(TimeoutException):
    pass


class SandboxNotRunningException(TimeoutException):
    pass


class CommandExitException(Exception):
    def __init__(self, code, out="", err=""):
        super().__init__("exit")
        self.exit_code, self.stdout, self.stderr = code, out, err


def make_sdk():
    state = {"boxes": {}, "calls": [], "files": {}, "templates": set()}

    class Result:
        def __init__(self, code, out="", err=""):
            self.exit_code, self.stdout, self.stderr = code, out, err

    class Commands:
        def __init__(self, sid):
            self.sid = sid

        def run(self, cmd, **kw):
            state["calls"].append(("run", cmd, kw))
            if "sleep" in cmd:
                raise TimeoutException("context deadline exceeded")
            if "unreach" in cmd:
                raise SandboxUnreachableException("channel closed")
            if cmd.startswith("fail"):
                raise CommandExitException(3, "", "bad\n")
            if kw.get("on_stdout"):
                kw["on_stdout"]("hi\n")
            if "test -e" in cmd and "/nope" in cmd:
                raise CommandExitException(3)
            return Result(0, "hi\n", "")

    class Files:
        def write(self, path, data, **kw):
            state["calls"].append(("write", path, kw))
            state["files"][path] = data

        def read(self, path, **kw):
            return state["files"].get(path, b"x")

    class Sandbox:
        def __init__(self, sid):
            self.sandbox_id = sid
            self.commands = Commands(sid)
            self.files = Files()

        @classmethod
        def create(cls, **kw):
            state["calls"].append(("create", kw))
            sid = f"sb{len(state['boxes']) + 1}"
            state["boxes"][sid] = {"metadata": kw.get("metadata") or {}, "state": "running"}
            return cls(sid)

        def get_info(self):
            return types.SimpleNamespace(cpu_count=2, memory_mb=512, state="running")

        @classmethod
        def get_info_cls(cls, sid, **kw):
            if sid not in state["boxes"]:
                raise NotFoundException(f"sandbox {sid} not found")
            return types.SimpleNamespace(state=state["boxes"][sid]["state"], end_at=state["boxes"][sid].get("end_at"))

        @classmethod
        def connect(cls, sid, **kw):
            state["calls"].append(("connect", sid, {k: v for k, v in kw.items() if k != "api_key"}))
            state["boxes"][sid]["state"] = "running"
            return cls(sid)

        @classmethod
        def kill(cls, sid, **kw):
            state["calls"].append(("kill", sid, kw))
            return state["boxes"].pop(sid, None) is not None

        @classmethod
        def list(cls, query=None, **kw):
            state["calls"].append(("list", query))
            items = [
                types.SimpleNamespace(
                    sandbox_id=k,
                    metadata=v["metadata"],
                    started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                    state="SandboxState.RUNNING",
                )
                for k, v in state["boxes"].items()
            ]

            class Pager:
                has_next = True

                def next_items(self):
                    self.has_next = False
                    return items

            return Pager()

        @classmethod
        def set_timeout(cls, sid, t, **kw):
            state["calls"].append(("set_timeout", sid, t))

        @classmethod
        def pause(cls, sid, **kw):
            state["boxes"][sid]["state"] = "paused"

        def get_host(self, port):
            return f"{port}-{self.sandbox_id}.e2b.app"

    Sandbox.get_info_static = Sandbox.get_info_cls

    class Template:
        @staticmethod
        def exists(name, **kw):
            return name in state["templates"]

        @staticmethod
        def build(t, name, **kw):
            state["calls"].append(("build", name, kw))
            state["templates"].add(name)

        def from_template(self, src):
            return ("from", src)

    class SandboxQuery:
        def __init__(self, metadata=None, state=None):
            self.metadata, self.state = metadata, state

    sdk = types.SimpleNamespace(
        Sandbox=Sandbox,
        SandboxQuery=SandboxQuery,
        SandboxState=types.SimpleNamespace(RUNNING="running", PAUSED="paused"),
        Template=Template,
        NotFoundException=NotFoundException,
        TimeoutException=TimeoutException,
        SandboxUnreachableException=SandboxUnreachableException,
        SandboxNotRunningException=SandboxNotRunningException,
        CommandExitException=CommandExitException,
    )
    return sdk, state


@pytest.fixture
def fake(monkeypatch):
    sdk, state = make_sdk()
    # the provider calls Sandbox.get_info(id) as a class method; the instance one answers after create
    orig = sdk.Sandbox.get_info

    def get_info(self_or_id, **kw):
        if isinstance(self_or_id, str):
            return sdk.Sandbox.get_info_cls(self_or_id, **kw)
        return orig(self_or_id)

    sdk.Sandbox.get_info = get_info
    monkeypatch.setattr(mod, "_sdk", lambda: sdk)
    monkeypatch.setattr(mod, "host_ipv4", lambda h: [] if h.startswith("nores") else ["203.0.113.7"])
    keys.remember(KEY)
    return sdk, state


def prov(**cfg):
    return mod.E2BProvider(secret=KEY, config=cfg)


def creates(state):
    return [c[1] for c in state["calls"] if c[0] == "create"]


def test_create_shapes_and_network(fake):
    _, state = fake
    p = prov()
    out = p.call("create", {"cpu": 2, "mem_gib": 0.5, "network": "none", "life_s": 900, "labels": {"allbox": "1"}})
    assert out["id"] == "sb1" and out["cpu"] == 2 and out["mem_gib"] == 0.5
    c = creates(state)[0]
    assert (
        c["template"] == "base"
        and c["timeout"] == 900
        and c["metadata"] == {"allbox": "1", "allbox-ref": c["idempotency_key"]}
    )
    assert c["allow_internet_access"] is False and c["lifecycle"]["on_timeout"] == "kill"
    assert c["api_key"] == KEY
    assert any(x[0] == "run" and "mkdir -p /work" in x[1] for x in state["calls"])
    p.call("create", {"cpu": 1, "mem_gib": 0.5, "network": "package", "hosts": ["example.org"]})
    net = creates(state)[1]["network"]
    assert "pypi.org" in net["allow_out"] and "example.org" in net["allow_out"] and net["deny_out"] == ["0.0.0.0/0"]
    p.call("create", {"cpu": 1, "mem_gib": 0.5, "network": "open"})
    assert "network" not in creates(state)[2] and "allow_internet_access" not in creates(state)[2]


def test_package_closes_the_dns_server_path(fake):
    """E2B allows all traffic to its DNS servers (8.8.8.8 by default) on a box whose allow_out names a domain:
    package sends dns_servers [] and pins the allowed names in /etc/hosts as root instead."""
    _, state = fake
    p = prov(package_hosts=["pypi.org", "*.wild.example", "nores.example"])
    p.call("create", {"cpu": 1, "mem_gib": 0.5, "network": "package"})
    net = creates(state)[0]["network"]
    assert net["dns_servers"] == [] and net["deny_out"] == ["0.0.0.0/0"]
    pins = [c for c in state["calls"] if c[0] == "run" and "/etc/hosts" in c[1]]
    assert len(pins) == 1 and pins[0][2]["user"] == "root"
    cmd = pins[0][1]
    assert "203.0.113.7 pypi.org # allbox-pin" in cmd and "wild.example" not in cmd and "nores.example" not in cmd
    assert "nameserver 127.0.0.1" in cmd and "> /etc/resolv.conf" in cmd
    # an own resolver: only it is allowed and resolv.conf points at it
    prov(package_dns_servers=["10.9.8.7"]).call("create", {"cpu": 1, "mem_gib": 0.5, "network": "package"})
    assert creates(state)[1]["network"]["dns_servers"] == ["10.9.8.7"]
    assert "nameserver 10.9.8.7" in [c for c in state["calls"] if c[0] == "run" and "/etc/hosts" in c[1]][-1][1]
    # none and open never pin
    n = len([c for c in state["calls"] if c[0] == "run" and "/etc/hosts" in c[1]])
    p.call("create", {"cpu": 1, "mem_gib": 0.5, "network": "open"})
    p.call("create", {"cpu": 1, "mem_gib": 0.5, "network": "none"})
    assert len([c for c in state["calls"] if c[0] == "run" and "/etc/hosts" in c[1]]) == n


def test_package_pin_failure_kills_the_box(fake):
    sdk, state = fake
    run = sdk.Sandbox("x").commands.__class__.run

    def failing(self, cmd, **kw):
        if "/etc/hosts" in cmd:
            raise sdk.CommandExitException(1, "", "read-only fs")
        return run(self, cmd, **kw)

    sdk.Sandbox("x").commands.__class__.run = failing
    with pytest.raises(ProviderError) as e:
        prov().call("create", {"cpu": 1, "mem_gib": 0.5, "network": "package"})
    assert "pinning package hosts failed" in str(e.value) and "read-only fs" in str(e.value)
    assert any(c[0] == "kill" for c in state["calls"])


def test_create_builds_sized_template_once(fake):
    _, state = fake
    p = prov()
    p.call("create", {"cpu": 3, "mem_gib": 3})
    p.call("create", {"cpu": 3, "mem_gib": 3})
    builds = [c for c in state["calls"] if c[0] == "build"]
    assert len(builds) == 1 and builds[0][1] == "allbox-base-3cpu-3072mb"
    assert creates(state)[1]["template"] == "allbox-base-3cpu-3072mb"
    with pytest.raises(ProviderError) as e:
        prov(build_sized=False).call("create", {"cpu": 4, "mem_gib": 4})
    assert e.value.kind == "size"


def test_exec_stream_exit_timeout(fake):
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 0.5})["id"]
    seen = []
    r = p.call("exec", {"id": sid, "cmd": "echo hi", "env": {"A": "1"}}, on_output=lambda s, d: seen.append((s, d)))
    assert r == {"exit": 0, "stdout": "hi\n", "stderr": ""} and seen == [("stdout", "hi\n")]
    assert p.call("exec", {"id": sid, "cmd": "fail"})["exit"] == 3
    r = p.call("exec", {"id": sid, "cmd": "sleep 9", "timeout_s": 1})
    assert r["exit"] == 124 and "timed out" in r["stderr"]
    with pytest.raises(ProviderError) as e:
        p.call("exec", {"id": sid, "cmd": "unreach"})
    assert e.value.kind == "outage"


def test_exec_refuses_paused_and_gone(fake):
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 0.5})["id"]
    p.call("pause", {"id": sid})
    with pytest.raises(ProviderError, match="paused"):
        p.call("exec", {"id": sid, "cmd": "true"})
    with pytest.raises(ProviderError) as e:
        p.call("exec", {"id": "nope", "cmd": "true"})
    assert e.value.kind == "gone"


def test_put_get_roundtrip(fake, tmp_path):
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 0.5})["id"]
    f = tmp_path / "a.txt"
    f.write_text("hello")
    p.call("put", {"id": sid, "local": str(f), "remote": "/work/a.txt"})
    w = [c for c in state["calls"] if c[0] == "write"][0]
    assert w[1].startswith("/tmp/allbox-") and w[2]["user"] == "user"
    p.call("get", {"id": sid, "remote": "/work/b", "local": str(tmp_path / "out"), "file": True})
    assert (tmp_path / "out").read_bytes() == b"x"
    with pytest.raises(ProviderError) as e:
        p.call("get", {"id": sid, "remote": "/nope", "local": str(tmp_path / "x")})
    assert e.value.kind == "bad_request"
    # live: a login bash on E2B exits 1 for `set -e; test -e X || exit 3`, so the check runs before set -e
    tar = [c[1] for c in state["calls"] if c[0] == "run" and "/nope" in c[1]][-1]
    assert tar.startswith("test -e /nope || exit 3; set -e;")


def test_list_filters_labels_and_destroy_gone_ok(fake):
    _, state = fake
    p = prov()
    p.call("create", {"cpu": 1, "mem_gib": 0.5, "labels": {"allbox": "1", "allbox-owner": "me"}})
    p.call("create", {"cpu": 1, "mem_gib": 0.5, "labels": {"allbox": "1", "allbox-owner": "other"}})
    p.call("create", {"cpu": 1, "mem_gib": 0.5})
    mine = p.call("list", {"labels": {"allbox-owner": "me"}})["boxes"]
    assert [b["id"] for b in mine] == ["sb1"] and mine[0]["state"] == "running"
    assert len(p.call("list", {})["boxes"]) == 3
    assert p.call("destroy", {"id": "sb1"}) == {}
    assert p.call("destroy", {"id": "sb1"}) == {}


def test_extend_url_snapshot(fake):
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 0.5})["id"]
    p.call("extend", {"id": sid, "life_s": 1200})
    assert ("set_timeout", sid, 1200) in state["calls"]
    assert p.call("url", {"id": sid, "port": 8000})["url"] == f"https://8000-{sid}.e2b.app"
    with pytest.raises(ProviderError) as e:
        p.call("extend", {"id": sid, "life_s": 0})
    assert e.value.kind == "unsupported"


def test_errors_scrubbed_and_classified(fake):
    sdk, _ = fake

    def boom(**kw):
        raise RuntimeError(f"401 Unauthorized: bad key {KEY} (Bearer {KEY})")

    sdk.Sandbox.create = staticmethod(boom)
    with pytest.raises(ProviderError) as e:
        prov().call("create", {"cpu": 1, "mem_gib": 0.5})
    assert e.value.kind == "auth" and KEY not in str(e.value)


def test_foreign_box_refused_through_client(fake, tmp_path, monkeypatch):
    """A box made outside allbox (no labels) and a box under another owner are never touched."""
    from allbox.core import Client
    from allbox.guard import Refused
    from allbox.ledger import Ledger
    from allbox.registry import Registry

    monkeypatch.setenv("ALLBOX_NO_REAPER", "1")
    _, state = fake
    reg = Registry(cfg={}, extra={"e2b": mod.E2BProvider}, secrets_override={"e2b": KEY}, scan_path=False)
    c = Client(registry=reg, ledger=Ledger(tmp_path / "ledger.jsonl"), cfg={})
    row = c.create(provider="e2b", cpu=1, mem_gib=0.5, ttl_min=10)
    foreign = prov().call("create", {"cpu": 1, "mem_gib": 0.5, "labels": {"team": "x"}})["id"]
    with pytest.raises(Refused):
        c.rm([foreign])
    with pytest.raises(Refused):
        c.exec(foreign, "true")
    # live labels changed under us: refused, never destroyed
    state["boxes"][row["id"]]["metadata"]["allbox-owner"] = "someone-else"
    with pytest.raises(Refused):
        c.rm([row["id"]])
    assert row["id"] in state["boxes"] and foreign in state["boxes"]


def test_resume_sets_timeout_to_life_left(fake, monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("ALLBOX_STATE_DIR", str(tmp_path))
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 2, "mem_gib": 0.5, "life_s": 3600})["id"]
    state["boxes"][sid]["end_at"] = datetime.now(timezone.utc) + timedelta(seconds=1000)
    p.call("pause", {"id": sid})
    state["boxes"][sid]["end_at"] = None  # E2B shows no end while paused
    p.call("resume", {"id": sid})
    conn = [c for c in state["calls"] if c[0] == "connect"][-1]
    assert 990 <= conn[2]["timeout"] <= 1000
    st = [c for c in state["calls"] if c[0] == "set_timeout"][-1]  # no end read back: set again
    assert st[1] == sid and 990 <= st[2] <= 1000
    p.call("pause", {"id": sid})
    p.call("resume", {"id": sid, "life_s": 120})  # the host's life_s wins
    assert [c for c in state["calls"] if c[0] == "connect"][-1][2]["timeout"] == 120


def test_from_snapshot_builds_no_template(fake):
    _, state = fake
    prov().call("create", {"cpu": 4, "mem_gib": 4, "from": "snap-1"})
    assert not [c for c in state["calls"] if c[0] == "build"]
    assert creates(state)[0]["template"] == "snap-1"


def test_create_sends_idempotency_key_and_keeps_box_id_on_failed_cleanup(fake):
    sdk, state = fake
    p = prov()

    def no_kill(sid, **kw):
        raise TimeoutException("kill timed out")

    sdk.Sandbox.kill = staticmethod(no_kill)
    orig_run = p.run
    p.run = lambda sb, cmd, *a, **kw: (1, "", "denied") if "mkdir" in cmd else orig_run(sb, cmd, *a, **kw)
    with pytest.raises(ProviderError) as e:
        p.call("create", {"cpu": 2, "mem_gib": 0.5, "labels": {"allbox-ref": "r1"}})
    assert creates(state)[0]["idempotency_key"] == "r1"
    assert e.value.box_id == "sb1"


def test_real_sdk_call_shapes(fake):
    """Every kwarg passed to the fake binds to the real e2b signatures (Python 3.11+ with the SDK)."""
    import inspect

    e2b = pytest.importorskip("e2b")
    from e2b.sandbox_sync.commands.command import Commands
    from e2b.sandbox_sync.filesystem.filesystem import Filesystem

    _, state = fake
    p = prov(deny_hosts=[])
    sid = p.call("create", {"cpu": 2, "mem_gib": 0.5, "network": "package", "labels": {"allbox-ref": "r"}})["id"]
    p.call("exec", {"id": sid, "cmd": "true", "cwd": "/work", "env": {"A": "1"}, "timeout_s": 5})
    for c in state["calls"]:
        if c[0] == "create":
            inspect.signature(e2b.Sandbox.create).bind(**c[1])
        elif c[0] == "run":
            inspect.signature(Commands.run).bind(None, c[1], **c[2])
        elif c[0] == "write":
            inspect.signature(Filesystem.write).bind(None, c[1], b"", **c[2])
        elif c[0] == "connect":
            inspect.signature(e2b.Sandbox.connect).bind(None, **c[2])
    inspect.signature(e2b.Sandbox.connect).bind(None, timeout=300, api_key="k")
    inspect.signature(e2b.Sandbox.set_timeout).bind(None, 300, api_key="k")
    inspect.signature(Filesystem.read).bind(None, "/x", format="bytes", user="user")
    assert "end_at" in inspect.signature(e2b.SandboxInfo).parameters


def test_destroy_waits_until_the_list_drops_the_box(fake, monkeypatch):
    """Live smoke: `ls --all` right after `rm` still listed the killed box (E2B's list lags a kill)."""
    sdk, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 0.5, "labels": {"allbox": "1", "allbox-ref": "r1"}})["id"]
    md = dict(state["boxes"][sid]["metadata"])
    lag = {"n": 2}
    real_list = sdk.Sandbox.list.__func__

    def lagging(cls, query=None, **kw):
        if sid not in state["boxes"] and lag["n"] > 0:  # killed, still listed twice
            lag["n"] -= 1
            state["boxes"][sid] = {"metadata": md, "state": "running"}
            try:
                return real_list(cls, query, **kw)
            finally:
                state["boxes"].pop(sid)
        return real_list(cls, query, **kw)

    monkeypatch.setattr(sdk.Sandbox, "list", classmethod(lagging))
    sleeps = []
    monkeypatch.setattr(type(p), "sleep", staticmethod(sleeps.append))
    assert p.call("destroy", {"id": sid}) == {}
    assert lag["n"] == 0 and sleeps == [1, 1]
    assert p.call("destroy", {"id": sid}) == {}  # gone: success, no wait


def test_create_error_without_ref_still_kills_box(fake):
    """A plug-in host (myapp) sends no allbox-ref: create adds its own, so a failed create finds its box."""
    sdk, state = fake
    orig = sdk.Sandbox.create.__func__

    def made_then_timeout(cls, **kw):
        orig(cls, **kw)
        raise TimeoutException("create timed out")

    sdk.Sandbox.create = classmethod(made_then_timeout)
    with pytest.raises(ProviderError):
        prov().call("create", {"cpu": 2, "mem_gib": 0.5, "labels": {"myapp": "1"}})
    c = creates(state)[0]
    assert c["idempotency_key"] == c["metadata"]["allbox-ref"] and len(c["idempotency_key"]) == 12
    assert any(x[0] == "kill" and x[1] == "sb1" for x in state["calls"]) and not state["boxes"]


def test_put_retry_writes_a_fresh_name(fake, tmp_path, monkeypatch):
    """Live: after a write times out, envd answers every later write to that path with "500: error opening
    file: ... permission denied", so a retry must use a new name and the unpack drops the half-written one."""
    sdk, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 0.5})["id"]
    monkeypatch.setattr(type(p), "sleep", staticmethod(lambda s: None))
    timed_out: set = set()
    orig = sdk.Sandbox.connect.__func__

    def connect(cls, sid, **kw):
        sb = orig(cls, sid, **kw)
        real = sb.files.write

        def write(path, data, **kw):
            if path in timed_out:
                raise Exception(f"500: error opening file: open {path}: permission denied")
            if not timed_out:
                timed_out.add(path)
                state["calls"].append(("write", path, kw))
                raise Exception("Request failed: error sending request: operation timed out")
            return real(path, data, **kw)

        sb.files.write = write
        return sb

    monkeypatch.setattr(sdk.Sandbox, "connect", classmethod(connect))
    f = tmp_path / "a.txt"
    f.write_text("hello")
    assert p.call("put", {"id": sid, "local": str(f), "remote": "/work/a.txt"}) == {}
    w = [c[1] for c in state["calls"] if c[0] == "write"]
    assert len(w) == 2 and w[0] != w[1] and all(x.startswith("/tmp/allbox-") for x in w)
    unpack = [c[1] for c in state["calls"] if c[0] == "run"][-1]
    assert w[1] in unpack and unpack.endswith(f"rm -f {w[0]} || true")
