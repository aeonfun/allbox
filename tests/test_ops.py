"""snapshot, snapshots, snapshot-rm, pause, resume, url, net and create --from (allbox/ops.py), offline."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path

import pytest

from allbox import cli, config
from allbox.contract import Capabilities, Price, ProviderError
from allbox.core import Client
from allbox.guard import Refused
from allbox.ledger import Ledger, iso, now
from allbox.registry import Registry

from .conftest import FakeProvider


def sh(argv) -> tuple[int, dict]:
    """`allbox --json ...` through main (exit codes included), on the built-in local provider."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(["--json", *argv])
    return code, json.loads(buf.getvalue().strip().splitlines()[-1])


def local_client(**options) -> Client:
    return Client(registry=Registry(cfg={"providers": {"local": {"options": options}}}, scan_path=False))


class FakeOps(FakeProvider):
    """A provider with every optional op and a native TTL (like e2b)."""

    name = "fakeops"
    URL = "https://8080-box.example.dev/"
    CAPS = Capabilities(
        name="fakeops",
        network=["none", "package", "open"],
        ops=["create", "exec", "put", "get", "destroy", "list", "pause", "resume", "url", "network"],
        labels=True,
        native_ttl=True,
        pause=True,
        set_network=True,
        max_cpu=8,
        max_mem_gib=16,
        max_life_s=86400,
        price=Price(vcpu_hour=0.05),
        key_env=["FAKE_API_KEY"],
    )

    def op_pause(self, req):
        return {}

    def op_resume(self, req):
        return {}

    def op_url(self, req):
        return {"url": self.URL}

    def op_network(self, req):
        return {}


@pytest.fixture
def fclient(tmp_path):
    reg = Registry(cfg={}, extra={"fake": FakeProvider, "fakeops": FakeOps}, scan_path=False)
    return Client(registry=reg, ledger=Ledger(tmp_path / "state" / "ledger.jsonl"))


# ------------------------------------------------------------ snapshots


def test_snapshot_create_from_and_drop_cli():
    code, box = sh(["create", "-p", "local", "--ttl", "10", "--name", "s1"])
    assert code == 0
    assert sh(["exec", "s1", "--", "sh", "-c", "echo kept > /work/f.txt"])[0] == 0
    code, snap = sh(["snapshot", "s1"])
    assert code == 0 and snap["ready"] is True and snap["provider"] == "local" and snap["box"] == box["id"]
    sid = snap["snapshot"]

    code, ls = sh(["snapshots"])
    assert code == 0
    assert [(x["snapshot"], x["state"], x["mine"]) for x in ls["snapshots"]] == [(sid, "active", True)]

    code, b2 = sh(["create", "--from", sid, "--ttl", "10", "--name", "s2"])  # no -p: the ledger names local
    assert code == 0 and b2["provider"] == "local" and b2["from"] == sid
    assert sh(["exec", "s2", "--", "cat", "/work/f.txt"])[1]["stdout"] == "kept\n"

    code, gone = sh(["snapshot-rm", "-p", "local", sid])
    assert code == 0 and gone["state"] == "dropped"
    assert sh(["snapshots"])[1]["snapshots"] == []
    code, err = sh(["snapshot-rm", "-p", "local", sid])  # now no row of ours: refused, never sent
    assert code == 2 and err["kind"] == "refused"
    assert sh(["rm", "s1", "s2"])[0] == 0


def test_snapshot_no_wait_and_saving_state():
    c = local_client(async_snapshots=True)
    c.create(provider="local", ttl_min=10, name="a")
    out = c.snapshot("a", wait=False)
    assert out["ready"] is False and "saving" in out["hint"]
    [row] = c.snapshots("local")["snapshots"]
    assert row["state"] == "saving"
    with pytest.raises(ProviderError) as e:  # a create from a snapshot still saving: kind image, no box made
        c.create(from_snapshot=out["snapshot"], ttl_min=10)
    assert e.value.kind == "image"


def test_snapshot_refuses_foreign_and_unknown(fclient):
    c = local_client()
    c.create(provider="local", ttl_min=10, name="a")
    sid = c.snapshot("a")["snapshot"]
    # another install's row in the snapshot ledger is not ours
    led = Ledger(c.ledger.path.parent / "snapshots.jsonl")
    led.append({"key": "s:other", "provider": "local", "owner": "someone-else", "snapshot": "snap-x"})
    code, err = sh(["snapshot-rm", "-p", "local", "snap-x"])
    assert code == 2 and "foreign" in err["error"]
    # our ledger row, but the provider lists it under another install label: refused, not touched
    meta = Path(config.state_dir()) / "local" / sid / "meta.json"
    m = json.loads(meta.read_text())
    m["labels"]["install"] = "0123456789abcdef"
    meta.write_text(json.dumps(m))
    code, err = sh(["snapshot-rm", "-p", "local", sid])
    assert code == 2 and "another install" in err["error"]
    assert meta.exists()
    # -p is required
    code, err = sh(["snapshot-rm", sid])
    assert code == 64
    # a box this install did not make
    code, err = sh(["snapshot", "nope"])
    assert code == 2 and err["kind"] == "refused"


