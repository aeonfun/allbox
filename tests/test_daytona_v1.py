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
    state = {"boxes": {}, "calls": [], "files": {}, "n": 0, "snaps": {}}

    class Snap:
        def __init__(self, name):
            rec = state["snaps"][name]
            self.name, self.state, self.created_at = name, rec["state"], "2026-12-09T00:00:00Z"
            self.cpu, self.mem, self.disk = rec["size"]

    class Snapshots:
        def get(self, name):
            if name not in state["snaps"]:
                raise Exception(f"DaytonaNotFoundError: Snapshot {name} not found")
            state["snaps"][name]["gets"] = state["snaps"][name].get("gets", 0) + 1
            return Snap(name)

        def delete(self, snap):
            state["calls"].append(("dsnap", snap.name))
            if state["snaps"][snap.name]["state"] not in ("pending", "snapshotting"):
                state["snaps"].pop(snap.name)

        def list(self, page=1, limit=100):
            names = sorted(state["snaps"])
            items = [Snap(n) for n in names[(page - 1) * 2 : page * 2]]  # 2 a page, so paging is walked
            return types.SimpleNamespace(items=items, total_pages=max(1, (len(names) + 1) // 2))

    class SandboxApi:
        def __init__(self, box):
            self.box = box

        def create_sandbox_snapshot(self, sid, model):
            state["calls"].append(("snap_start", model["name"]))
            state["snaps"][model["name"]] = {"state": "pending", "size": self.box.rec["size"]}
            self.box.rec["state"] = "snapshotting"

    class Process:
        def __init__(self, box):
            self.box = box

        def exec(self, cmd, timeout=None, **kw):
            state["calls"].append(("exec", cmd))
            if "C:%s" in cmd:  # a detached poll: done at once with fixed output
                out = base64.b64encode(b"hi\n").decode() if "+$((0+1))" in cmd.split("/out")[0] else ""
                code = 3 if "/nope" in self.box.get("last", "") else self.box["code"]
                return types.SimpleNamespace(exit_code=0, result=f"C:{code}\nO:{out}\nE:\n")
            if "mktemp -d /tmp/allbox-env" in cmd:
                return types.SimpleNamespace(exit_code=0, result="/tmp/allbox-env.Fake1234\n")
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
            self.updated_at = "2026-01-01T01:00:00Z"
            self.process = Process(rec)
            self.fs = FS()
            if state.get("raw_api", True):
                self._sandbox_api = SandboxApi(self)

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

        def create_snapshot(self, name, timeout=None):
            state["calls"].append(("snap", name))
            state["snaps"][name] = {"state": "active", "size": self.rec["size"]}

    class Daytona:
        def __init__(self, cfg):
            state["calls"].append(("client", cfg))
            self.snapshot = Snapshots()

        def create(self, params, timeout=None):
            state["calls"].append(("create", params))
            state["n"] += 1
            sid = f"dt{state['n']}"
            res = params.get("resources")
            size = (res["cpu"], res["memory"], res["disk"]) if res else (1, 1, 3)
            if params.get("snapshot") in state["snaps"]:  # a snapshot box is the snapshot's size
                size = state["snaps"][params["snapshot"]]["size"]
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
        Image=types.SimpleNamespace(
            base=lambda ref: types.SimpleNamespace(dockerfile_commands=lambda cmds: ("layered", ref, tuple(cmds)))
        ),
        ListSandboxesQuery=lambda labels=None: {"labels": labels},
        SessionExecuteRequest=lambda **kw: kw,
    )
    return sdk, state


@pytest.fixture
def fake(monkeypatch):
    return install_fake(monkeypatch)


def install_fake(monkeypatch):
    sdk, state = make_sdk()
    monkeypatch.setattr(mod, "_sdk", lambda: sdk)
    monkeypatch.setattr(mod, "_snapshot_request", lambda: dict)
    monkeypatch.setattr(
        mod, "_v1_client", lambda s, u, t: sdk.Daytona(sdk.DaytonaConfig(api_key=s, api_url=u, target=t))
    )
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
    assert c["labels"] == {"allbox": "1", "allbox-ref": c["labels"]["allbox-ref"]} and "image" not in c
    assert c["auto_delete_interval"] == -1 and "ephemeral" not in c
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
    r = p.call("exec", {"id": sid, "cmd": "echo sync", "timeout_s": 30, "env": {"A": "b c s3cr3t"}})
    assert r["exit"] == 0 and r["stdout"] == "sync\n"
    assert state["files"]["/tmp/allbox-env.Fake1234/env"] == b"export A='b c s3cr3t'\n"
    assert not any("s3cr3t" in str(c[1]) for c in state["calls"] if c[0] in ("exec", "session_cmd"))
    assert any(". /tmp/allbox-env.Fake1234/env" in c[1] for c in state["calls"] if c[0] == "exec")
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
    assert e.value.kind == "bad_request"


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
    state["raw_api"] = False  # an SDK with no raw snapshot request: the save runs in this call
    snap = p.call("snapshot", {"id": sid})
    assert snap["snapshot"].startswith("allbox-snap-") and snap["ready"] is True
    p.call("drop_snapshot", {"snapshot": snap["snapshot"]})
    assert snap["snapshot"] not in state["snaps"]


def test_error_scrubbed(fake):
    sdk, _ = fake

    def boom(self, params, timeout=None):
        raise Exception(f"401 Unauthorized for key {KEY}")

    sdk.Daytona.create = boom
    with pytest.raises(ProviderError) as e:
        prov().call("create", {"cpu": 1, "mem_gib": 1})
    assert e.value.kind == "auth" and KEY not in str(e.value)


def test_error_and_build_failed_boxes_listed_and_deleted(fake):
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": {"allbox-ref": "r1"}})["id"]
    state["boxes"][sid]["state"] = "error"
    got = p.call("list", {"labels": {"allbox-ref": "r1"}})["boxes"]
    assert [(b["id"], b["state"]) for b in got] == [(sid, "error")]
    p.call("destroy", {"id": sid})
    assert ("delete", sid) in state["calls"] and sid not in state["boxes"]


def test_failed_create_cleanup_failure_keeps_box_id(fake):
    sdk, state = fake

    def no_delete(self, sb, timeout=None, wait=False):
        raise Exception("503 Service Unavailable")

    p = prov()
    orig = sdk.Daytona.create

    def bad_mkwork(self, params, timeout=None):
        sb = orig(self, params, timeout)
        sb.rec["code"] = 1
        sb.process.exec = lambda cmd, timeout=None, **kw: types.SimpleNamespace(exit_code=1, result="denied")
        return sb

    sdk.Daytona.create = bad_mkwork
    sdk.Daytona.delete = no_delete
    with pytest.raises(ProviderError) as e:
        p.call("create", {"cpu": 1, "mem_gib": 1})
    assert e.value.box_id == "dt1" and "cleanup of box dt1 failed" in str(e.value)


def test_create_timeout_finds_and_deletes_box_by_ref(fake):
    sdk, state = fake
    orig = sdk.Daytona.create

    def made_then_timeout(self, params, timeout=None):
        orig(self, params, timeout)
        raise Exception("Sandbox failed to start within the timeout period")

    sdk.Daytona.create = made_then_timeout
    with pytest.raises(ProviderError):
        prov().call("create", {"cpu": 1, "mem_gib": 1, "labels": {"allbox-ref": "r9"}})
    assert ("delete", "dt1") in state["calls"] and not state["boxes"]


def test_tier_max_raises_caps():
    p = mod.DaytonaProvider(secret="", config={"platform": "v1", "tier_max": {"cpu": 16, "mem_gib": 32}})
    c = p.capabilities()
    assert (c.max_cpu, c.max_mem_gib, c.max_disk_gib) == (16, 32, mod.CAPS_V1.max_disk_gib)


def test_real_sdk_v0_client_and_call_shapes():
    """The real 2.x SDK: the v0 client builds through the root client, and the calls made here fit it."""
    import inspect

    daytona = pytest.importorskip("daytona")
    if mod._is_0x(daytona):
        pytest.skip("0.x SDK")
    pytest.importorskip("daytona.v0")
    from daytona.v0._sync.filesystem import FileSystem
    from daytona.v0._sync.process import Process

    c = mod._v1_client("x", mod.DEFAULT_API_URL, "us")
    inspect.signature(c.create).bind({}, timeout=1.0)
    inspect.signature(c.delete).bind(object(), timeout=120, wait=True)
    inspect.signature(c.list).bind(object())
    inspect.signature(Process.exec).bind(None, "sh -c true", timeout=30)
    inspect.signature(Process.execute_session_command).bind(None, "s", object(), timeout=30)
    inspect.signature(Process.delete_session).bind(None, "s", request_timeout=30)
    inspect.signature(Process.create_session).bind(None, "s", request_timeout=30)
    inspect.signature(FileSystem.upload_file).bind(None, b"x", "/tmp/x")
    v0 = mod._sdk()
    for cls, kw in (
        (
            v0.CreateSandboxFromImageParams,
            {
                "image",
                "os_user",
                "resources",
                "labels",
                "auto_stop_interval",
                "auto_delete_interval",
                "ttl_minutes",
                "name",
                "network_block_all",
                "domain_allow_list",
            },
        ),
        (v0.CreateSandboxFromSnapshotParams, {"snapshot", "labels", "ttl_minutes", "network_block_all"}),
    ):
        assert kw <= set(cls.model_fields)
    with pytest.raises(ProviderError) as e:
        mod._v1_client("x", "https://daytona.example/api", "us")
    assert e.value.kind == "unsupported"


def test_put_uses_cache_and_put_never(fake, tmp_path):
    import io as _io
    import tarfile

    _, state = fake
    p = prov(put_never=[".nimrod/host"])
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    src = tmp_path / "ws"
    (src / ".nimrod" / "host").mkdir(parents=True)
    (src / ".nimrod" / "host" / "known.json").write_text("secret")
    (src / "a.txt").write_text("a")
    cache = tmp_path / "cache"
    p.call("put", {"id": sid, "local": str(src), "remote": "/work", "cache": str(cache), "cache_keep": 2})
    tgzs = list(cache.glob("*.tgz"))
    written = list(state["files"].values())[-1]
    assert len(tgzs) == 1 and written == tgzs[0].read_bytes()
    names = tarfile.open(fileobj=_io.BytesIO(written)).getnames()
    assert "a.txt" in names and not any("host" in n for n in names)
    with pytest.raises(ProviderError) as e:
        p.call("put", {"id": sid, "local": str(src / ".nimrod" / "host" / "known.json"), "remote": "/work/k"})
    assert e.value.kind == "bad_request"


def test_create_timeout_without_ref_still_deletes_box(fake):
    """A plug-in host (nimrod) sends no allbox-ref: create adds its own, so a timed-out create finds its box."""
    sdk, state = fake
    orig = sdk.Daytona.create

    def made_then_timeout(self, params, timeout=None):
        orig(self, params, timeout)
        raise Exception("Sandbox failed to start within the timeout period")

    sdk.Daytona.create = made_then_timeout
    with pytest.raises(ProviderError):
        prov().call("create", {"cpu": 1, "mem_gib": 1, "labels": {"nimrod": "1", "case": "c1"}})
    assert ("delete", "dt1") in state["calls"] and not state["boxes"]
    labels = creates(state)[0]["labels"]
    assert labels["nimrod"] == "1" and len(labels["allbox-ref"]) == 12


def test_create_answers_whole_sizes_as_ints(fake):
    import json

    sdk, _ = fake
    orig = sdk.Daytona.create

    def float_sizes(self, params, timeout=None):
        sb = orig(self, params, timeout)
        sb.cpu, sb.memory, sb.disk = 2.0, 4.0, 3.0
        return sb

    sdk.Daytona.create = float_sizes
    out = prov().call("create", {"cpu": 2, "mem_gib": 4})
    assert json.dumps(out) == '{"id": "dt1", "cpu": 2, "mem_gib": 4, "disk_gib": 3}'


def test_ephemeral_option_creates_ephemeral_boxes(fake):
    _, state = fake
    p = prov(ephemeral=True)
    p.call("create", {"cpu": 1, "mem_gib": 1})
    p.call("create", {"cpu": 2, "mem_gib": 4})
    for c in creates(state):
        assert c["ephemeral"] is True and "auto_delete_interval" not in c
    caps = p.capabilities()
    assert not caps.pause and "pause" not in caps.ops and "resume" not in caps.ops
    for op in ("pause", "resume"):
        with pytest.raises(ProviderError) as e:
            p.call(op, {"id": "dt1"})
        assert e.value.kind == "unsupported"
    assert prov().capabilities().pause and "pause" in mod.CAPS_V1.ops


def test_ephemeral_stopped_box_is_gone(fake, tmp_path):
    _, state = fake
    p = prov(ephemeral=True)
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    for st in ("stopping", "stopped", "archived", "destroying"):
        state["boxes"][sid]["state"] = st
        for op, req in (
            ("exec", {"id": sid, "cmd": "true"}),
            ("put", {"id": sid, "local": str(tmp_path), "remote": "/work"}),
            ("get", {"id": sid, "remote": "/work", "local": str(tmp_path / "o")}),
        ):
            with pytest.raises(ProviderError) as e:
                p.call(op, req)
            assert e.value.kind == "gone", (st, op)
    state["boxes"][sid]["state"] = "stopped"  # destroy still deletes it (Daytona may not have yet)
    assert p.call("destroy", {"id": sid}) == {} and ("delete", sid) in state["calls"]
    assert p.call("destroy", {"id": sid}) == {}


def test_not_ephemeral_stopped_box_resumes_and_deleting_box_is_gone(fake):
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    p.call("pause", {"id": sid})
    assert state["boxes"][sid]["state"] == "stopped"
    p.call("resume", {"id": sid})
    assert p.call("exec", {"id": sid, "cmd": "echo sync", "timeout_s": 30})["exit"] == 0
    state["boxes"][sid]["state"] = "destroying"
    with pytest.raises(ProviderError) as e:
        p.call("exec", {"id": sid, "cmd": "true"})
    assert e.value.kind == "gone"
