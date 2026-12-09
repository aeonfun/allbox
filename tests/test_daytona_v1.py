"""daytona provider, older platform (options.platform = v1), with a fake 0.x SDK: request shapes, label filtering, network read back, exec paths, scrubbing."""

from __future__ import annotations

import base64
import types

import pytest

from allbox import keys
from allbox.contract import ProviderError
from allbox.providers import daytona as mod

KEY = "dtn_" + "f00dfeedcafe1234beef"


class Params(dict):
    def __init__(self, **kw):
        super().__init__(**kw)


def make_sdk():
    state = {"boxes": {}, "calls": [], "files": {}, "n": 0}

    class Process:
        def __init__(self, box):
            self.box = box

        def exec(self, cmd, timeout=None, **kw):
            state["calls"].append(("exec", cmd))
            if "C:%s" in cmd:  # a detached poll: done at once with fixed output
                out = base64.b64encode(b"hi\n").decode() if "+$((0+1))" in cmd.split("/out")[0] else ""
                code = 3 if "/nope" in self.box.get("last", "") else self.box["code"]
                return types.SimpleNamespace(exit_code=0, result=f"C:{code}\nO:{out}\nE:\n")
            if "test -e" in cmd and "/nope" in cmd:
                return types.SimpleNamespace(exit_code=3, result="")
            return types.SimpleNamespace(exit_code=0, result="sync\n")

        def create_session(self, sid, **kw):
            state["calls"].append(("session", sid))

        def execute_session_command(self, sid, req, **kw):
            state["calls"].append(("session_cmd", req))
            self.box["last"] = req["command"]

        def delete_session(self, sid, **kw):
            pass

    class FS:
        def upload_file(self, data, path):
            state["files"][path] = data

        def download_file(self, path):
            return b"x"

    class Box:
        def __init__(self, sid, rec):
            self.id = sid
            self.rec = rec
            self.labels = rec["labels"]
            self.state = rec["state"]
            self.cpu, self.memory, self.disk = rec["size"]
            self.created_at = "2026-01-01T00:00:00Z"
            self.network_block_all = rec.get("block")
            self.domain_allow_list = rec.get("domains")
            self.network_allow_list = rec.get("cidrs")
            self.process = Process(rec)
            self.fs = FS()

        def update_network_settings(self, **kw):
            state["calls"].append(("net", kw))
            if "network_block_all" in kw:
                self.rec["block"] = kw["network_block_all"]
            if "domain_allow_list" in kw:
                self.rec["domains"] = kw["domain_allow_list"]

        def set_ttl(self, m):
            state["calls"].append(("ttl", m))

        def stop(self, timeout=None):
            self.rec["state"] = "stopped"

        def start(self, timeout=None):
            self.rec["state"] = "started"

        def create_signed_preview_url(self, port, expires_in_seconds=None):
            return types.SimpleNamespace(url=f"https://{port}-{self.id}.proxy.example/?t=signed")

        def create_snapshot(self, name):
            state["calls"].append(("snap", name))

    class Daytona:
        def __init__(self, cfg):
            state["calls"].append(("client", cfg))
            self.snapshot = types.SimpleNamespace(get=lambda n: n, delete=lambda s: state["calls"].append(("dsnap", s)))

        def create(self, params, timeout=None):
            state["calls"].append(("create", params))
            state["n"] += 1
            sid = f"dt{state['n']}"
            res = params.get("resources")
            size = (res["cpu"], res["memory"], res["disk"]) if res else (1, 1, 3)
            state["boxes"][sid] = {"labels": params["labels"], "state": "started", "size": size, "code": 0}
            return Box(sid, state["boxes"][sid])

        def get(self, sid):
            if sid not in state["boxes"]:
                raise Exception(f"DaytonaNotFoundError: Sandbox with ID or name {sid} not found")
            return Box(sid, state["boxes"][sid])

        def delete(self, sb, timeout=None, wait=False):
            state["calls"].append(("delete", sb.id))
            state["boxes"].pop(sb.id, None)

        def list(self, q):
            state["calls"].append(("list", q))
            return [Box(k, v) for k, v in state["boxes"].items()]

    sdk = types.SimpleNamespace(
        Daytona=Daytona,
        DaytonaConfig=lambda **kw: kw,
        CreateSandboxFromSnapshotParams=Params,
        CreateSandboxFromImageParams=Params,
        Resources=lambda **kw: kw,
        ListSandboxesQuery=lambda labels=None: {"labels": labels},
        SessionExecuteRequest=lambda **kw: kw,
    )
    return sdk, state


@pytest.fixture
def fake(monkeypatch):
    sdk, state = make_sdk()
    monkeypatch.setattr(mod, "_sdk", lambda: sdk)
    keys.remember(KEY)
    return sdk, state


def prov(**cfg):
    p = mod.DaytonaProvider(secret=KEY, config={"platform": "v1", **cfg})
    assert isinstance(p, mod.DaytonaV1)
    p.sleep = lambda s: None
    return p