def test_snapshot_unsupported_provider(fclient):
    fclient.create(provider="fake", ttl_min=10, name="f")
    with pytest.raises(ProviderError) as e:
        fclient.snapshot("f")
    assert e.value.kind == "unsupported" and "provider fake cannot snapshot" in str(e.value)
    with pytest.raises(ProviderError) as e:
        fclient.snapshot_rm("fake", "x")
    assert e.value.kind == "unsupported"


def test_create_from_needs_provider_or_own_snapshot():
    code, err = sh(["create", "--from", "snap-nothere", "--ttl", "5"])
    assert code == 2 and "-p" in err["error"]
    code, err = sh(["create", "-p", "local", "--from", "snap-nothere", "--ttl", "5"])
    assert code == 1 and err["kind"] == "image"
    assert sh(["ls"])[1]["boxes"] == []  # the failed create closed its row


def test_create_from_refuses_other_provider():
    c = local_client()
    c.create(provider="local", ttl_min=10, name="a")
    sid = c.snapshot("a")["snapshot"]
    with pytest.raises(Refused, match="made on local"):
        c.create(provider="e2b", from_snapshot=sid, ttl_min=5)


def test_snapshot_lost_answer_found_by_tail():
    c = local_client(fail_snapshot_start=True)
    c.create(provider="local", ttl_min=10, name="a")
    with pytest.raises(ProviderError):
        c.snapshot("a", wait=False)  # the save was made, the answer lost
    [row] = c.snapshots()["snapshots"]
    assert row["snapshot"].startswith("snap-") and row["state"] == "active"


# ------------------------------------------------------------ pause, resume


def test_pause_resume_local_cli():
    sh(["create", "-p", "local", "--ttl", "10", "--name", "p1"])
    code, out = sh(["pause", "p1"])
    assert code == 0 and out["state"] == "paused" and out["paused"]
    assert sh(["ls"])[1]["boxes"][0]["paused"]
    code, err = sh(["exec", "p1", "--", "true"])
    assert code == 1 and "paused" in err["error"]
    code, out = sh(["resume", "p1"])
    assert code == 0 and out["state"] == "running" and "paused" not in out
    assert sh(["exec", "p1", "--", "true"])[0] == 0
    sh(["rm", "p1"])


def test_resume_refused_past_ttl():
    c = local_client()
    box = c.create(provider="local", ttl_min=10, name="a")
    c.pause("a")
    c.ledger.append({"key": box["key"], "expires": iso(now() - timedelta(minutes=1))})
    with pytest.raises(Refused, match="past its TTL"):
        c.resume("a")
    assert c.reap()["reaped"][0]["state"] == "deleted"  # a paused box is still reaped


def test_pause_native_ttl_starts_reaper_and_resume_sends_life_left(fclient, monkeypatch):
    spawned = []
    monkeypatch.setattr(fclient, "spawn_reaper", lambda k, p: spawned.append((k, p)))
    box = fclient.create(provider="fakeops", ttl_min=30, name="n")
    assert spawned == []  # native TTL: no reaper at create
    fclient.pause("n")
    assert spawned == [(box["key"], "fakeops")]
    FakeProvider.CALLS.clear()
    fclient.resume("n")
    [(op, req)] = [(o, r) for o, r in FakeProvider.CALLS if o == "resume"]
    assert 29 * 60 <= req["life_s"] <= 30 * 60


def test_pause_unsupported(fclient):
    fclient.create(provider="fake", ttl_min=10, name="f")
    for fn in (fclient.pause, fclient.resume):
        with pytest.raises(ProviderError) as e:
            fn("f")
        assert e.value.kind == "unsupported" and "provider fake cannot" in str(e.value)


# ------------------------------------------------------------ url


def test_url_local_and_bad_port():
    sh(["create", "-p", "local", "--ttl", "10", "--name", "u1"])
    code, out = sh(["url", "u1", "8080"])
    assert code == 0 and out["url"] == "http://127.0.0.1:8080/" and "token_needed" not in out
    code, err = sh(["url", "u1", "70000"])
    assert code == 2
    sh(["rm", "u1"])


def test_url_token_hidden_unless_show_token():
    c = local_client(url_token="tok-abcdef123456")
    c.create(provider="local", ttl_min=10, name="a")
    out = c.url("a", 3000)
    assert out["url"] == "http://127.0.0.1:3000/" and out["token_needed"] is True and "--show-token" in out["hint"]
    full = c.url("a", 3000, show_token=True)
    assert full["url"] == "http://127.0.0.1:3000/?token=tok-abcdef123456"
    # the URL never lands in the ledger with its token
    assert "tok-abcdef" not in c.ledger.path.read_text()


