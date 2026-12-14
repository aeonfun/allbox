"""Create fallback: retry a transient error, then the next provider, only when no box was made."""

from __future__ import annotations

import json

import pytest

from allbox import cli, fallback
from allbox.contract import Capabilities, Price, ProviderError
from allbox.core import Client
from allbox.guard import CostRefused
from allbox.ledger import Ledger
from allbox.registry import Registry
from allbox.router import Requirements

from .conftest import FakeProvider

SECRET = "fake-secret-value-123"


def _caps(name, price=0.05):
    return Capabilities(
        name=name,
        network=["none", "package", "open"],
        ops=["create", "exec", "put", "get", "destroy", "list", "extend"],
        labels=True,
        native_ttl=False,
        max_cpu=8,
        max_mem_gib=16,
        max_life_s=86400,
        price=Price(vcpu_hour=price),
        key_env=["FAKE_API_KEY"],
    )


class Fails(FakeProvider):
    """Fails its first N creates with ERR (a list: one error per try, the last one repeats)."""

    ERRS: list = []
    TRIES = 0

    def op_create(self, req):
        type(self).TRIES += 1
        errs = type(self).ERRS
        if errs:
            e = errs[min(type(self).TRIES, len(errs)) - 1]
            if e is not None:
                if isinstance(e, ProviderError) and e.box_id:
                    FakeProvider.BOXES[e.box_id] = {"labels": dict(req["labels"]), "created": "x"}
                raise e
        return super().op_create(req)


class Aone(Fails):
    name = "aone"
    CAPS = _caps("aone")
    ERRS: list = []
    TRIES = 0


class Btwo(Fails):
    name = "btwo"
    CAPS = _caps("btwo")
    ERRS: list = []
    TRIES = 0


class Cdear(Fails):
    name = "cdear"
    CAPS = _caps("cdear", price=50.0)  # always over a $5 cap
    ERRS: list = []
    TRIES = 0


@pytest.fixture
def mk(tmp_path, monkeypatch):
    for k in (Aone, Btwo, Cdear):
        k.ERRS, k.TRIES = [], 0
    slept: list[float] = []
    monkeypatch.setattr(fallback, "sleep", slept.append)
    real = Registry(cfg={}, scan_path=False).names()

    def make(fb=None):
        cfg = {"providers": {n: {"off": True} for n in real}}
        if fb is not None:
            cfg["fallback"] = fb
        reg = Registry(cfg=cfg, extra={"aone": Aone, "btwo": Btwo, "cdear": Cdear}, scan_path=False)
        c = Client(registry=reg, ledger=Ledger(tmp_path / "state" / "ledger.jsonl"), cfg=cfg)
        c.slept = slept
        return c

    return make


def _err(msg, kind, **kw):
    return ProviderError(msg, kind, **kw)


def test_route_lists_fallback_order(mk):
    c = mk()
    out = c.route(Requirements())
    assert out["pick"] == "aone"
    assert out["fallback"]["order"] == ["aone", "btwo"]  # cdear is over the cap, so not routed
    assert out["fallback"]["retries"] == fallback.DEFAULT_RETRIES


def test_first_quota_then_second_succeeds(mk):
    Aone.ERRS = [_err(f"cores quota reached for key {SECRET}", "quota")]
    c = mk()
    out = c.create(ttl_min=10)
    assert out["provider"] == "btwo" and out["id"]
    a, b = out["attempts"]
    assert a == {"provider": "aone", "try": 1, "kind": "quota", "error": a["error"]}
    assert SECRET not in a["error"] and "quota" in a["error"]
    assert b == {"provider": "btwo", "try": 1, "ok": True}
    assert Aone.TRIES == 1 and not c.slept  # quota is not retried on the same provider
    rows = c.ledger.rows(include_deleted=True)
    assert [r["provider"] for r in rows] == ["aone", "btwo"]
    assert rows[0]["deleted"] and not rows[1].get("deleted")


def test_unknown_outcome_no_fallback_row_pending(mk):
    Aone.ERRS = [_err("read timed out", "outage")]
    c = mk()
    with pytest.raises(ProviderError) as ei:
        c.create(ttl_min=10)
    assert Btwo.TRIES == 0 and Aone.TRIES == 1
    assert [a["provider"] for a in ei.value.attempts] == ["aone"]
    (row,) = c.ledger.rows()
    assert row["pending"] and not row.get("id")


def test_named_provider_without_fallback_never_falls_back(mk):
    Aone.ERRS = [_err("quota", "quota")]
    c = mk()
    with pytest.raises(ProviderError):
        c.create(provider="aone", ttl_min=10)
    assert Btwo.TRIES == 0


def test_named_provider_with_explicit_fallback(mk):
    Aone.ERRS = [_err("no such template", "image")]
    c = mk()
    out = c.create(provider="aone", fallback=["btwo"], ttl_min=10)
    assert out["provider"] == "btwo"
    assert [a["provider"] for a in out["attempts"]] == ["aone", "btwo"]


