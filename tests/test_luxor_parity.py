"""luxor features ported from myapp's adapter: prebuilt, options.tag, put cache and put_never, snapshot
start/wait, list snapshots, drop_snapshot refusing a save in progress, create from a snapshot not ready."""

from __future__ import annotations

import types
from datetime import datetime, timezone

import pytest

from allbox.contract import ProviderError
from allbox.providers import luxor as mod

from .test_luxor import creates, prov
from .test_luxor import fake as fake  # noqa: F401 - the fixture


@pytest.fixture
def snaps(fake, monkeypatch):  # noqa: F811
    (luxor_ai, errors), state = fake
    state["snaps"] = {}
    NotFound = errors.SnapshotNotFoundError

    class Snapshots:
        def create_async(self, sid, name=None):
            state["calls"].append(("create_async", sid, name))
            snap_id = f"snap-{len(state['snaps']) + 1}"
            state["snaps"][snap_id] = {
                "state": "CREATING",
                "name": name,
                "created_at": datetime(2026, 12, 9, tzinfo=timezone.utc),
            }
            return types.SimpleNamespace(id=snap_id, state="CREATING")

        def wait_ready(self, snap_id, timeout=300):
            state["calls"].append(("wait_ready", snap_id, timeout))
            if snap_id not in state["snaps"]:
                raise NotFound(snap_id)
            state["snaps"][snap_id]["state"] = "READY"
            return types.SimpleNamespace(id=snap_id, state="READY")

        def get(self, snap_id):
            if snap_id not in state["snaps"] or state["snaps"][snap_id]["state"] == "GONE":
                raise NotFound(snap_id)
            return types.SimpleNamespace(id=snap_id, **state["snaps"][snap_id])

        def list(self):
            return [types.SimpleNamespace(id=k, **v) for k, v in state["snaps"].items()]

        def delete(self, snap_id):
            state["calls"].append(("dsnap", snap_id))
            state["snaps"][snap_id]["state"] = state.get("after_delete", "DELETING")

    orig = luxor_ai.Client.__init__

    def init(self, **kw):
        orig(self, **kw)
        self.snapshots = Snapshots()

    monkeypatch.setattr(luxor_ai.Client, "__init__", init)
    return state


def test_create_prebuilt_image(fake):  # noqa: F811
    _, state = fake
    p = prov(prebuilt={"lean-janus": "ws/myapp-lean-janus@sha256:ab"}, image="ws/base")
    p.call("create", {"cpu": 2, "mem_gib": 2, "prebuilt": "lean-janus"})
    assert creates(state)[-1]["image"] == "ws/myapp-lean-janus@sha256:ab"
    p.call("create", {"cpu": 2, "mem_gib": 2, "prebuilt": "nope"})
    assert creates(state)[-1]["image"] == "ws/base"
    # a request's own image is any OCI ref: the SDK's container_image, with the image-preparation wait
    p.call("create", {"cpu": 2, "mem_gib": 2, "prebuilt": "lean-janus", "image": "python:3.12-slim"})
    kw = creates(state)[-1]
    assert kw["container_image"] == "python:3.12-slim" and "image" not in kw and kw["timeout"] == 900
    p2 = prov(image_timeout_s=120)
    p2.call("create", {"cpu": 2, "mem_gib": 2, "image": "ghcr.io/o/r:1.2"})
    assert creates(state)[-1]["container_image"] == "ghcr.io/o/r:1.2" and creates(state)[-1]["timeout"] == 120
    for ref in ("ghcr.io/o/r@sha256:ab", "python:3.12@sha256:ab"):  # digest refs go through as given
        p2.call("create", {"cpu": 2, "mem_gib": 2, "image": ref})
        assert creates(state)[-1]["container_image"] == ref


def test_image_box_commands_run_as_root(fake, tmp_path):  # noqa: F811
    """An image whose USER is not root (unblob, foundry) has no sudo: /work, exec and put all run as root."""
    _, state = fake
    p = prov(tag="myapp")
    sid = p.call("create", {"cpu": 2, "mem_gib": 2, "image": "o/r@sha256:ab"})["id"]
    assert creates(state)[-1]["tags"] == ["myapp", "myapp-root"]
    assert mod.ROOT_MARK in state["users"][-1][0] and "mkdir -p /work" in state["users"][-1][0]
    p.call("exec", {"id": sid, "cmd": "make"})
    p.call("exec", {"id": sid, "cmd": "make"}, on_output=lambda *a: None)
    assert [c for c in state["calls"] if c[0] == "start"][-1][2]["user"] == "root"
    # no login shell: /etc/profile would drop the image's own PATH (go, cargo)
    assert not any("-lc" in c[1] for c in state["calls"] if c[0] in ("exec", "start"))
    (tmp_path / "f").write_text("x")
    p.call("put", {"id": sid, "local": str(tmp_path / "f"), "remote": "/work/f"})
    assert {u for _, u in state["users"]} == {"root"}


def test_plain_box_commands_run_as_the_session_user(fake):  # noqa: F811
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    p.call("exec", {"id": sid, "cmd": "make"})
    p.call("exec", {"id": sid, "cmd": "make"}, on_output=lambda *a: None)
    assert creates(state)[-1]["tags"] == ["allbox"] and {u for _, u in state["users"]} == {None}
    assert "user" not in [c for c in state["calls"] if c[0] == "start"][-1][2]
    assert "-lc" in [c for c in state["calls"] if c[0] == "start"][-1][1]


