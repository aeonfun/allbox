"""luxor provider with a fake luxor_ai SDK: request shapes, label filtering, network modes, scrubbing."""

from __future__ import annotations

import types

import pytest

from allbox import keys
from allbox.contract import ProviderError
from allbox.providers import luxor as mod

KEY = "lx_" + "0123456789abcdef0123"


class SandboxError(Exception):
    pass


class SessionNotFoundError(SandboxError):
    pass


class SessionTerminatedError(SandboxError):
    pass


class UnauthorizedError(SandboxError):
    pass


def make_sdk():
    state = {"boxes": {}, "calls": [], "n": 0}

    class Res:
        def __init__(self, code=0, out=b"", err=b"", timed_out=False):
            self.exit_code, self.stdout, self.stderr, self.timed_out, self.signal = code, out, err, timed_out, None

    class Proc:
        def __init__(self, cmd):
            self.cmd = cmd
            self.stdout = iter([b"hi\n"])
            self.stderr = iter([b"warn\n"])

        def close_stdin(self):
            pass

        def wait(self):
            return Res(2 if "fail" in self.cmd else 0)

    class Box:
        def __init__(self, sid):
            self.id = sid
            self.rec = state["boxes"][sid]
            self.fs = types.SimpleNamespace(
                write_stream=lambda p, chunks: state["calls"].append(("write", p, b"".join(chunks))),
                read_stream=lambda p: iter([b"data"]),
            )

        @property
        def info(self):
            r = self.rec
            return types.SimpleNamespace(
                state=r["state"],
                metadata=r["metadata"],
                cpu_cores=r["cpu"],
                memory_mb=r["mem"],
                disk_size_gb=r["disk"],
                timeout_at=r.get("timeout_at"),
                paused_at=r.get("paused_at"),
                tags=tuple(r.get("tags") or ()),
            )

        def exec(self, *argv, env=None, timeout=None, user=None):
            state["calls"].append(("exec", argv, env, timeout))
            cmd = argv[-1]
            state.setdefault("users", []).append((cmd, user))
            if mod.ROOT_MARK in cmd and cmd.startswith("test -e"):
                return Res(0 if state.get("marked") else 1)
            if "sleep" in cmd:
                return Res(timed_out=True)
            if "test -e" in cmd and "/nope" in cmd:
                return Res(3)
            if "exec_code" in state:
                return Res(state["exec_code"])
            return Res(0, b"ok\n", b"")

        def start(self, *argv, **kw):
            state["calls"].append(("start", argv, kw))
            return Proc(argv[-1])

        def refresh(self):
            pass

        def terminate(self):
            self.rec["state"] = "TERMINATED"

        def update(self, **kw):
            state["calls"].append(("update", kw))
            if "tags" in kw:
                self.rec["tags"] = kw["tags"]

        def pause(self):
            self.rec["state"] = "PAUSED"

        def resume(self):
            self.rec["state"] = "RUNNING"

        def expose_port(self, port, ttl=None):
            return types.SimpleNamespace(url=f"https://x--ws.us.sb.example/{port}")

        def snapshot(self, name=None):
            return types.SimpleNamespace(id="snap-1")

    class Client:
        def __init__(self, **kw):
            state["calls"].append(("client", kw))
            self.snapshots = types.SimpleNamespace(delete=lambda s: state["calls"].append(("dsnap", s)))

        def create(self, **kw):
            state["calls"].append(("create", kw))
            state["n"] += 1
            sid = f"lx{state['n']}"
            state["boxes"][sid] = {
                "state": "RUNNING",
                "metadata": dict(kw["metadata"]),
                "cpu": kw["cpu_cores"],
                "mem": kw["memory_mb"],
                "disk": kw["disk_size_gb"],
                "tags": kw.get("tags"),
            }
            return Box(sid)

        def get(self, sid):
            if sid not in state["boxes"]:
                raise SessionNotFoundError(f"session {sid} not found")
            return Box(sid)

        def list(self, tags=None):
            state["calls"].append(("list", tags))
            return [Box(k) for k in state["boxes"]]

    errors = types.SimpleNamespace(
        SandboxError=SandboxError,
        SessionNotFoundError=SessionNotFoundError,
        SessionTerminatedError=SessionTerminatedError,
        UnauthorizedError=UnauthorizedError,
        InvalidAuthTokenError=UnauthorizedError,
        PermissionDeniedError=UnauthorizedError,
        MissingAuthTokenError=UnauthorizedError,
        QuotaExceededError=type("Q", (SandboxError,), {}),
        RateLimitedError=type("R", (SandboxError,), {}),
        InvalidResourceConfigError=type("S", (SandboxError,), {}),
        CapacityUnavailableError=type("C", (SandboxError,), {}),
        RegistryImageNotFoundError=type("I", (SandboxError,), {}),
        TemplateNotFoundError=type("T", (SandboxError,), {}),
        SnapshotNotFoundError=type("N", (SandboxError,), {}),
        ContainerImageError=type("O", (SandboxError,), {}),
    )
    return (types.SimpleNamespace(Client=Client), errors), state