def test_no_fallback_flag_on_routed(mk):
    Aone.ERRS = [_err("quota", "quota")]
    c = mk()
    with pytest.raises(ProviderError):
        c.create(ttl_min=10, no_fallback=True)
    assert Btwo.TRIES == 0


def test_rate_retried_with_backoff_then_ok(mk):
    Aone.ERRS = [_err("429 too many", "rate"), _err("429 too many", "rate"), None]
    c = mk({"retries": 2, "backoff_s": 1.5})
    out = c.create(ttl_min=10)
    assert out["provider"] == "aone" and Aone.TRIES == 3
    assert c.slept == [1.5, 3.0]
    assert [(a["provider"], a["try"]) for a in out["attempts"]] == [("aone", 1), ("aone", 2), ("aone", 3)]


def test_clear_outage_retried_then_next_provider_rows_closed(mk):
    Aone.ERRS = [_err("503 Service Unavailable", "outage")]
    c = mk({"retries": 1, "backoff_s": 0})
    out = c.create(ttl_min=10)
    assert out["provider"] == "btwo" and Aone.TRIES == 2
    assert all(r["provider"] == "btwo" for r in c.ledger.rows())  # both aone rows closed: no box can exist


def test_no_box_flag_counts_as_clear(mk):
    Aone.ERRS = [_err("every region had no capacity", "outage", no_box=True)]
    c = mk({"retries": 0})
    assert c.create(ttl_min=10)["provider"] == "btwo"


def test_half_made_box_left_is_orphan_and_stops(mk):
    Aone.ERRS = [_err("setup failed; delete failed too", "quota", box_id="orph-9")]
    c = mk()
    with pytest.raises(ProviderError):
        c.create(ttl_min=10)
    assert Btwo.TRIES == 0
    (row,) = c.ledger.rows()
    assert row["id"] == "orph-9" and row["orphan"]


def test_cleaned_half_made_box_falls_back(mk):
    # the provider made a box, deleted it, then raised the cause with no box_id (create.cleanup_failed)
    Aone.ERRS = [_err("box setup hit the cores quota; box deleted", "quota")]
    c = mk()
    assert c.create(ttl_min=10)["provider"] == "btwo"


def test_cost_cap_per_attempt(mk):
    Aone.ERRS = [_err("quota", "quota")]
    c = mk()
    out = c.create(provider="aone", fallback=["cdear", "btwo"], ttl_min=60)
    assert out["provider"] == "btwo" and Cdear.TRIES == 0
    kinds = [(a["provider"], a.get("kind")) for a in out["attempts"]]
    assert kinds == [("aone", "quota"), ("cdear", "cost"), ("btwo", None)]


def test_cost_cap_alone_still_refuses(mk):
    c = mk()
    with pytest.raises(CostRefused):
        c.create(provider="cdear", ttl_min=60)


def test_max_providers(mk):
    Aone.ERRS = [_err("quota", "quota")]
    c = mk({"max_providers": 1})
    with pytest.raises(ProviderError) as ei:
        c.create(ttl_min=10)
    assert Btwo.TRIES == 0 and len(ei.value.attempts) == 1


def test_all_fail_raises_last_with_every_attempt(mk):
    Aone.ERRS = [_err("quota", "quota")]
    Btwo.ERRS = [_err("bad key", "auth")]
    c = mk()
    with pytest.raises(ProviderError) as ei:
        c.create(ttl_min=10)
    assert ei.value.kind == "auth"
    assert [(a["provider"], a["kind"]) for a in ei.value.attempts] == [("aone", "quota"), ("btwo", "auth")]
    assert not c.ledger.rows()


def test_dry_run_shows_order(mk):
    c = mk()
    out = c.create(ttl_min=10, dry_run=True)
    assert out["provider"] == "aone" and out["fallback"]["order"] == ["aone", "btwo"]
    assert out["route"]["pick"] == "aone" and not c.ledger.rows()


def test_cli_json_lists_attempts(mk, capsys, monkeypatch):
    Aone.ERRS = [_err(f"quota {SECRET}", "quota")]
    Btwo.ERRS = [_err("bad key", "auth")]
    c = mk()
    monkeypatch.setattr(cli, "Client", lambda: c)
    assert cli.main(["create", "--ttl", "10", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["kind"] == "auth" and [a["provider"] for a in out["attempts"]] == ["aone", "btwo"]
    assert SECRET not in json.dumps(out)


def test_cli_fallback_flag(mk, capsys):
    Aone.ERRS = [_err("quota", "quota")]
    c = mk()
    assert cli.run(["create", "-p", "aone", "--fallback", "btwo", "--ttl", "10"], client=c) == 0
    text = capsys.readouterr().out
    assert "try aone #1: quota" in text and text.strip().splitlines()[-1].startswith("btwo ")


def test_cli_route_prints_order(mk, capsys):
    c = mk()
    assert cli.run(["route"], client=c) == 0
    assert "create tries: aone, btwo" in capsys.readouterr().out