@pytest.mark.parametrize("marked", [True, False])
def test_box_from_an_image_box_snapshot_keeps_root(snaps, marked):  # noqa: F811
    _, state = snaps if isinstance(snaps, tuple) else (None, snaps)
    state["snaps"]["snap-9"] = {"state": "READY", "name": "x", "created_at": None}
    state["marked"] = marked
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1, "from": "snap-9"})["id"]
    p.call("exec", {"id": sid, "cmd": "make"})
    want = "root" if marked else None
    assert [u for c, u in state["users"] if "/work" in c or c == "make"] == [want, want]
    assert (("update", {"tags": ["allbox", "allbox-root"]}) in state["calls"]) is marked


def test_container_image_failure_is_kind_image(fake):  # noqa: F811
    (_, lx), _ = fake
    from allbox.providers.luxor import _kinded

    e = _kinded(lx.ContainerImageError("IMAGE_PULL_FAILED: not found"))
    assert isinstance(e, ProviderError) and e.kind == "image"
    assert mod.LuxorProvider.CAPS.images


def test_options_tag_names_the_tag_and_created_key(fake):  # noqa: F811
    _, state = fake
    p = prov(tag="myapp")
    sid = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": {"myapp": "1", "install": "i1"}})["id"]
    kw = creates(state)[-1]
    assert kw["tags"] == ["myapp"] and "myapp-created" in kw["metadata"]
    boxes = p.call("list", {"labels": {"install": "i1"}})["boxes"]
    assert [b["id"] for b in boxes] == [sid]
    ref = kw["metadata"]["allbox-ref"]  # added for a create without one, so a failed create finds its box
    assert boxes[0]["labels"] == {"myapp": "1", "install": "i1", "allbox-ref": ref} and boxes[0]["created"]
    assert ("list", ["myapp"]) in state["calls"]


def test_put_uses_cache_and_put_never(fake, tmp_path):  # noqa: F811
    _, state = fake
    p = prov(put_never=[".myapp/host"])
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    src = tmp_path / "ws"
    (src / ".myapp" / "host").mkdir(parents=True)
    (src / ".myapp" / "host" / "k.json").write_text("x")
    (src / "a").write_text("a")
    cache = tmp_path / "c"
    p.call("put", {"id": sid, "local": str(src), "remote": "/work", "cache": str(cache), "cache_keep": 1})
    written = [c[2] for c in state["calls"] if c[0] == "write"][-1]
    assert [q.read_bytes() for q in cache.glob("*.tgz")] == [written]
    with pytest.raises(ProviderError):
        p.call("put", {"id": sid, "local": str(src / ".myapp" / "host"), "remote": "/work/h"})


def test_snapshot_start_wait_list_drop(snaps):
    state = snaps
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    labels = {"myapp": "1", "install": "abcdef0123", "folder": "0123456789"}
    out = p.call("snapshot", {"id": sid, "start": True, "labels": labels, "tail": "deadbeef"})
    assert out == {"snapshot": "snap-1", "ready": False}
    name = [c for c in state["calls"] if c[0] == "create_async"][-1][2]
    assert name.startswith("allbox-snap-abcdef01-01234567-") and name.endswith("-deadbeef")
    listed = p.call("list", {"snapshots": True, "labels": {"install": "abcdef0123"}})["snapshots"]
    assert listed[0]["state"] == "saving" and listed[0]["labels"]["tail"] == "deadbeef"
    with pytest.raises(ProviderError):  # still saving: refused
        p.call("drop_snapshot", {"snapshot": "snap-1"})
    with pytest.raises(ProviderError) as e:  # a box from a snapshot still saving is never made
        p.call("create", {"cpu": 1, "mem_gib": 1, "from": "snap-1"})
    assert e.value.kind == "image"
    assert p.call("snapshot", {"id": sid, "snapshot": "snap-1"}) == {"snapshot": "snap-1", "ready": True}
    listed = p.call("list", {"snapshots": True, "labels": {"install": "abcdef0123"}})["snapshots"]
    assert listed == [
        {
            "name": "snap-1",
            "created": "2026-12-09T00:00:00+00:00",
            "state": "active",
            "labels": {"install": "abcdef01", "folder": "01234567", "tail": "deadbeef"},
        }
    ]
    assert p.call("list", {"snapshots": True, "labels": {"install": "zzzzzzzz"}})["snapshots"] == []
    p.call("create", {"cpu": 1, "mem_gib": 1, "from": "snap-1"})
    assert creates(state)[-1]["snapshot_id"] == "snap-1"
    assert p.call("drop_snapshot", {"snapshot": "snap-1"}) == {}
    assert p.call("drop_snapshot", {"snapshot": "snap-9"}) == {}  # already gone


def test_drop_snapshot_reads_back(snaps):
    state = snaps
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    p.call("snapshot", {"id": sid, "start": True})
    p.call("snapshot", {"id": sid, "snapshot": "snap-1"})
    state["after_delete"] = "READY"  # the delete did not take
    with pytest.raises(ProviderError):
        p.call("drop_snapshot", {"snapshot": "snap-1"})


def test_capabilities_advertise_the_new_fields():
    notes = mod.LuxorProvider.CAPS.notes
    for w in ("prebuilt", "from", "start", "snapshots", "file"):
        assert w in notes
