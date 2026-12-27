"""daytona provider, current platform (the default), with a fake 2.x SDK `.v2` client."""

from __future__ import annotations

import dataclasses
import io as stdio
import tarfile
import types
import warnings
from datetime import datetime, timedelta, timezone

import pytest

from allbox import keys
from allbox.contract import ProviderError
from allbox.guard import REF_LABEL, owner_labels
from allbox.providers import daytona as mod

KEY = "dtn_" + "0badc0ffee0123456789"
OWNER, REF = "a1b2c3d4e5f60718", "0f1e2d3c4b5a6978"


class NotFoundError(Exception):
    pass


class AuthenticationError(Exception):
    pass


class ServiceUnavailableError(Exception):
    pass


def ev(kind, **kw):
    return types.SimpleNamespace(type=kind, cursor=kw.pop("cursor", "c"), **kw)


def frame(channel, data):
    return ev("log", frame=types.SimpleNamespace(channel=channel, data=data))


def make_sdk():
    state = {"boxes": {}, "calls": [], "files": {}, "n": 0, "answer": None, "policy_lag": 0, "drop_stream": 0}
    state.update(snaps={}, snap_status="pending", snap_ready_after=1, images={}, pull_status="ready")
    state.update(cfg={}, upload_errors=[])

    class Handle:
        def __init__(self, argv, cwd, env):
            self.argv, self.cwd, self.env = argv, cwd, env

        def stream_logs(self, cursor=None):
            state["calls"].append(("stream", cursor))
            if state["drop_stream"]:
                state["drop_stream"] -= 1
                yield frame("stdout", "part1\n")
                raise ServiceUnavailableError("stream dropped")
            code, out, err = (state["answer"] or (lambda a: (0, "", "")))(self.argv)
            if out:
                yield frame("stdout", out)
            if err:
                yield frame("stderr", err)
            yield ev("state", result=types.SimpleNamespace(exit_code=code, signal=None))
            yield ev("eof")

        def wait(self, timeout=None):
            return types.SimpleNamespace(exit_code=0, signal=None)

        def kill(self, signal="TERM"):
            state["calls"].append(("kill", signal))

    class Box:
        def __init__(self, sid, rec):
            self.id = sid
            self.rec = rec
            self.process = types.SimpleNamespace(start=self._start)
            self.fs = types.SimpleNamespace(upload_file=self._upload, read_bytes=lambda p: state["files"][p])
            self.ports = types.SimpleNamespace(
                signed_preview_link=lambda port, expires_in_seconds=None: types.SimpleNamespace(
                    url=f"https://{port}-{sid}.example"
                )
            )

        def __getattr__(self, k):
            return self.rec[k]

        def _start(self, argv=None, cwd=None, env=None):
            state["calls"].append(("start", argv, cwd, env))
            return Handle(argv, cwd, env)

        def _upload(self, local, p):
            state["calls"].append(("upload", p, state["cfg"].get("request_timeout")))
            if state["upload_errors"]:
                raise state["upload_errors"].pop(0)
            with open(local, "rb") as f:
                state["files"][p] = f.read()

        def refresh_data(self):
            pass

        def wait(self, until="started", timeout=60):
            state["calls"].append(("wait", until))
            if isinstance(until, list):  # a pause or stop under way settles
                self.rec["state"] = {"pausing": "paused", "stopping": "stopped"}.get(
                    self.rec["state"], self.rec["state"]
                )
            else:
                self.rec["state"] = until
            return self

        def get_network_policy(self):
            pol = self.rec["policy"]
            lag = state["policy_lag"] > 0
            if lag:
                state["policy_lag"] -= 1
            return types.SimpleNamespace(
                etag="e1",
                applied=pol,
                desired_revision=2,
                applied_revision=1 if lag else 2,
                status="applied",
                error=None,
            )

        def update_network_policy(self, network_policy, if_match):
            state["calls"].append(("policy", network_policy, if_match))
            self.rec["policy"] = types.SimpleNamespace(**network_policy)

        def create_snapshot(self, name):
            state["calls"].append(("create_snapshot", self.id, name))
            state["snaps"][name] = {"status": state["snap_status"], "box": self.id}
            return types.SimpleNamespace(name=name, status=state["snap_status"])

        def pause(self, timeout=60):
            state["calls"].append(("pause", self.id))
            self.rec["state"] = "paused"

        def resume(self, timeout=60, queue_timeout_seconds=None):
            state["calls"].append(("resume", self.id))
            state["wake_wait"] = (timeout, queue_timeout_seconds)
            if state.get("wake_error"):
                raise state["wake_error"]
            self.rec["state"] = "started"

        def start(self, timeout=60, queue_timeout_seconds=None):
            state["calls"].append(("start_box", self.id))
            state["wake_wait"] = (timeout, queue_timeout_seconds)
            self.rec["state"] = "started"

        def update_lifecycle_policy(self, timeout_seconds=None, on_timeout=None):
            state["calls"].append(("lifecycle", timeout_seconds))
            if state.get("arm_from_now"):
                at = datetime.now(timezone.utc) + timedelta(seconds=timeout_seconds)
            else:  # an older server: counted from create
                at = datetime.fromisoformat(self.rec["created_at"]) + timedelta(seconds=timeout_seconds)
            self.rec["lifecycle_policy"] = types.SimpleNamespace(on_timeout=on_timeout, timeout_at=at)
            return types.SimpleNamespace(timeout_at=at)

    class Snapshots:
        def get(self, name, wait=None, timeout=None):
            if name not in state["snaps"]:
                raise NotFoundError(f"snapshot {name} not found")
            rec = state["snaps"][name]
            if rec["status"] == "pending" and state["snap_ready_after"] is not None:
                state["snap_ready_after"] -= 1
                if state["snap_ready_after"] < 0:
                    rec["status"] = "ready"
            return types.SimpleNamespace(name=name, status=rec["status"], created_at="2026-12-16T00:00:00Z")

        def delete(self, name):
            state["calls"].append(("drop", name))
            state["snaps"].pop(name, None)

        def iter(self):
            return iter(
                [types.SimpleNamespace(name=n, status=r["status"], created_at="t") for n, r in state["snaps"].items()]
            )

    class Images:
        def get(self, iid):
            if iid not in state["images"]:
                raise NotFoundError(f"image {iid} not found")
            return types.SimpleNamespace(id=iid, status=state["images"][iid])

        def pull(self, ref, region=None, timeout=None):
            state["calls"].append(("pull", ref, region))
            iid = f"img_{len(state['images']) + 1}"
            state["images"][iid] = state["pull_status"]
            return types.SimpleNamespace(id=iid, status=state["pull_status"], error="boom")

    class Client:
        snapshots = Snapshots()
        images = Images()

        def create(self, image=None, **kw):
            state["calls"].append(("create", image, kw))
            return self._add(kw)

        def create_from_snapshot(self, snap, **kw):
            state["calls"].append(("create_from_snapshot", snap, kw))
            return self._add({**kw, "network_policy": {}})

        def _add(self, kw):
            state["n"] += 1
            sid = f"sb-{state['n']}"
            res = kw.get("resources") or {"cpu": 1, "memory_mib": 1024}
            pol = kw.get("network_policy") or {}
            life = (kw.get("lifecycle_policy") or {}).get("timeout_seconds") or 3600
            state["boxes"][sid] = {
                "lifecycle_policy": types.SimpleNamespace(
                    on_timeout="delete", timeout_at=datetime.now(timezone.utc) + timedelta(seconds=life)
                ),
                "labels": dict(kw.get("labels") or {}),
                "state": "creating",
                "cpu": res["cpu"],
                "memory_mib": res["memory_mib"],
                "disk_mib": res.get("disk_mib", 10240),
                "created_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
                "policy": types.SimpleNamespace(
                    block_all=pol.get("block_all", False),
                    allow_cidrs=pol.get("allow_cidrs") or [],
                    allow_domains=pol.get("allow_domains"),
                ),
            }
            return Box(sid, state["boxes"][sid])

        def get(self, sid):
            if sid not in state["boxes"]:
                raise NotFoundError(f"sandbox {sid} not found")
            return Box(sid, state["boxes"][sid])

        def delete(self, sid, timeout=60):
            state["calls"].append(("delete", sid))
            state["boxes"][sid]["state"] = "destroyed"

        def iter(self):
            return iter([Box(s, r) for s, r in state["boxes"].items()])

    class Daytona:
        def __init__(self, cfg):
            assert cfg["api_key"] == KEY
            state["cfg"] = cfg
            self.v2 = Client()

    root = types.SimpleNamespace(Daytona=Daytona, DaytonaConfig=lambda **kw: kw)
    v2 = types.SimpleNamespace(Resources=lambda **kw: kw)
    return types.SimpleNamespace(root=root, v2=v2), state


