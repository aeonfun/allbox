"""e2b features ported from nimrod's adapter: prebuilt, deny, upload timeout options, put cache and put_never,
snapshot start/wait, list snapshots. Fake SDK from test_e2b."""

from __future__ import annotations

import types

import pytest

from allbox.contract import ProviderError
from allbox.providers import _boxio as io
from allbox.providers import e2b as mod

from .test_e2b import creates, prov
from .test_e2b import fake as fake  # noqa: F401 - the fixture


@pytest.fixture
def snaps(fake):  # noqa: F811
    sdk, state = fake
    state["snaps"] = []

    def create_snapshot(self, name=None, **kw):
        state["calls"].append(("create_snapshot", self.sandbox_id, name))
        sid = f"team/{name}:default"
        state["snaps"].append(types.SimpleNamespace(snapshot_id=sid, names=[sid]))
        return types.SimpleNamespace(snapshot_id=sid, names=[sid])

    def list_snapshots(name=None, **kw):
        items = [s for s in state["snaps"] if name is None or s.snapshot_id == name]

        class Pager:
            has_next = True

            def next_items(self):
                self.has_next = False
                return items

        return Pager()

    sdk.Sandbox.create_snapshot = create_snapshot
    sdk.Sandbox.list_snapshots = staticmethod(list_snapshots)
    return sdk, state


def test_create_prebuilt_maps_to_template_and_missing_is_image(fake):  # noqa: F811
    sdk, state = fake
    p = prov(prebuilt={"lean-evm": "nimrod-lean-evm"})
    p.call("create", {"cpu": 2, "mem_gib": 0.5, "prebuilt": "lean-evm"})
    assert creates(state)[-1]["template"] == "nimrod-lean-evm"
    assert not [c for c in state["calls"] if c[0] == "build"]  # no sized build for a prebuilt image
    p.call("create", {"cpu": 2, "mem_gib": 0.5, "prebuilt": "not-mapped"})
    assert creates(state)[-1]["template"] == "base"
    p.call("create", {"cpu": 2, "mem_gib": 0.5, "prebuilt": "lean-evm", "from": "snap1"})
    assert creates(state)[-1]["template"] == "snap1"  # from wins

    def gone(**kw):
        raise Exception("template not found")

    sdk.Sandbox.create = staticmethod(gone)
    with pytest.raises(ProviderError) as e:
        p.call("create", {"cpu": 2, "mem_gib": 0.5, "prebuilt": "lean-evm"})
    assert e.value.kind == "image"


def test_create_deny_package_and_open(fake, monkeypatch):  # noqa: F811
    _, state = fake
    monkeypatch.setattr(mod, "deny_ipv4", lambda hosts: ["1.2.3.4", "5.6.7.8"] if hosts else [])
    p = prov(package_hosts=["pypi.org", "site.example"])
    out = p.call("create", {"cpu": 2, "mem_gib": 0.5, "network": "package", "deny": ["site.example"]})
    net = creates(state)[-1]["network"]
    assert net["allow_out"] == ["pypi.org"] and net["deny_out"] == ["0.0.0.0/0"] and out["deny_ips"] == 0
    out = p.call("create", {"cpu": 2, "mem_gib": 0.5, "network": "open", "deny": ["site.example"]})
    assert creates(state)[-1]["network"] == {"deny_out": ["1.2.3.4/32", "5.6.7.8/32"]} and out["deny_ips"] == 2
    out = p.call("create", {"cpu": 2, "mem_gib": 0.5, "network": "open"})
    assert "deny_ips" not in out and "network" not in creates(state)[-1]


def test_upload_timeout_options():
    assert mod.upload_timeout({}, 100 << 20) == 320
    assert mod.upload_timeout({}, 1000 << 20) == 900
    assert mod.upload_timeout({"upload_timeout_max_s": 0}, 1000 << 20) == 2120
    assert mod.upload_timeout({"upload_timeout_s": 10, "upload_s_per_mib": 1}, 5 << 20) == 15