@pytest.fixture
def fake(monkeypatch):
    sdk, state = make_sdk()
    monkeypatch.setattr(mod, "_sdk", lambda: sdk)
    keys.remember(KEY)
    return sdk, state


def prov(**cfg):
    return mod.LuxorProvider(secret=KEY, config=cfg)


def creates(state):
    return [c[1] for c in state["calls"] if c[0] == "create"]


def test_create_shapes_and_modes(fake):
    _, state = fake
    p = prov()
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "network": "none", "life_s": 600, "labels": {"allbox": "1"}})
    assert out == {"id": "lx1", "cpu": 1, "mem_gib": 1, "disk_gib": 5}
    c = creates(state)[0]
    assert c["allow_outbound"] is False and c["allow_inbound"] is False and c["max_duration"] == 600
    assert c["tags"] == ["allbox"] and c["metadata"]["allbox"] == "1" and "allbox-created" in c["metadata"]
    with pytest.raises(ProviderError) as e:
        p.call("create", {"cpu": 1, "mem_gib": 1, "network": "package"})
    assert e.value.kind == "unsupported"
    prov(egress_allowlist=True).call("create", {"cpu": 1, "mem_gib": 1, "network": "package", "hosts": ["*.ex.org"]})
    doms = creates(state)[1]["allow_domains"]
    assert "pypi.org" in doms and "ex.org" in doms and "**.ex.org" in doms


def test_exec_stream_timeout_paused(fake):
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    seen = []
    r = p.call("exec", {"id": sid, "cmd": "fail", "cwd": "/work"}, on_output=lambda s, d: seen.append((s, d)))
    assert r == {"exit": 2, "stdout": "hi\n", "stderr": "warn\n"} and ("stdout", "hi\n") in seen
    start = [c for c in state["calls"] if c[0] == "start"][0]
    assert start[1][:2] == ("bash", "-lc") and start[1][2].startswith("cd /work && ")
    r = p.call("exec", {"id": sid, "cmd": "sleep 9", "timeout_s": 1})
    assert r["exit"] == 124
    p.call("pause", {"id": sid})
    with pytest.raises(ProviderError, match="paused"):
        p.call("exec", {"id": sid, "cmd": "true"})


def test_exec_timeout_kills_process_group(fake):
    """A timed-out exec runs under `timeout -k`, so children it forked die too; Luxor's API timeout is later."""
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    p.call("exec", {"id": sid, "cmd": "true", "cwd": "/work", "timeout_s": 4.2})
    p.call("exec", {"id": sid, "cmd": "true", "timeout_s": 5}, on_output=lambda s, d: None)
    ex = [c for c in state["calls"] if c[0] == "exec"][-1]
    assert ex[1] == ("timeout", "-k", "10", "5", "bash", "-lc", "cd /work && true") and ex[3] == 5 + 10 + 20
    st = [c for c in state["calls"] if c[0] == "start"][-1]
    assert st[1] == ("timeout", "-k", "10", "5", "bash", "-lc", "true") and st[2]["timeout"] == 35
    # timeout's own 124 gets the same note as the API's; no timeout = plain bash, no API timeout
    state["exec_code"] = 124
    r = p.call("exec", {"id": sid, "cmd": "true", "timeout_s": 5})
    assert r["exit"] == 124 and "timed out after 5s" in r["stderr"]
    state.pop("exec_code")
    p.call("exec", {"id": sid, "cmd": "true", "timeout_s": 0})
    ex = [c for c in state["calls"] if c[0] == "exec"][-1]
    assert ex[1] == ("bash", "-lc", "true") and ex[3] is None