def creates(state):
    return [c[1] for c in state["calls"] if c[0] == "create"]


def test_create_shapes(fake):
    _, state = fake
    p = prov()
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "network": "none", "life_s": 610, "labels": {"allbox": "1"}})
    assert out == {"id": "dt1", "cpu": 1, "mem_gib": 1, "disk_gib": 3}
    c = creates(state)[0]
    assert c["ttl_minutes"] == 11 and c["auto_stop_interval"] == 0 and c["network_block_all"] is True
    assert c["labels"] == {"allbox": "1"} and "image" not in c
    cfg = [x[1] for x in state["calls"] if x[0] == "client"][0]
    assert cfg["api_key"] == KEY and cfg["api_url"] == mod.DEFAULT_API_URL
    p.call("create", {"cpu": 2, "mem_gib": 4, "network": "package", "hosts": ["example.org"]})
    c = creates(state)[1]
    assert c["image"] == mod.DEFAULT_IMAGE and c["resources"] == {"cpu": 2, "memory": 4, "disk": 3}
    assert "pypi.org" in c["domain_allow_list"].split(",") and "example.org" in c["domain_allow_list"]


def test_exec_sync_and_streamed(fake):
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    r = p.call("exec", {"id": sid, "cmd": "echo sync", "timeout_s": 30, "env": {"A": "b c"}})
    assert r["exit"] == 0 and r["stdout"] == "sync\n"
    assert any("export A=" in c[1] and "b c" in c[1] for c in state["calls"] if c[0] == "exec")
    seen = []
    r = p.call("exec", {"id": sid, "cmd": "echo hi", "timeout_s": 600}, on_output=lambda s, d: seen.append((s, d)))
    assert r["stdout"] == "hi\n" and seen == [("stdout", "hi\n")]
    assert any(c[0] == "session_cmd" and c[1]["run_async"] for c in state["calls"])
    state["boxes"][sid]["code"] = 124
    r = p.call("exec", {"id": sid, "cmd": "sleep 999", "timeout_s": 600}, on_output=lambda s, d: None)
    assert r["exit"] == 124 and "timed out" in r["stderr"]


def test_put_get(fake, tmp_path):
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    d = tmp_path / "src"
    (d / ".git").mkdir(parents=True)
    (d / "a.txt").write_text("a")
    (d / ".git" / "x").write_text("x")
    p.call("put", {"id": sid, "local": str(d), "remote": "/work", "skip": [".git"]})
    import io as _io
    import tarfile

    data = list(state["files"].values())[0]
    names = tarfile.open(fileobj=_io.BytesIO(data)).getnames()
    assert "a.txt" in names and not any(n.startswith(".git") for n in names)
    with pytest.raises(ProviderError) as e:
        p.call("get", {"id": sid, "remote": "/nope", "local": str(tmp_path / "o")})
    assert e.value.kind == "gone"


def test_list_filter_destroy_gone(fake):
    p = prov()
    p.call("create", {"cpu": 1, "mem_gib": 1, "labels": {"allbox-ref": "r1"}})
    p.call("create", {"cpu": 1, "mem_gib": 1, "labels": {"allbox-ref": "r2"}})
    got = p.call("list", {"labels": {"allbox-ref": "r1"}})["boxes"]
    assert [b["id"] for b in got] == ["dt1"]
    assert p.call("destroy", {"id": "dt1"}) == {} and p.call("destroy", {"id": "dt1"}) == {}
    with pytest.raises(ProviderError) as e:
        p.call("exec", {"id": "dt1", "cmd": "true"})
    assert e.value.kind == "gone"


def test_network_read_back(fake):
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    assert p.call("network", {"id": sid, "network": "none"}) == {}
    assert p.call("network", {"id": sid, "network": "open"}) == {}
    state["boxes"][sid]["cidrs"] = "10.0.0.0/8"  # a CIDR allow list widens any mode: refused
    with pytest.raises(ProviderError, match="did not take"):
        p.call("network", {"id": sid, "network": "none"})


def test_extend_pause_url_snapshot(fake):
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    p.call("extend", {"id": sid, "life_s": 600})
    assert [c for c in state["calls"] if c[0] == "ttl"][0][1] > 10  # counted from create
    p.call("pause", {"id": sid})
    assert state["boxes"][sid]["state"] == "stopped"
    p.call("resume", {"id": sid})
    assert "signed" in p.call("url", {"id": sid, "port": 8080})["url"]
    snap = p.call("snapshot", {"id": sid})["snapshot"]
    assert snap.startswith("allbox-snap-")
    p.call("drop_snapshot", {"snapshot": snap})


def test_error_scrubbed(fake):
    sdk, _ = fake

    def boom(self, params, timeout=None):
        raise Exception(f"401 Unauthorized for key {KEY}")

    sdk.Daytona.create = boom
    with pytest.raises(ProviderError) as e:
        prov().call("create", {"cpu": 1, "mem_gib": 1})
    assert e.value.kind == "auth" and KEY not in str(e.value)
