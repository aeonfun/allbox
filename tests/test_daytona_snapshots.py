"""daytona older platform (v1): env snapshots in one or two calls, list and drop of own snapshots, create from a
snapshot, prebuilt and root images, cleanup of a box a failed create names, stopped boxes in list (myapp parity)."""

from __future__ import annotations

import pytest

from allbox.contract import ProviderError
from allbox.providers import daytona as mod

from .test_daytona_v1 import creates, install_fake, prov


@pytest.fixture
def fake(monkeypatch):
    return install_fake(monkeypatch)


LAB = {"myapp": "1", "install": "inst1234abcd", "folder": "fold5678efgh"}


def started(p, state):
    sid = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LAB})["id"]
    return sid, p.call("snapshot", {"id": sid, "start": True, "labels": LAB, "tail": "0a1b2c3d"})


def test_start_answers_at_once_with_labelled_name(fake):
    _, state = fake
    p = prov()
    sid, out = started(p, state)
    assert out == {"snapshot": f"allbox-snap-inst1234-fold5678-{sid[:8]}-0a1b2c3d", "ready": False}
    assert ("snap_start", out["snapshot"]) in state["calls"] and state["boxes"][sid]["state"] == "snapshotting"
    p2 = prov(snapshot_prefix="myapp-box-")
    name = p2.call("snapshot", {"id": sid, "start": True, "labels": {}})["snapshot"]
    assert name.startswith("myapp-box-00000000-00000000-") and len(name.rsplit("-", 1)[1]) == 8  # random tail
    with pytest.raises(ProviderError) as e:
        prov(snapshot_prefix="Bad_").call("snapshot", {"id": sid, "start": True})
    assert e.value.kind == "bad_request"


def test_wait_until_box_back_and_active(fake):
    _, state = fake
    p = prov()
    sid, out = started(p, state)
    name, ticks = out["snapshot"], []

    def tick(s):
        ticks.append(s)
        if len(ticks) == 2:
            state["boxes"][sid]["state"] = "started"
            state["snaps"][name]["state"] = "active"

    p.sleep = tick
    assert p.call("snapshot", {"id": sid, "snapshot": name}) == {"snapshot": name, "ready": True}
    assert len(ticks) == 2


def test_wait_fails_on_error_state_and_deadline(fake):
    _, state = fake
    p = prov()
    sid, out = started(p, state)
    state["snaps"][out["snapshot"]]["state"] = "error"
    with pytest.raises(ProviderError, match="error"):
        p.call("snapshot", {"id": sid, "snapshot": out["snapshot"]})
    state["snaps"][out["snapshot"]]["state"] = "pending"
    now = [0.0]
    p = prov(snapshot_wait_s=30)
    p.clock = lambda: now[0]
    p.sleep = lambda s: now.__setitem__(0, now[0] + s)
    with pytest.raises(ProviderError, match="after 30s"):
        p.call("snapshot", {"id": sid, "snapshot": out["snapshot"]})
    with pytest.raises(ProviderError) as e:
        p.call("snapshot", {"id": sid, "snapshot": "someone-else"})
    assert e.value.kind == "bad_request"


def test_one_call_waits_and_drops_on_failure(fake):
    _, state = fake
    p = prov()
    sid = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]

    def finish(s):
        for rec in state["snaps"].values():
            rec["state"] = "active"
        state["boxes"][sid]["state"] = "started"

    p.sleep = finish
    out = p.call("snapshot", {"id": sid})
    assert out["ready"] is True and state["snaps"][out["snapshot"]]["state"] == "active"

    def broken(s):
        for rec in state["snaps"].values():
            rec["state"] = "build_failed"
        state["boxes"][sid]["state"] = "started"

    p.sleep = broken
    before = set(state["snaps"])
    with pytest.raises(ProviderError):
        p.call("snapshot", {"id": sid})
    assert set(state["snaps"]) == before  # the failed save dropped, the earlier one kept


def test_list_snapshots_own_only_with_labels(fake):
    _, state = fake
    for n, st in (
        ("allbox-snap-inst1234-fold5678-box11111-aaaaaaaa", "active"),
        ("allbox-snap-other123-fold5678-box22222-bbbbbbbb", "active"),
        ("allbox-snap-inst1234-fold5678-box33333-cccccccc", "pending"),
        ("team-base", "active"),
        ("allbox-snap-0123456789ab", "active"),
    ):
        state["snaps"][n] = {"state": st, "size": (1, 1, 3)}
    p = prov()
    got = p.call("list", {"snapshots": True, "labels": {"myapp": "1", "install": "inst1234abcd"}})["snapshots"]
    assert [s["name"][-8:] for s in got] == ["aaaaaaaa", "cccccccc"]
    assert got[0]["labels"] == {"install": "inst1234", "folder": "fold5678", "tail": "aaaaaaaa"}
    assert got[1]["state"] == "pending" and got[0]["created"]
    every = p.call("list", {"snapshots": True})["snapshots"]
    assert len(every) == 4 and all(s["name"].startswith("allbox-snap-") for s in every)