@pytest.fixture
def fake(monkeypatch):
    sdk, state = make_sdk()
    monkeypatch.setattr(mod, "_sdk2", lambda: sdk)
    keys.remember(KEY)
    return state


def prov(**cfg):
    p = mod.DaytonaProvider(secret=KEY, config=cfg)
    p.sleep = lambda s: None
    return p


def create_req(**kw):
    req = {"name": "allbox-x", "cpu": 1, "mem_gib": 1, "network": "open", "life_s": 1800}
    req["labels"] = {"team": "a", **owner_labels(OWNER, REF)}
    req.update(kw)
    return req


def test_platform_choice():
    assert isinstance(mod.DaytonaProvider(KEY, {}), mod.DaytonaV2)
    assert isinstance(mod.DaytonaProvider(KEY, {"platform": "v1"}), mod.DaytonaV1)
    assert isinstance(mod.DaytonaProvider(KEY, {"api_url": "https://app.daytona.io/api"}), mod.DaytonaV1)
    assert isinstance(mod.DaytonaProvider(KEY, {"api_url": "https://api.daytona.com"}), mod.DaytonaV2)
    assert mod.DaytonaProvider(KEY, {}).capabilities().max_cpu == 32
    assert "pause" not in mod.DaytonaProvider(KEY, {}).capabilities().ops
    assert "pause" in mod.DaytonaProvider(KEY, {"platform": "v1"}).capabilities().ops
    with pytest.raises(ProviderError):
        mod.platform({"platform": "v9"})


