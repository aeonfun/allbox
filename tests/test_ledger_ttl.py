from __future__ import annotations

import threading
from datetime import timedelta

from open_sandbox.ledger import Ledger, iso, now

from .conftest import FakeProvider


def test_ledger_merges_events_by_key(tmp_path):
    lg = Ledger(tmp_path / "l.jsonl")
    lg.append({"key": "b:1", "id": None, "name": "x"})
    lg.append({"key": "b:1", "id": "abc"})
    lg.append({"key": "b:2", "id": "def"})
    lg.mark_deleted("b:2", note="gone")
    rows = lg.rows()
    assert [r["id"] for r in rows] == ["abc"]
    assert rows[0]["name"] == "x"
    assert len(lg.rows(include_deleted=True)) == 2
    assert lg.find("x")[0]["key"] == "b:1"


def test_ledger_skips_torn_line(tmp_path):
    p = tmp_path / "l.jsonl"
    lg = Ledger(p)
    lg.append({"key": "b:1", "id": "a"})
    with open(p, "a") as f:
        f.write('{"key": "b:2", "id"')
    assert [r["key"] for r in lg.rows()] == ["b:1"]


def test_ledger_concurrent_appends(tmp_path):
    lg = Ledger(tmp_path / "l.jsonl")

    def w(i):
        for j in range(50):
            lg.append({"key": f"b:{i}-{j}", "n": j})

    ts = [threading.Thread(target=w, args=(i,)) for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(lg.rows()) == 400


def _expire(client, key):
    client.ledger.append({"key": key, "expires": iso(now() - timedelta(minutes=1))})


def test_ls_flags_expired_and_reap_deletes_own_only(client):
    a = client.create(provider="fake", ttl_min=30)
    b = client.create(provider="fake", ttl_min=30)
    FakeProvider.BOXES["foreign"] = {"labels": {}, "created": "x"}
    _expire(client, a["key"])
    ls = client.ls()
    flags = {x["id"]: x["expired"] for x in ls["boxes"]}
    assert flags == {a["id"]: True, b["id"]: False}
    assert ls["expired"] == 1
    out = client.reap()
    assert [x["id"] for x in out["reaped"]] == [a["id"]]
    assert set(FakeProvider.BOXES) == {b["id"], "foreign"}
    assert client.ledger.get(a["key"])["note"] == "TTL reached"


def test_reap_dry_run_deletes_nothing(client):
    a = client.create(provider="fake", ttl_min=30)
    _expire(client, a["key"])
    out = client.reap(dry_run=True)
    assert out["reaped"][0]["would"] == "delete"
    assert a["id"] in FakeProvider.BOXES


def test_reap_refuses_relabelled_box(client):
    a = client.create(provider="fake", ttl_min=30)
    _expire(client, a["key"])
    FakeProvider.BOXES[a["id"]]["labels"]["osb-ref"] = "other"
    out = client.reap()
    assert not out["reaped"] and out["errors"][0]["refused"]
    assert a["id"] in FakeProvider.BOXES


def test_ls_all_shows_foreign_read_only(client):
    client.create(provider="fake", ttl_min=30)
    FakeProvider.BOXES["foreign"] = {"labels": {"x": "1"}, "created": "x"}
    out = client.ls(all_boxes=True, provider="fake")
    assert [f["id"] for f in out["foreign"]] == ["foreign"]
    assert out["foreign"][0]["read_only"] is True


def test_pending_row_resolved_by_ref_label(client):
    box = client.create(provider="fake", ttl_min=30)
    client.ledger.append({"key": box["key"], "id": None, "pending": True})  # crash after create
    client.ls()
    assert client.ledger.get(box["key"])["id"] == box["id"]


def test_cost_reports_spend(client):
    box = client.create(provider="fake", cpu=2, mem_gib=2, ttl_min=60)
    client.ledger.append({"key": box["key"], "created": iso(now() - timedelta(hours=2))})
    out = client.cost()
    assert out["boxes"][0]["run_h"] >= 1.99
    assert abs(out["total_usd"] - 0.24) < 0.01  # (2 x 0.05 + 2 x 0.01) x 2 h
