"""depot features ported from nimrod's adapter: a plug-in caller's own labels (no owner or ref), prebuilt, put
cache and put_never, a snapshot start answered saved, list with snapshots answering boxes. Fake org from test_depot."""

from __future__ import annotations

import json

import pytest

from allbox.contract import ProviderError
from allbox.providers import depot as mod

from .test_depot import create_req, prov
from .test_depot import fake as fake  # noqa: F401 - the fixture

NIMROD = {"nimrod": "1", "case": "c1", "install": "inst1", "folder": "f1"}


def nimrod_req(**kw):
    req = {"cpu": 2, "mem_gib": 4, "disk_gib": 10, "network": "open", "life_s": 1800, "labels": dict(NIMROD)}
    req.update(kw)
    return req


def test_plugin_caller_labels_get_an_allbox_name_and_list_back(fake):  # noqa: F811
    p = prov()
    out = p.call("create", nimrod_req())
    body = fake.calls[0][1]
    name = body["name"]
    assert name.startswith(f"allbox--{mod.PLUGIN_OWNER}--") and mod.name_labels(name) is not None
    assert json.loads(body["env"][mod.LABELS_ENV]) == NIMROD
    p.call("exec", {"id": out["id"], "cmd": "true"})  # an op on it is not refused
    boxes = p.call("list", {"labels": {"nimrod": "1", "install": "inst1"}})["boxes"]
    assert [b["id"] for b in boxes] == [out["id"]] and boxes[0]["labels"]["case"] == "c1"
    assert p.call("list", {"labels": {"nimrod": "1", "install": "other"}})["boxes"] == []
    p2 = prov(owner="abcdef12")
    p2.call("create", nimrod_req())
    names = [c[1]["name"] for c in fake.calls if c[0] == "CreateSandbox"]
    assert names[-1].startswith("allbox--abcdef12--")
    with pytest.raises(ProviderError) as e:
        prov(owner="not-hex").call("create", nimrod_req())
    assert e.value.kind == "bad_request"


def test_create_prebuilt_image(fake):  # noqa: F811
    p = prov(prebuilt={"lean-janus": "registry.depot.dev/x/lean:1"})
    p.call("create", create_req(prebuilt="lean-janus"))
    assert fake.calls[0][1]["runtime"] == {"imageRef": "registry.depot.dev/x/lean:1"}
    fake.calls.clear()
    p.call("create", create_req(prebuilt="unmapped"))
    assert "runtime" not in fake.calls[0][1]
    fake.calls.clear()
    p.call("create", create_req(prebuilt="lean-janus", **{"from": "snap-1"}))
    assert "runtime" not in fake.calls[0][1] and fake.calls[0][1]["snapshot"] == {"id": "snap-1"}


def test_put_cache_and_put_never(fake, tmp_path):  # noqa: F811
    p = prov(put_never=[".nimrod/host"])
    sid = p.call("create", nimrod_req())["id"]
    src = tmp_path / "ws"
    (src / ".nimrod" / "host").mkdir(parents=True)
    (src / ".nimrod" / "host" / "k").write_text("x")
    (src / "a").write_text("a")
    cache = tmp_path / "c"
    p.call("put", {"id": sid, "local": str(src), "remote": "/work", "cache": str(cache), "cache_keep": 3})
    tgz = list(cache.glob("*.tgz"))
    assert len(tgz) == 1 and tgz[0].read_bytes() in fake.files.values()
    with pytest.raises(ProviderError):
        p.call("put", {"id": sid, "local": str(src / ".nimrod" / "host" / "k"), "remote": "/work/k"})


def test_snapshot_start_is_answered_saved_and_list_snapshots_answers_boxes(fake):  # noqa: F811
    p = prov()
    sid = p.call("create", nimrod_req())["id"]
    out = p.call("snapshot", {"id": sid, "start": True, "labels": NIMROD, "tail": "0badc0de"})
    assert out == {"snapshot": "snap-1"}  # no "ready": saved in this call
    listed = p.call("list", {"snapshots": True, "labels": {"nimrod": "1", "install": "inst1"}})
    assert "snapshots" not in listed and [b["id"] for b in listed["boxes"]] == [sid]


def test_capabilities_advertise_the_new_fields():
    caps = mod.DepotProvider.CAPS
    assert "drop_snapshot" not in caps.ops
    for w in ("prebuilt", "from", "file"):
        assert w in caps.notes