def test_put_get_under_home(fake, tmp_path):
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    f = tmp_path / "a.txt"
    f.write_text("hello")
    p.call("put", {"id": sid, "local": str(f), "remote": "/work/a.txt"})
    w = [c for c in state["calls"] if c[0] == "write"][0]
    assert w[1].startswith("/home/tenki/.allbox-") and w[2]
    p.call("get", {"id": sid, "remote": "/home/tenki/x", "local": str(tmp_path / "o"), "file": True})
    assert (tmp_path / "o").read_bytes() == b"data"
    with pytest.raises(ProviderError) as e:
        p.call("get", {"id": sid, "remote": "/nope", "local": str(tmp_path / "x")})
    assert e.value.kind == "bad_request"


def test_list_destroy_extend(fake):
    _, state = fake
    p = prov()
    p.call("create", {"cpu": 1, "mem_gib": 1, "labels": {"allbox-ref": "a"}})
    p.call("create", {"cpu": 1, "mem_gib": 1, "labels": {"allbox-ref": "b"}})
    got = p.call("list", {"labels": {"allbox-ref": "a"}})["boxes"]
    assert [b["id"] for b in got] == ["lx1"] and "allbox-created" not in got[0]["labels"]
    p.call("extend", {"id": "lx1", "life_s": 900})
    assert ("update", {"sticky": False, "max_duration": 900}) in state["calls"]
    assert p.call("destroy", {"id": "lx1"}) == {} and p.call("destroy", {"id": "lx1"}) == {}
    assert p.call("destroy", {"id": "nope"}) == {}
    assert [b["id"] for b in p.call("list", {})["boxes"]] == ["lx2"]
    assert p.call("url", {"id": "lx2", "port": 80})["url"].startswith("https://")
    assert p.call("snapshot", {"id": "lx2"}) == {"snapshot": "snap-1"}


def test_auth_error_scrubbed(fake):
    sdk, _ = fake

    def boom(self, **kw):
        raise UnauthorizedError(f"sandbox: unauthorized ({KEY})")

    sdk[0].Client.create = boom
    with pytest.raises(ProviderError) as e:
        prov().call("create", {"cpu": 1, "mem_gib": 1})
    assert e.value.kind == "auth" and KEY not in str(e.value)


def test_ttl_is_reaper_owned_and_retention_clamped(fake):
    _, state = fake
    assert prov().capabilities().native_ttl is False  # max_duration only pauses
    prov(pause_retention_s=0).call("create", {"cpu": 1, "mem_gib": 1, "life_s": 600})
    prov().call("create", {"cpu": 1, "mem_gib": 1, "life_s": 600})
    prov(pause_retention_s=10**9).call("create", {"cpu": 1, "mem_gib": 1, "life_s": 600})
    assert [c["pause_retention"] for c in creates(state)] == [60, 600, 86400]


def test_destroy_terminates_a_box_paused_at_max_duration(fake):
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    state["boxes"][sid]["state"] = "PAUSED"
    assert p.call("destroy", {"id": sid}) == {}
    assert state["boxes"][sid]["state"] == "TERMINATED"


def test_paused_past_life_is_gone_inside_life_is_other(fake):
    """Luxor pauses a box at max_duration: past its life that is an expired box (gone), not a provider fault."""
    from datetime import datetime, timedelta, timezone

    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1, "life_s": 1200})["id"]
    md = state["boxes"][sid]["metadata"]
    assert md["allbox-life"] == "1200" and creates(state)[0]["max_duration"] == 1200
    assert p.call("list", {})["boxes"][0]["labels"].get("allbox-life") is None
    rec = state["boxes"][sid]
    now = datetime.now(timezone.utc)

    # the SDK's timeout_at: paused at (or after) it = Luxor's own pause at max_duration
    rec.update(state="PAUSED", timeout_at=now - timedelta(seconds=60), paused_at=now - timedelta(seconds=60))
    with pytest.raises(ProviderError) as e:
        p.call("exec", {"id": sid, "cmd": "true"})
    assert e.value.kind == "gone" and "life ended" in str(e.value)

    # a user pause well inside the life stays other
    rec.update(timeout_at=now + timedelta(seconds=600), paused_at=now - timedelta(seconds=30))
    with pytest.raises(ProviderError) as e:
        p.call("exec", {"id": sid, "cmd": "true"})
    assert e.value.kind == "other" and "resume it first" in str(e.value)

    # no timeout_at: the create time and life_s labels decide (born 1201 s ago with a 1200 s life)
    rec.update(timeout_at=None, paused_at=None)
    md["allbox-created"] = (now - timedelta(seconds=1201)).isoformat(timespec="seconds")
    with pytest.raises(ProviderError) as e:
        p.call("put", {"id": sid, "path": "/work/x", "data": ""})
    assert e.value.kind == "gone"
    md["allbox-created"] = (now - timedelta(seconds=300)).isoformat(timespec="seconds")
    with pytest.raises(ProviderError) as e:
        p.call("exec", {"id": sid, "cmd": "true"})
    assert e.value.kind == "other"

    # a box with no life label and no timeout_at (made before this change) stays other
    del md["allbox-life"]
    md["allbox-created"] = (now - timedelta(days=1)).isoformat(timespec="seconds")
    with pytest.raises(ProviderError) as e:
        p.call("exec", {"id": sid, "cmd": "true"})
    assert e.value.kind == "other"