def test_create_shape(fake):
    out = prov().call("create", create_req(cpu=3, mem_gib=2, disk_gib=8))
    _, image, kw = fake["calls"][0]
    assert image == "python-3.12-slim"
    assert kw["resources"] == {"cpu": 2, "memory_mib": 2048, "disk_mib": 8192}  # cores, MiB
    assert kw["lifecycle_policy"] == {"timeout_seconds": 1800, "on_timeout": "delete"}
    assert kw["labels"][REF_LABEL] == REF and kw["idempotency_key"] == REF
    assert kw["region"] == "us" and "network_policy" not in kw
    assert out == {"id": "sb-1", "cpu": 4, "mem_gib": 2, "disk_gib": 8}
    starts = [c for c in fake["calls"] if c[0] == "start"]
    assert starts[0][1][:4] == ["timeout", "-k", "5", "60"] and mod.io.MKWORK in starts[0][1][-1]


def test_create_none_and_package_read_back(fake):
    fake["policy_lag"] = 2
    prov().call("create", create_req(network="none"))
    assert fake["calls"][0][2]["network_policy"]["block_all"] is True
    prov(package_hosts=["pypi.org"]).call("create", create_req(network="package", hosts=["*.npmjs.org"]))
    pol = [c for c in fake["calls"] if c[0] == "create"][1][2]["network_policy"]
    assert pol == {"block_all": True, "allow_cidrs": [], "allow_domains": ["pypi.org", "*.npmjs.org"]}


def test_create_deletes_box_when_policy_not_applied(fake, monkeypatch):
    p = prov()
    monkeypatch.setattr(mod, "_policy_mode", lambda got, want: False)
    p.clock = iter(range(0, 1000, 30)).__next__
    with pytest.raises(ProviderError):
        p.call("create", create_req(network="none"))
    assert ("delete", "sb-1") in fake["calls"]


SNAP = "allbox-snap-inst0001-fold0001-sb100000-0a1b2c3d"


def test_create_from_snapshot(fake):
    fake["snaps"][SNAP] = {"status": "ready"}
    prov().call("create", create_req(**{"from": SNAP}))
    made = [c for c in fake["calls"] if c[0] == "create_from_snapshot"]
    assert made[0][1] == SNAP and "user" not in made[0][2] and "resources" not in made[0][2]


def test_create_from_snapshot_checks_first(fake):
    fake["snaps"][SNAP] = {"status": "pending"}
    for name, kind in (("snap-1", "image"), (SNAP, "image"), ("allbox-snap-nope", "image")):
        with pytest.raises(ProviderError) as e:
            prov().call("create", create_req(**{"from": name}))
        assert e.value.kind == kind
    fake["snaps"][SNAP] = {"status": "ready"}
    with pytest.raises(ProviderError, match="not this install"):
        prov().call("create", create_req(**{"from": SNAP}, labels={"install": "other123"}))
    assert not [c for c in fake["calls"] if c[0].startswith("create")]  # no box made


def test_create_from_snapshot_too_small_is_deleted(fake):
    fake["snaps"][SNAP] = {"status": "ready"}
    with pytest.raises(ProviderError) as e:
        prov().call("create", create_req(**{"from": SNAP}, cpu=8, mem_gib=16))
    assert e.value.kind == "size" and ("delete", "sb-1") in fake["calls"]


def test_create_user_persistent_cpu_max(fake):
    prov().call("create", create_req(cpu=4))
    kw = fake["calls"][0][2]
    assert kw["user"] == "root" and "persistent" not in kw and "cpu_max" not in kw["resources"]
    prov(image_user="", persistent=True, cpu_max="ask").call("create", create_req(cpu=4))
    kw = [c for c in fake["calls"] if c[0] == "create"][1][2]
    assert "user" not in kw and kw["persistent"] is True and kw["resources"]["cpu_max"] == 2
    prov(cpu_max=16).call("create", create_req(cpu=4))
    assert [c for c in fake["calls"] if c[0] == "create"][2][2]["resources"]["cpu_max"] == 8
    with pytest.raises(ProviderError):
        prov(cpu_max="lots").call("create", create_req())


def test_registry_image_imported_once(fake, tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "_images_path", lambda: tmp_path / "v2-images.json")
    prov().call("create", create_req(image="ghcr.io/foundry-rs/foundry:latest"))
    prov().call("create", create_req(image="ghcr.io/foundry-rs/foundry:latest"))
    pulls = [c for c in fake["calls"] if c[0] == "pull"]
    creates = [c for c in fake["calls"] if c[0] == "create"]
    assert len(pulls) == 1 and creates[0][1] == creates[1][1] == "img_1"
    assert pulls[0][2] is None  # a region group (`us`) is refused for an image: the server picks one
    fake["images"]["img_1"] = "failed"  # the cached image is gone bad: imported again
    prov().call("create", create_req(image="ghcr.io/foundry-rs/foundry:latest"))
    assert len([c for c in fake["calls"] if c[0] == "pull"]) == 2
    prov().call("create", create_req(image="python-3.12-slim"))  # a V2 name: no import
    assert len([c for c in fake["calls"] if c[0] == "pull"]) == 2
    prov(image_region="us-east-ash-1").call("create", create_req(image="python:3.10-slim"))
    assert [c for c in fake["calls"] if c[0] == "pull"][-1][2] == "us-east-ash-1"
    fake["pull_status"] = "failed"
    with pytest.raises(ProviderError) as e:
        prov().call("create", create_req(image="python:3.11-slim"))
    assert e.value.kind == "image"