def test_url_never_shows_account_key(fclient, monkeypatch):
    monkeypatch.setattr(FakeOps, "URL", "https://x.dev/?k=fake-secret-value-123")
    fclient.create(provider="fakeops", ttl_min=10, name="n")
    fclient.registry.key("fakeops")  # resolve it, so scrub knows it
    out = fclient.url("n", 80, show_token=True)
    assert "fake-secret-value-123" not in json.dumps(out)


def test_url_unsupported(fclient):
    fclient.create(provider="fake", ttl_min=10, name="f")
    with pytest.raises(ProviderError) as e:
        fclient.url("f", 80)
    assert e.value.kind == "unsupported"


# ------------------------------------------------------------ net


def test_net_local_cli():
    sh(["create", "-p", "local", "--ttl", "10", "--name", "n1"])
    code, out = sh(["net", "n1", "open"])
    assert code == 0 and out["network"] == "open"
    code, err = sh(["net", "n1", "none"])  # local declares open only: never "best effort"
    assert code == 1 and err["kind"] == "unsupported"
    code, err = sh(["net", "n1", "open", "--host", "pypi.org"])
    assert code == 2
    code, err = sh(["net", "n1", "closed"])
    assert code == 64
    sh(["rm", "n1"])


def test_net_updates_ledger(fclient):
    box = fclient.create(provider="fakeops", ttl_min=10, name="n")
    out = fclient.net("n", "package", hosts=["example.org"])
    assert out["network"] == "package"
    assert fclient.ledger.get(box["key"])["hosts"] == ["example.org"]
    fclient.create(provider="fake", ttl_min=10, name="f")
    with pytest.raises(ProviderError) as e:
        fclient.net("f", "none")
    assert e.value.kind == "unsupported"


def test_foreign_box_refused_everywhere(fclient):
    FakeProvider.BOXES["alien"] = {"labels": {}, "created": "2026-01-01T00:00:00+00:00"}
    for fn in (
        lambda: fclient.pause("alien"),
        lambda: fclient.resume("alien"),
        lambda: fclient.url("alien", 80),
        lambda: fclient.net("alien", "open"),
        lambda: fclient.snapshot("alien"),
    ):
        with pytest.raises(Refused):
            fn()


def test_live_labels_checked(fclient):
    box = fclient.create(provider="fakeops", ttl_min=10, name="n")
    FakeProvider.BOXES[box["id"]]["labels"]["allbox-owner"] = "someone-else"
    with pytest.raises(Refused, match="labels"):
        fclient.pause("n")


# ------------------------------------------------------------ MCP


def test_mcp_ops_tools(tmp_path):
    pytest.importorskip("mcp")
    from allbox.mcp import build_server

    from .test_mcp import call

    cfg = {"mcp": {"allow_local": True, "root": str(tmp_path)}}
    srv = build_server(Client(registry=Registry(cfg=cfg, scan_path=False)))
    call(srv, "create", {"provider": "local", "ttl_min": 10, "name": "m1"})
    snap = call(srv, "snapshot", {"box": "m1"})
    assert snap["ready"] is True
    assert call(srv, "snapshots")["snapshots"][0]["snapshot"] == snap["snapshot"]
    b2 = call(srv, "create", {"provider": "local", "ttl_min": 10, "name": "m2", "from_snapshot": snap["snapshot"]})
    assert b2["from"] == snap["snapshot"]
    assert call(srv, "pause", {"box": "m1"})["state"] == "paused"
    assert call(srv, "resume", {"box": "m1"})["state"] == "running"
    assert call(srv, "url", {"box": "m1", "port": 8000})["url"] == "http://127.0.0.1:8000/"
    assert call(srv, "net", {"box": "m1", "network": "open"})["network"] == "open"
    bad = call(srv, "net", {"box": "m1", "network": "none"})
    assert bad["_error"]["kind"] == "unsupported"
    assert call(srv, "snapshot_rm", {"provider": "local", "snapshot": snap["snapshot"]})["state"] == "dropped"
    assert call(srv, "snapshot_rm", {"provider": "local", "snapshot": snap["snapshot"]})["_error"]["exit"] == 2
    call(srv, "rm", {"boxes": ["m1", "m2"]})


def test_mcp_ops_annotations(tmp_path):
    pytest.importorskip("mcp")
    anyio = pytest.importorskip("anyio")
    from allbox.mcp import build_server

    tools = {t.name: t for t in anyio.run(build_server(local_client()).list_tools)}

    def hint(name, k):
        return tools[name].annotations.model_dump(by_alias=True)[k]

    assert hint("snapshot_rm", "destructiveHint") is True
    assert hint("snapshots", "readOnlyHint") is True
    assert hint("pause", "readOnlyHint") is False