def test_drop_snapshot_rules(fake):
    _, state = fake
    p = prov()
    with pytest.raises(ProviderError) as e:
        p.call("drop_snapshot", {"snapshot": "team-base"})
    assert e.value.kind == "bad_request"
    assert p.call("drop_snapshot", {"snapshot": "allbox-snap-gone"}) == {}
    state["snaps"]["allbox-snap-x"] = {"state": "snapshotting", "size": (1, 1, 3)}
    with pytest.raises(ProviderError, match="still saving"):
        p.call("drop_snapshot", {"snapshot": "allbox-snap-x"})
    assert ("dsnap", "allbox-snap-x") not in state["calls"]
    state["snaps"]["allbox-snap-x"]["state"] = "active"
    assert p.call("drop_snapshot", {"snapshot": "allbox-snap-x"}) == {}
    assert "allbox-snap-x" not in state["snaps"]


def test_drop_snapshot_read_back(fake, monkeypatch):
    _, state = fake
    state["snaps"]["allbox-snap-y"] = {"state": "active", "size": (1, 1, 3)}
    p = prov()
    real = p.client

    def stubborn():
        d = real()
        d.snapshot.delete = lambda snap: None  # answers ok, keeps it
        return d

    p.client = stubborn
    with pytest.raises(ProviderError, match="still active after its delete"):
        p.call("drop_snapshot", {"snapshot": "allbox-snap-y"})


def test_create_from_checks_snapshot_first(fake):
    _, state = fake
    good = "allbox-snap-inst1234-fold5678-box11111-aaaaaaaa"
    state["snaps"][good] = {"state": "active", "size": (2, 4, 10)}
    state["snaps"]["allbox-snap-inst1234-fold5678-box11111-pending0"] = {"state": "pending", "size": (2, 4, 10)}
    p = prov(image_user="daytona", image="python:3.12")
    cases = [
        ("team-base", "image"),
        ("allbox-snap-other123-fold5678-box11111-aaaaaaaa", "image"),
        ("allbox-snap-inst1234-fold5678-box11111-pending0", "image"),
        ("allbox-snap-inst1234-fold5678-box11111-missing0", "image"),
    ]
    for name, kind in cases:
        with pytest.raises(ProviderError) as e:
            p.call("create", {"cpu": 1, "mem_gib": 1, "from": name, "labels": LAB})
        assert e.value.kind == kind, name
    with pytest.raises(ProviderError) as e:
        p.call("create", {"cpu": 4, "mem_gib": 4, "from": good, "labels": LAB})
    assert e.value.kind == "size"
    assert creates(state) == []  # nothing made, nothing paid
    out = p.call("create", {"cpu": 2, "mem_gib": 4, "disk_gib": 10, "from": good, "labels": LAB})
    c = creates(state)[0]
    assert c["snapshot"] == good and c["os_user"] == "daytona" and "image" not in c
    assert (out["cpu"], out["mem_gib"]) == (2, 4)


def test_prebuilt_and_root_images(fake):
    _, state = fake
    p = prov(prebuilt={"lean-janus": "reg.example/lean@sha256:ab"}, root_images=["reg.example/norooot:1"])
    p.call("create", {"cpu": 1, "mem_gib": 1, "prebuilt": "lean-janus"})
    assert creates(state)[-1]["image"] == "reg.example/lean@sha256:ab"
    p.call("create", {"cpu": 1, "mem_gib": 1, "prebuilt": "unmapped"})
    assert "image" not in creates(state)[-1]  # plain box from the default snapshot
    p.call("create", {"cpu": 1, "mem_gib": 1, "prebuilt": "lean-janus", "image": "alpine:3"})
    assert creates(state)[-1]["image"] == "alpine:3"
    p.call("create", {"cpu": 1, "mem_gib": 1, "image": "reg.example/norooot:1"})
    assert creates(state)[-1]["image"][0] == "layered" and "USER root" in creates(state)[-1]["image"][2]


def test_failed_create_named_box_deleted_without_ref(fake):
    sdk, state = fake
    box_uuid = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"

    def made_then_timeout(self, params, timeout=None):
        state["boxes"][box_uuid] = {"labels": params["labels"], "state": "error", "size": (1, 1, 3), "code": 0}
        raise Exception(f"Sandbox {box_uuid} was created before the timeout but did not start")

    sdk.Daytona.create = made_then_timeout
    with pytest.raises(ProviderError):
        prov().call("create", {"cpu": 1, "mem_gib": 1, "labels": {"myapp": "1"}})
    assert ("delete", box_uuid) in state["calls"] and not state["boxes"]


def test_list_marks_stopped_boxes(fake):
    _, state = fake
    p = prov()
    a = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    b = p.call("create", {"cpu": 1, "mem_gib": 1})["id"]
    p.call("pause", {"id": b})
    rows = {r["id"]: r for r in p.call("list", {})["boxes"]}
    assert "stopped" not in rows[a] and rows[b]["stopped"] == "2026-01-01T01:00:00Z"