def test_snapshot_start_wait_drop_list(fake):
    p = prov()
    sid = p.call("create", create_req())["id"]
    lab = {"install": "inst0001", "folder": "fold0001"}
    got = p.call("snapshot", {"id": sid, "start": True, "labels": lab, "tail": "0a1b2c3d"})
    name = got["snapshot"]
    assert got["ready"] is False and name == "allbox-snap-inst0001-fold0001-sb100000-0a1b2c3d"
    with pytest.raises(ProviderError, match="still saving"):
        p.call("drop_snapshot", {"snapshot": name})
    assert p.call("snapshot", {"id": sid, "snapshot": name}) == {"snapshot": name, "ready": True}
    listed = p.call("list", {"snapshots": True, "labels": {"install": "inst0001"}})["snapshots"]
    assert [s["name"] for s in listed] == [name] and listed[0]["labels"]["tail"] == "0a1b2c3d"
    assert p.call("list", {"snapshots": True, "labels": {"install": "zzzz"}})["snapshots"] == []
    assert p.call("drop_snapshot", {"snapshot": name}) == {} and name not in fake["snaps"]
    assert p.call("drop_snapshot", {"snapshot": name}) == {}  # already gone
    with pytest.raises(ProviderError):
        p.call("drop_snapshot", {"snapshot": "someone-elses"})


def test_snapshot_one_call_drops_on_failure(fake):
    p = prov(snapshot_wait_s=10)
    p.clock = iter(range(0, 1000, 3)).__next__
    sid = p.call("create", create_req())["id"]
    assert p.call("snapshot", {"id": sid})["ready"] is True
    fake["snap_status"], fake["snap_ready_after"] = "failed", None
    with pytest.raises(ProviderError):
        p.call("snapshot", {"id": sid})
    assert [c for c in fake["calls"] if c[0] == "drop"]


def test_pause_only_when_persistent(fake):
    assert "snapshot" in prov().capabilities().ops and prov().capabilities().snapshots
    assert "pause" not in prov().capabilities().ops
    with pytest.raises(ProviderError) as e:
        prov().call("pause", {"id": "sb-1"})
    assert e.value.kind == "unsupported"
    p = prov(persistent=True)
    assert {"pause", "resume"} <= set(p.capabilities().ops) and p.capabilities().pause
    sid = p.call("create", create_req())["id"]
    p.call("pause", {"id": sid})
    p.call("resume", {"id": sid})
    assert ("pause", sid) in fake["calls"] and ("resume", sid) in fake["calls"]
    assert prov(tier_max={"cpu": 64, "mem_gib": 32}).capabilities().max_cpu == 64


def test_exec_stream_timeout_cwd_env(fake):
    sb = prov().call("create", create_req())["id"]
    fake["answer"] = lambda argv: (7, "out\n", "err\n")
    got = []
    r = prov().call(
        "exec",
        {"id": sb, "cmd": "make", "cwd": "/work", "env": {"A": 1}, "timeout_s": 30},
        lambda s, d: got.append(s),
    )
    assert r == {"exit": 7, "stdout": "out\n", "stderr": "err\n"}
    start = [c for c in fake["calls"] if c[0] == "start"][-1]
    assert start[1] == ["timeout", "-k", "5", "30", "sh", "-c", "make"] and start[2] == "/work"
    assert start[3] == {"A": "1"}
    assert got == ["stdout", "stderr"]
    fake["answer"] = lambda argv: (124, "", "")
    r = prov().call("exec", {"id": sb, "cmd": "sleep 9", "timeout_s": 1})
    assert r["exit"] == 124 and "timed out" in r["stderr"]


def test_exec_resumes_dropped_stream(fake):
    sb = prov().call("create", create_req())["id"]
    fake["drop_stream"] = 1
    fake["answer"] = lambda argv: (0, "part2\n", "")
    r = prov().call("exec", {"id": sb, "cmd": "long"})
    assert r["exit"] == 0 and r["stdout"] == "part1\npart2\n"
    streams = [c for c in fake["calls"] if c[0] == "stream"]
    assert streams[-1][1] == "c"  # resumed from the last cursor


def test_put_get(fake, tmp_path):
    sb = prov().call("create", create_req())["id"]
    src = tmp_path / "d"
    (src / "s").mkdir(parents=True)
    (src / "s" / "a.txt").write_text("hi")
    prov().call("put", {"id": sb, "local": str(src), "remote": "/work/d"})
    assert any(p.startswith("/tmp/allbox-") for p in fake["files"])
    buf = stdio.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        t.add(str(src / "s"), arcname="s")

    def answer(argv):
        cmd = argv[-1]
        if cmd.startswith("set -e; test -e"):
            fake["files"][cmd.split("tar -czf ")[1].split()[0]] = buf.getvalue()
            return 0, "DIR\n", ""
        return 0, "", ""

    fake["answer"] = answer
    prov().call("get", {"id": sb, "remote": "/work/d", "local": str(tmp_path / "out")})
    assert (tmp_path / "out" / "s" / "a.txt").read_text() == "hi"
    fake["answer"] = lambda argv: (3, "", "")
    with pytest.raises(ProviderError) as e:
        prov().call("get", {"id": sb, "remote": "/nope", "local": str(tmp_path / "x")})
    assert e.value.kind == "bad_request"


