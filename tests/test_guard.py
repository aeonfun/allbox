from __future__ import annotations

from datetime import timedelta

import pytest

from allbox import guard
from allbox.contract import ProviderError
from allbox.guard import CostRefused, Refused
from allbox.ledger import iso, now

from .conftest import FakeProvider


def test_create_labels_box_and_writes_ledger(client):
    box = client.create(provider="fake", cpu=2, mem_gib=4, ttl_min=30)
    live = FakeProvider.BOXES[box["id"]]["labels"]
    assert live[guard.MARK_LABEL] == "1"
    assert live[guard.OWNER_LABEL] == client.owner
    assert len(live[guard.REF_LABEL]) == 16
    row = client.ledger.get(box["key"])
    assert row["ref"] == live[guard.REF_LABEL] and row["pending"] is False
    assert row["expires"] and not box["expired"]


def test_refuses_box_not_in_ledger(client):
    FakeProvider.BOXES["foreign-1"] = {"labels": {"team": "x"}, "created": "2026-01-01T00:00:00+00:00"}
    with pytest.raises(Refused):
        client.exec("foreign-1", "echo hi")
    with pytest.raises(Refused):
        client.rm(["foreign-1"])
    assert "foreign-1" in FakeProvider.BOXES


def test_one_foreign_target_refuses_whole_list(client):
    mine = client.create(provider="fake", ttl_min=10)
    FakeProvider.BOXES["foreign-2"] = {"labels": {}, "created": "x"}
    with pytest.raises(Refused):
        client.rm([mine["id"], "foreign-2"])
    assert mine["id"] in FakeProvider.BOXES, "nothing is deleted when any target is foreign"


def test_live_label_mismatch_refused(client):
    box = client.create(provider="fake", ttl_min=10)
    FakeProvider.BOXES[box["id"]]["labels"][guard.OWNER_LABEL] = "someone-else"
    with pytest.raises(Refused):
        client.rm([box["id"]])
    assert box["id"] in FakeProvider.BOXES


def test_box_missing_from_list_still_gets_destroy(client):
    box = client.create(provider="fake", ttl_min=10)
    FakeProvider.BOXES.pop(box["id"])
    out = client.rm([box["id"]])
    assert out["removed"][0]["state"] == "gone"
    # a list may skip stopped boxes or paginate: destroy is still sent (gone = success)
    assert any(op == "destroy" for op, _ in FakeProvider.CALLS)
    assert client.ledger.get(box["key"])["deleted"]


def test_other_owner_row_refused(client):
    box = client.create(provider="fake", ttl_min=10)
    client.ledger.append({"key": box["key"], "owner": "not-me"})
    with pytest.raises(Refused):
        client.exec(box["id"], "echo")


def test_rm_mine_only_touches_own(client):
    a = client.create(provider="fake", ttl_min=10)
    b = client.create(provider="fake", ttl_min=10)
    FakeProvider.BOXES["foreign-3"] = {"labels": {}, "created": "x"}
    out = client.rm(mine=True)
    assert {x["id"] for x in out["removed"]} == {a["id"], b["id"]}
    assert list(FakeProvider.BOXES) == ["foreign-3"]


def test_cost_cap_refuses_and_override_allows(client):
    # 8 vCPU x 0.05 + 16 GiB x 0.01 = 0.56/h; 24 h = 13.44 > default cap 5
    with pytest.raises(CostRefused) as e:
        client.create(provider="fake", cpu=8, mem_gib=16, ttl_min=24 * 60)
    assert e.value.exit_code == 4
    assert not FakeProvider.BOXES
    box = client.create(provider="fake", cpu=8, mem_gib=16, ttl_min=24 * 60, max_usd=20)
    assert box["id"] in FakeProvider.BOXES


def test_cost_cap_env(client, monkeypatch):
    monkeypatch.setenv("ALLBOX_MAX_USD", "0.01")
    with pytest.raises(CostRefused):
        client.create(provider="fake", cpu=1, mem_gib=1, ttl_min=60)


def test_ttl_zero_needs_keep_and_provider_without_cap(client):
    with pytest.raises(Refused):
        client.create(provider="fake", ttl_min=0)
    with pytest.raises(Refused):  # fake has a 24 h max life
        client.create(provider="fake", ttl_min=0, keep=True)
    box = client.create(provider="fakenl", ttl_min=0, keep=True, max_usd=100)
    assert box.get("expires") is None


def test_ttl_over_max_life_refused(client):
    with pytest.raises(Refused):
        client.create(provider="fake", ttl_min=25 * 60, max_usd=1000)


def test_size_and_network_checks(client):
    with pytest.raises(ProviderError) as e:
        client.create(provider="fake", cpu=64)
    assert e.value.kind == "size"
    with pytest.raises(ProviderError) as e:
        client.create(provider="fakenl", network="none")
    assert e.value.kind == "unsupported"


def test_reserved_label_refused(client):
    with pytest.raises(Refused):
        client.create(provider="fake", labels={guard.OWNER_LABEL: "spoof"})


def test_duplicate_name_refused(client):
    client.create(provider="fake", name="same", ttl_min=5)
    with pytest.raises(Refused):
        client.create(provider="fake", name="same", ttl_min=5)


def test_failed_create_kind_other_keeps_row_pending(client):
    with pytest.raises(ProviderError):
        client.create(provider="fake", image="boom", ttl_min=5)
    rows = client.ledger.rows(include_deleted=True)
    # kind "other" after the call: a box may exist, so the row stays pending for ls to find by ref label
    assert rows and not rows[0].get("deleted") and rows[0]["pending"]
    assert "fake-secret-value-123" not in rows[0]["note"]


def test_extend_rechecks_cost_and_sets_expiry(client):
    box = client.create(provider="fake", ttl_min=10)
    out = client.extend(box["id"], minutes=120)
    assert out["expires"] > box["expires"]
    with pytest.raises(CostRefused):
        client.extend(box["id"], minutes=23 * 60, max_usd=0.01)


def test_extend_respects_provider_max_life(client):
    box = client.create(provider="fake", ttl_min=10)
    client.ledger.append({"key": box["key"], "created": iso(now() - timedelta(hours=23))})
    with pytest.raises(Refused):
        client.extend(box["id"], minutes=120)