def test_caps_advertise_snapshots():
    c = mod.DaytonaProvider(secret="", config={"platform": "v1"}).capabilities()
    assert c.snapshots and {"snapshot", "drop_snapshot", "network"} <= set(c.ops)


def test_real_sdk_snapshot_shapes():
    """The real SDK has the raw snapshot request, Image layering and a paged snapshot list as used here."""
    import inspect

    daytona = pytest.importorskip("daytona")
    if not mod._is_0x(daytona):
        pytest.importorskip("daytona.v0")
    from daytona_api_client import SandboxApi

    model = mod._snapshot_request()
    assert model is not None and model(name="allbox-snap-x").name == "allbox-snap-x"
    inspect.signature(SandboxApi.create_sandbox_snapshot).bind(None, "sid", model(name="n"))
    sdk = mod._sdk()
    sdk.Image.base("python:3.12-slim").dockerfile_commands(["USER root"])
    assert "os_user" in sdk.CreateSandboxFromSnapshotParams.model_fields
    from daytona.v0._sync.snapshot import SnapshotService

    inspect.signature(SnapshotService.list).bind(None, page=1, limit=200)
    from daytona.v0._sync.sandbox import Sandbox

    inspect.signature(Sandbox.create_snapshot).bind(None, "n", timeout=900.0)


def test_build_failed_recipe_rebuilt_not_reused(fake, monkeypatch, tmp_path):
    """Daytona keeps a failed build per recipe (#607 in nimrod's feedback): a build_failed create is retried once
    as a new recipe, and later creates of that image use the new recipe, not the cached failure."""
    sdk, state = fake
    monkeypatch.setenv("ALLBOX_STATE_DIR", str(tmp_path))
    failed = {
        "reg.example/tool:latest",
        ("layered", "reg.example/norooot:1", ("USER root", "RUN mkdir -p /work && chmod 1777 /work")),
    }
    real = sdk.Daytona.create

    def cached(self, params, timeout=None):
        if params.get("image") in failed:  # Daytona's cached answer for a recipe whose build once failed
            state["calls"].append(("create", params))
            state["boxes"]["bf1"] = {"labels": params["labels"], "state": "build_failed", "size": (1, 1, 3), "code": 0}
            raise Exception(
                "Failure during waiting for sandbox to start: Sandbox bf1 entered error state: "
                "SandboxState.BUILD_FAILED, error reason: failed to fetch oauth token: denied"
            )
        return real(self, params, timeout)

    sdk.Daytona.create = cached
    p = prov(root_images=["reg.example/norooot:1"])
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "image": "reg.example/tool:latest", "labels": {"myapp": "1"}})
    first, retry = creates(state)[-2:]
    assert first["image"] == "reg.example/tool:latest"
    assert retry["image"] == ("layered", "reg.example/tool:latest", ("LABEL allbox.rebuild=1",))
    assert ("delete", "bf1") in state["calls"] and "bf1" not in state["boxes"] and out["id"] in state["boxes"]
    n = len(creates(state))
    p.call("create", {"cpu": 1, "mem_gib": 1, "image": "reg.example/tool:latest"})
    assert len(creates(state)) == n + 1  # later creates go straight to the rebuilt recipe
    assert creates(state)[-1]["image"][2] == ("LABEL allbox.rebuild=1",)
    # a root image keeps its root layer, with the rebuild label after it
    p.call("create", {"cpu": 1, "mem_gib": 1, "image": "reg.example/norooot:1"})
    assert (
        creates(state)[-1]["image"][2][-1] == "LABEL allbox.rebuild=1" and "USER root" in creates(state)[-1]["image"][2]
    )
    # an image that fails every build: two tries, kind image, and the next create builds as rebuild 3
    failed.add(("layered", "reg.example/bad:1", ("LABEL allbox.rebuild=1",)))
    failed.add("reg.example/bad:1")
    with pytest.raises(ProviderError) as e:
        p.call("create", {"cpu": 1, "mem_gib": 1, "image": "reg.example/bad:1"})
    assert e.value.kind == "image" and "rebuild 2" in str(e.value) and "Daytona keeps a failed build" in str(e.value)
    assert mod._rebuild_gen("reg.example/bad:1", []) == 2 and not [b for b in state["boxes"] if b == "bf1"]

    # an error that is not a failed build is not retried
    def down(self, params, timeout=None):
        state["calls"].append(("create", params))
        raise Exception("ServiceUnavailable 503")

    sdk.Daytona.create = down
    n = len(creates(state))
    with pytest.raises(ProviderError):
        p.call("create", {"cpu": 1, "mem_gib": 1, "image": "reg.example/other:2"})
    assert len(creates(state)) == n + 1 and mod._rebuild_gen("reg.example/other:2", []) == 0