def test_list_filter_destroy_gone(fake):
    a = prov().call("create", create_req())["id"]
    prov().call("create", create_req(labels={"other": "1"}))
    mine = prov().call("list", {"labels": {REF_LABEL: REF}})["boxes"]
    assert [b["id"] for b in mine] == [a] and mine[0]["state"] == "started"
    assert len(prov().call("list", {})["boxes"]) == 2
    assert prov().call("destroy", {"id": a}) == {}
    assert ("delete", a) in fake["calls"]
    assert prov().call("destroy", {"id": a}) == {}  # destroyed = gone = success
    assert prov().call("destroy", {"id": "sb-404"}) == {}
    assert len(prov().call("list", {})["boxes"]) == 1


def test_extend_counts_from_create(fake):
    sb = prov().call("create", create_req())["id"]
    prov().call("extend", {"id": sb, "life_s": 3600})
    life = [c[1] for c in fake["calls"] if c[0] == "lifecycle"]
    assert life[0] == 3600 and 4150 <= life[1] <= 4250  # age (10 min) added on the second call


def test_network_op_and_url(fake):
    sb = prov().call("create", create_req())["id"]
    prov().call("network", {"id": sb, "network": "none"})
    assert ("policy", {"block_all": True, "allow_cidrs": [], "allow_domains": []}, "e1") in fake["calls"]
    prov().call("network", {"id": sb, "network": "open"})
    assert prov().call("url", {"id": sb, "port": 8000})["url"].startswith("https://8000-")


def test_errors_kinds_scrubbed(fake, monkeypatch):
    def boom(*a, **kw):
        raise AuthenticationError("401 bad key " + KEY)

    monkeypatch.setattr(mod.DaytonaV2, "client", boom)
    with pytest.raises(ProviderError) as e:
        prov().call("list", {})
    assert e.value.kind == "auth" and KEY not in str(e.value)
    with pytest.raises(ProviderError) as e:
        mod.DaytonaV2(KEY, {}).call("create", create_req(network="weird"))
    assert e.value.kind == "bad_request"


def test_create_from_snapshot_applies_closed_network(fake):
    fake["snaps"][SNAP] = {"status": "ready"}
    out = prov().call("create", create_req(network="none", **{"from": SNAP}))
    pol = [c for c in fake["calls"] if c[0] == "policy"]
    assert pol and pol[0][1]["block_all"] is True and pol[0][2] == "e1"
    assert ("delete", out["id"]) not in fake["calls"]
    order = [c[0] for c in fake["calls"]]
    assert order.index("policy") < order.index("start")  # network closed before anything runs in the box


def test_create_error_after_box_made_deletes_it_by_ref(fake, monkeypatch):
    import allbox.providers.daytona as m

    sdk = m._sdk2()
    client = sdk.root.Daytona({"api_key": KEY}).v2
    cls = type(client)
    orig = cls.create

    def made_then_timeout(self, image=None, **kw):
        orig(self, image, **kw)
        raise ServiceUnavailableError("wait for started ran out")

    monkeypatch.setattr(cls, "create", made_then_timeout)
    with pytest.raises(ProviderError):
        prov().call("create", create_req())
    assert ("delete", "sb-1") in fake["calls"]


def test_create_cleanup_failure_keeps_box_id(fake, monkeypatch):
    fake["answer"] = lambda argv: (1, "", "denied")  # mkdir /work fails
    import allbox.providers.daytona as m

    cls = type(m._sdk2().root.Daytona({"api_key": KEY}).v2)

    def no_delete(self, sid, timeout=60):
        raise ServiceUnavailableError("down")

    monkeypatch.setattr(cls, "delete", no_delete)
    with pytest.raises(ProviderError) as e:
        prov().call("create", create_req())
    assert e.value.box_id == "sb-1" and "cleanup of box sb-1 failed" in str(e.value)


def test_create_terminal_error_deletes_named_box(fake, monkeypatch):
    """SDK 2.16: a create that ends in error raises with the box's sandbox_id; that box is deleted, a gone one is fine."""
    import allbox.providers.daytona as m

    cls = type(m._sdk2().root.Daytona({"api_key": KEY}).v2)
    real_create = cls.create

    class SandboxTerminalStateError(Exception):
        def __init__(self, msg, sandbox_id):
            super().__init__(msg)
            self.sandbox_id = sandbox_id

    def failing(self, image=None, **kw):
        sb = real_create(self, image, **kw)
        sb.rec["labels"] = {}  # not findable by ref: only sandbox_id names it
        sb.rec["state"] = gone_state.pop(0)
        raise SandboxTerminalStateError("entered error", sb.id)

    gone_state = ["error", "destroyed"]
    monkeypatch.setattr(cls, "create", failing)
    with pytest.raises(ProviderError) as e:
        prov().call("create", create_req())
    assert ("delete", "sb-1") in fake["calls"] and "entered error" in str(e.value)
    with pytest.raises(ProviderError) as e:  # already destroyed: not turned into an orphan error
        prov().call("create", create_req())
    assert ("delete", "sb-2") not in fake["calls"] and "cleanup" not in str(e.value)