def test_put_uses_cache_and_put_never(fake, tmp_path):  # noqa: F811
    _, state = fake
    p = prov(put_never=[".nimrod/host"])
    p.call("create", {"cpu": 2, "mem_gib": 0.5})
    src = tmp_path / "ws"
    (src / ".nimrod" / "host").mkdir(parents=True)
    (src / ".nimrod" / "host" / "known.json").write_text("secret")
    (src / "a.txt").write_text("a")
    cache = tmp_path / "cache"
    p.call("put", {"id": "sb1", "local": str(src), "remote": "/work", "cache": str(cache), "cache_keep": 2})
    tgzs = list(cache.glob("*.tgz"))
    assert len(tgzs) == 1
    written = [v for k, v in state["files"].items()][-1]
    assert written == tgzs[0].read_bytes()
    import io as pyio
    import tarfile

    names = tarfile.open(fileobj=pyio.BytesIO(written), mode="r:gz").getnames()
    assert "a.txt" in names and not any("host" in n for n in names)
    with pytest.raises(ProviderError) as e:
        p.call("put", {"id": "sb1", "local": str(src / ".nimrod" / "host" / "known.json"), "remote": "/work/k"})
    assert e.value.kind == "bad_request"


def test_snapshot_start_wait_and_one_call(snaps):
    _, state = snaps
    p = prov()
    p.call("create", {"cpu": 2, "mem_gib": 0.5})
    labels = {"nimrod": "1", "install": "abcdef0123456789", "folder": "fedcba9876543210"}
    out = p.call("snapshot", {"id": "sb1", "start": True, "labels": labels, "tail": "0badc0de"})
    assert out["ready"] is True and out["snapshot"].startswith("team/allbox-snap-abcdef01-fedcba98-")
    assert out["snapshot"].endswith("-0badc0de:default")
    assert p.call("snapshot", {"id": "sb1", "snapshot": out["snapshot"]}) == {
        "snapshot": out["snapshot"],
        "ready": True,
    }
    with pytest.raises(ProviderError) as e:
        p.call("snapshot", {"id": "sb1", "snapshot": "team/never:default"})
    assert e.value.kind == "image"
    one = p.call("snapshot", {"id": "sb1"})
    assert set(one) == {"snapshot"}


def test_list_snapshots_reads_labels_from_names(snaps):
    _, state = snaps
    p = prov()
    p.call("create", {"cpu": 2, "mem_gib": 0.5})
    mine = {"install": "abcdef0123456789", "folder": "fedcba9876543210"}
    a = p.call("snapshot", {"id": "sb1", "start": True, "labels": mine, "tail": "11111111"})["snapshot"]
    p.call("snapshot", {"id": "sb1", "start": True, "labels": {"install": "99999999"}, "tail": "22222222"})
    state["snaps"].append(types.SimpleNamespace(snapshot_id="other:default", names=["other:default"]))
    out = p.call("list", {"snapshots": True, "labels": {"nimrod": "1", "install": "abcdef0123456789"}})
    assert [s["name"] for s in out["snapshots"]] == [a]
    s = out["snapshots"][0]
    assert s["labels"] == {"install": "abcdef01", "folder": "fedcba98", "tail": "11111111"}
    assert s["state"] == "active" and s["created"].endswith("+00:00")
    assert "boxes" not in out


def test_snap_name_round_trip():
    n = io.snap_name({"install": "AB-cd", "folder": ""}, "bad", now=0x65000000)
    labels, created = io.snap_labels(n)
    assert labels["install"] == "abcd0000" and labels["folder"] == "00000000" and len(labels["tail"]) == 8
    assert created == "2023-09-12T06:06:56+00:00"
    assert io.snap_labels("allbox-snap-x") == ({}, "")


def test_capabilities_advertise_the_new_fields():
    caps = mod.E2BProvider.CAPS
    assert "snapshot" in caps.ops and "drop_snapshot" in caps.ops
    for w in ("prebuilt", "deny", "start", "snapshots", "file"):
        assert w in caps.notes