def test_failed_create_cleanup_keeps_box_id(fake, monkeypatch):
    sdk, state = fake
    box_cls = type(sdk[0].Client().create(metadata={}, cpu_cores=1, memory_mb=1024, disk_size_gb=5))
    state["boxes"].clear()

    def boom(self):
        raise SandboxError("503 Service Unavailable")

    monkeypatch.setattr(box_cls, "terminate", boom)
    monkeypatch.setattr(
        box_cls,
        "exec",
        lambda self, *a, **kw: types.SimpleNamespace(
            exit_code=1, stdout=b"", stderr=b"denied", timed_out=False, signal=None
        ),
    )
    with pytest.raises(ProviderError) as e:
        prov().call("create", {"cpu": 1, "mem_gib": 1})
    assert e.value.box_id.startswith("lx") and "cleanup of box" in str(e.value)


def test_create_timeout_finds_box_by_ref(fake, monkeypatch):
    sdk, state = fake
    cls = sdk[0].Client
    orig = cls.create

    def made_then_timeout(self, **kw):
        orig(self, **kw)
        raise SandboxError("timed out waiting for the session")

    monkeypatch.setattr(cls, "create", made_then_timeout)
    with pytest.raises(ProviderError):
        prov().call("create", {"cpu": 1, "mem_gib": 1, "labels": {"allbox-ref": "r1"}})
    assert [b["state"] for b in state["boxes"].values()] == ["TERMINATED"]


def test_real_sdk_call_shapes(fake):
    """Every kwarg passed to the fake binds to the real luxor-ai signatures."""
    import inspect

    luxor_ai = pytest.importorskip("luxor_ai")
    from tenki_sandbox.sandbox import Sandbox

    _, state = fake
    p = prov(egress_allowlist=True, api_url="https://api.example")
    sid = p.call("create", {"cpu": 2, "mem_gib": 2, "network": "package", "life_s": 600, "labels": {"a": "b"}})["id"]
    p.call("exec", {"id": sid, "cmd": "true", "cwd": "/work", "env": {"A": "1"}, "timeout_s": 5})
    p.call("exec", {"id": sid, "cmd": "true", "timeout_s": 5}, on_output=lambda s, d: None)
    p.call("extend", {"id": sid, "life_s": 600})
    for c in state["calls"]:
        if c[0] == "client":
            inspect.signature(luxor_ai.Client).bind(**c[1])
        elif c[0] == "create":
            inspect.signature(luxor_ai.Client.create).bind(None, **c[1])
        elif c[0] == "exec":
            inspect.signature(Sandbox.exec).bind(None, *c[1], env=c[2], timeout=c[3])
        elif c[0] == "start":
            inspect.signature(Sandbox.start).bind(None, *c[1], **c[2])
        elif c[0] == "update":
            inspect.signature(Sandbox.update).bind(None, **c[1])
    inspect.signature(luxor_ai.Client.list).bind(None, tags=["allbox"])
    inspect.signature(Sandbox.expose_port).bind(None, 8080, ttl=None)
    inspect.signature(Sandbox.snapshot).bind(None, name="x")


def test_create_timeout_without_ref_still_finds_box(fake, monkeypatch):
    """A plug-in host (myapp) sends no allbox-ref: create adds its own, so a timed-out create finds its box."""
    sdk, state = fake
    cls = sdk[0].Client
    orig = cls.create

    def made_then_timeout(self, **kw):
        orig(self, **kw)
        raise SandboxError("timed out waiting for the session")

    monkeypatch.setattr(cls, "create", made_then_timeout)
    with pytest.raises(ProviderError):
        prov().call("create", {"cpu": 1, "mem_gib": 1, "labels": {"myapp": "1"}})
    assert [b["state"] for b in state["boxes"].values()] == ["TERMINATED"]