def test_create_and_wake_send_a_server_side_deadline(fake):
    """Daytona queues for up to a day by default, and a client that gives up does not cancel it."""
    prov(create_timeout_s=60).call("create", create_req())
    kw = fake["calls"][0][2]
    assert kw["create_timeout_seconds"] == 60 and kw["wait_seconds"] > 60
    for asleep in ("paused", "stopped"):
        for cfg, queue in (({}, 45), ({"wake_queue_s": 200}, 200)):
            fake["boxes"]["sb-1"]["state"] = asleep
            prov(persistent=True, **cfg).call("resume", {"id": "sb-1"})
            assert fake["wake_wait"][1] == queue and fake["wake_wait"][0] > queue


class QueueTimeoutError(Exception):
    pass


def test_wake_queue_timeout_is_an_outage_and_keeps_the_box(fake):
    p = prov(persistent=True)
    sid = p.call("create", create_req())["id"]
    fake["boxes"][sid]["state"] = "paused"
    fake["wake_error"] = QueueTimeoutError("no runner")
    with pytest.raises(ProviderError) as e:
        p.call("exec", {"id": sid, "cmd": "true"})
    assert e.value.kind == "outage" and ("delete", sid) not in fake["calls"]


@pytest.mark.parametrize("reason,kind", [("boot_timed_out", "outage"), ("other", "gone")])
def test_create_boot_timeout_is_an_outage(fake, monkeypatch, reason, kind):
    cls = type(mod._sdk2().root.Daytona({"api_key": KEY}).v2)
    real_create = cls.create

    class SandboxTerminalStateError(Exception):
        pass

    def failing(self, image=None, **kw):
        e = SandboxTerminalStateError("entered error")
        e.sandbox_id, e.reason = real_create(self, image, **kw).id, reason
        raise e

    monkeypatch.setattr(cls, "create", failing)
    with pytest.raises(ProviderError) as e:
        prov().call("create", create_req())
    assert e.value.kind == kind and ("delete", "sb-1") in fake["calls"]


def test_put_5mb_round_trip(fake, tmp_path):
    import io as _io
    import os
    import tarfile

    sid = prov().call("create", create_req())["id"]
    src = tmp_path / "big.bin"
    src.write_bytes(os.urandom(5 * 1024 * 1024))
    prov().call("put", {"id": sid, "local": str(src), "remote": "/work/big.bin"})
    data = [v for k, v in fake["files"].items() if k.endswith(".tgz")][0]
    with tarfile.open(fileobj=_io.BytesIO(data), mode="r:gz") as t:
        assert t.extractfile("big.bin").read() == src.read_bytes()


class ClientTimeoutError(Exception):
    pass


def uploads(fake):
    return [c for c in fake["calls"] if c[0] == "upload"]


def test_put_waits_longer_than_the_sdk_and_tries_again(fake, tmp_path):
    sid = prov().call("create", create_req())["id"]
    assert "request_timeout" not in fake["cfg"]  # other ops keep the SDK's own
    (tmp_path / "a").write_text("x")
    req = {"id": sid, "local": str(tmp_path / "a"), "remote": "/work/a"}
    fake["upload_errors"] = [ClientTimeoutError("operation timed out")]
    prov().call("put", req)
    assert [c[2] for c in uploads(fake)] == [mod.PUT_IDLE_S] * 2 and mod.PUT_IDLE_S > 60
    prov(put_idle_s=300).call("put", req)
    assert uploads(fake)[-1][2] == 300


def test_put_and_get_timeouts_are_kind_transfer(fake, tmp_path, monkeypatch):
    sid = prov().call("create", create_req())["id"]
    (tmp_path / "a").write_text("x")
    put = {"id": sid, "local": str(tmp_path / "a"), "remote": "/work/a"}
    for err in (ClientTimeoutError("operation timed out"), ConnectionError("peer closed connection")):
        fake["upload_errors"] = [err] * 3
        with pytest.raises(ProviderError) as e:
            prov().call("put", put)
        assert e.value.kind == "transfer" and f"daytona put: {type(err).__name__}" in str(e.value)
        assert not fake["upload_errors"]
    fake["upload_errors"] = [ServiceUnavailableError("no")] * 3  # the provider answered 503: still an outage
    with pytest.raises(ProviderError) as e:
        prov().call("put", put)
    assert e.value.kind == "outage"

    def slow(self, sid, idle_s=0):
        raise ClientTimeoutError("operation timed out")

    monkeypatch.setattr(mod.DaytonaV2, "box", slow)
    for op, kind in (("get", "transfer"), ("exec", "outage")):
        with pytest.raises(ProviderError) as e:
            prov().call(op, {"id": sid, "remote": "/work/a", "local": str(tmp_path / "b"), "cmd": "true"})
        assert e.value.kind == kind


def test_real_sdk_call_shapes(fake):
    """Every kwarg the provider passed to the fake binds to the real 2.x SDK's signature."""
    import inspect

    pytest.importorskip("daytona")
    real = pytest.importorskip("daytona.v2")
    from daytona.v2._sync.daytona import Daytona as RealClient

    prov().call("create", create_req(network="package", hosts=["a.example"], disk_gib=5))
    fake["snaps"][SNAP] = {"status": "ready"}
    prov().call("create", create_req(**{"from": SNAP}))
    prov(persistent=True, cpu_max="ask").call("create", create_req(cpu=4))
    p = prov()
    sid = p.call("create", create_req())["id"]
    p.call("exec", {"id": sid, "cmd": "true", "cwd": "/work", "env": {"A": "1"}, "timeout_s": 5})
    p.call("network", {"id": sid, "network": "none"})
    p.call("extend", {"id": sid, "life_s": 600})
    for c in fake["calls"]:
        if c[0] == "create":
            inspect.signature(RealClient.create).bind(None, c[1], **c[2])
        elif c[0] == "create_from_snapshot":
            inspect.signature(RealClient.create_from_snapshot).bind(None, c[1], **c[2])
        elif c[0] == "start":
            inspect.signature(real.ProcessService.start).bind(None, argv=c[1], cwd=c[2], env=c[3])
        elif c[0] == "policy":
            inspect.signature(real.Sandbox.update_network_policy).bind(None, network_policy=c[1], if_match=c[2])
        elif c[0] == "lifecycle":
            inspect.signature(real.Sandbox.update_lifecycle_policy).bind(
                None, timeout_seconds=c[1], on_timeout="delete"
            )
    inspect.signature(RealClient.delete).bind(None, "sb-1", timeout=120)
    inspect.signature(real.FileSystemService.upload_file).bind(None, "/tmp/local", "/tmp/x")
    from daytona import DaytonaConfig

    assert DaytonaConfig(api_key="x", request_timeout=mod.PUT_IDLE_S).request_timeout == mod.PUT_IDLE_S
    inspect.signature(real.FileSystemService.read_bytes).bind(None, "/tmp/x")
    inspect.signature(real.ProcessHandle.stream_logs).bind(None, cursor=None)
    inspect.signature(real.ProcessHandle.wait).bind(None, timeout=30)
    inspect.signature(real.ProcessHandle.kill).bind(None, signal="KILL")
    inspect.signature(real.PortsService.signed_preview_link).bind(None, 8080, expires_in_seconds=3600)
    inspect.signature(real.Sandbox.wait).bind(None, until="started", timeout=120)
    inspect.signature(real.Resources).bind(cpu=1, cpu_max=2, memory_mib=1024, disk_mib=5120)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)  # MiB fields, not the GiB ones 2.16 deprecates
        real.Resources(**prov(cpu_max="ask").resources(2, 1, 5))
    assert {"memory_mib", "disk_mib"} <= set(dir(real.Sandbox))
    inspect.signature(real.Sandbox.create_snapshot).bind(None, "allbox-snap-x")
    inspect.signature(real.Sandbox.pause).bind(None, timeout=120)
    for wake in (real.Sandbox.resume, real.Sandbox.start):
        inspect.signature(wake).bind(None, timeout=120, queue_timeout_seconds=45)
    from daytona.v2._sync.services import ImagesService, SnapshotsService

    inspect.signature(SnapshotsService.get).bind(None, "allbox-snap-x")
    inspect.signature(SnapshotsService.delete).bind(None, "allbox-snap-x")
    inspect.signature(SnapshotsService.iter).bind(None)
    inspect.signature(ImagesService.get).bind(None, "img_1")
    inspect.signature(ImagesService.pull).bind(None, "python:3.12-slim", region=None, timeout=900.0)
    assert {"snapshots", "images"} <= set(dir(RealClient))


def test_put_uses_cache_and_put_never(fake, tmp_path):
    p = prov(put_never=[".myapp/host"])
    sb = p.call("create", create_req())["id"]
    src = tmp_path / "ws"
    (src / ".myapp" / "host").mkdir(parents=True)
    (src / ".myapp" / "host" / "known.json").write_text("secret")
    (src / "a.txt").write_text("a")
    cache = tmp_path / "cache"
    p.call("put", {"id": sb, "local": str(src), "remote": "/work", "cache": str(cache), "cache_keep": 2})
    tgzs = list(cache.glob("*.tgz"))
    written = [v for k, v in fake["files"].items() if k.startswith("/tmp/allbox-")][-1]
    assert len(tgzs) == 1 and written == tgzs[0].read_bytes()
    names = tarfile.open(fileobj=stdio.BytesIO(written)).getnames()
    assert "a.txt" in names and not any("host" in n for n in names)
    with pytest.raises(ProviderError) as e:
        p.call("put", {"id": sb, "local": str(src / ".myapp" / "host" / "known.json"), "remote": "/work/k"})
    assert e.value.kind == "bad_request"


def test_create_error_without_ref_still_deletes_box(fake, monkeypatch):
    """A plug-in host (myapp) sends no allbox-ref: create adds its own, so a failed create finds its box."""
    import allbox.providers.daytona as m

    sdk = m._sdk2()
    client = sdk.root.Daytona({"api_key": KEY}).v2
    cls = type(client)
    orig = cls.create

    def made_then_timeout(self, image=None, **kw):
        orig(self, image, **kw)
        raise ServiceUnavailableError("wait for started ran out")

    monkeypatch.setattr(cls, "create", made_then_timeout)
    with pytest.raises(ProviderError):
        prov().call("create", create_req(labels={"myapp": "1", "case": "c1"}))
    assert ("delete", "sb-1") in fake["calls"]


def lifecycle_calls(fake):
    return [c[1] for c in fake["calls"] if c[0] == "lifecycle"]


def test_persistent_create_opts_out_of_idle_timeout(fake):
    prov().call("create", create_req())
    kw = [c for c in fake["calls"] if c[0] == "create"][-1][2]
    assert kw["lifecycle_policy"] == {"timeout_seconds": 1800, "on_timeout": "delete"}
    prov(persistent=True).call("create", create_req())
    kw = [c for c in fake["calls"] if c[0] == "create"][-1][2]
    assert kw["lifecycle_policy"] == {"timeout_seconds": 1800, "on_timeout": "delete", "idle_expiry_seconds": -1}


@pytest.mark.parametrize("asleep,woke", [("paused", "resume"), ("pausing", "resume"), ("stopped", "start_box")])
def test_op_wakes_a_box_daytona_paused_and_rearms_its_life(fake, asleep, woke):
    fake["arm_from_now"] = True
    p = prov(persistent=True)
    sid = p.call("create", create_req())["id"]  # life 1800 s from now
    fake["boxes"][sid]["state"] = asleep
    fake["calls"].clear()
    assert p.call("exec", {"id": sid, "cmd": "true"})["exit"] == 0
    names = [c[0] for c in fake["calls"]]
    assert (woke, sid) in fake["calls"] and names.index(woke) < names.index("start")  # woken before the command
    assert 1790 <= lifecycle_calls(fake)[0] <= 1800  # the life left, not a fresh full budget
    assert fake["boxes"][sid]["state"] == "started"


@pytest.mark.parametrize("op", ["exec", "get", "snapshot"])
def test_box_asleep_past_its_life_is_deleted_and_gone(fake, op):
    p = prov(persistent=True)
    sid = p.call("create", create_req())["id"]
    rec = fake["boxes"][sid]
    rec["state"] = "paused"
    rec["lifecycle_policy"] = types.SimpleNamespace(on_timeout="delete", timeout_at=datetime.now(timezone.utc))
    fake["calls"].clear()
    req = {"id": sid, "cmd": "true", "remote": "/work/x", "local": "/tmp/x"}
    with pytest.raises(ProviderError) as e:
        p.call(op, req)
    assert e.value.kind == "gone"
    assert ("delete", sid) in fake["calls"] and ("resume", sid) not in fake["calls"]
    assert not [c for c in fake["calls"] if c[0] == "start"]


def test_not_persistent_never_wakes(fake):
    p = prov()
    sid = p.call("create", create_req())["id"]
    fake["boxes"][sid]["state"] = "paused"
    fake["calls"].clear()
    p.call("exec", {"id": sid, "cmd": "true"})
    assert not [c for c in fake["calls"] if c[0] in ("resume", "start_box", "lifecycle")]


def test_pause_resume_idempotent_and_resume_takes_life(fake):
    fake["arm_from_now"] = True
    p = prov(persistent=True)
    sid = p.call("create", create_req())["id"]
    p.call("pause", {"id": sid})
    p.call("pause", {"id": sid})  # already paused: no error, no second call
    assert [c for c in fake["calls"] if c[0] == "pause"] == [("pause", sid)]
    fake["calls"].clear()
    p.call("resume", {"id": sid, "life_s": 600})
    assert ("resume", sid) in fake["calls"] and 595 <= lifecycle_calls(fake)[0] <= 600
    fake["calls"].clear()
    p.call("resume", {"id": sid})  # running, no life_s: nothing to do
    assert fake["calls"] == []
    p.call("resume", {"id": sid, "life_s": 300})  # running with life_s: the timeout is set
    assert ("resume", sid) not in fake["calls"] and 295 <= lifecycle_calls(fake)[0] <= 300
    fake["boxes"][sid]["state"] = "pausing"
    p.call("pause", {"id": sid})
    assert fake["boxes"][sid]["state"] == "paused" and ("pause", sid) not in fake["calls"]


def test_extend_on_a_paused_box_keeps_it_paused(fake):
    p = prov(persistent=True)
    sid = p.call("create", create_req())["id"]
    p.call("pause", {"id": sid})
    p.call("extend", {"id": sid, "life_s": 3600})
    assert fake["boxes"][sid]["state"] == "paused" and ("resume", sid) not in fake["calls"]


def test_real_sdk_wake_shapes():
    import inspect

    pytest.importorskip("daytona")
    real = pytest.importorskip("daytona.v2")
    assert real.DISABLED == mod.IDLE_DISABLED
    inspect.signature(real.Sandbox.start).bind(None, timeout=120)
    inspect.signature(real.Sandbox.wait).bind(None, until=["paused", "stopped"], timeout=120)
    inspect.signature(real.Sandbox.wait).bind(None, until="paused", timeout=120)
    assert "lifecycle_policy" in dir(real.Sandbox)
    assert {"on_timeout", "timeout_at"} <= {f.name for f in dataclasses.fields(real.SandboxLifecycle)}
