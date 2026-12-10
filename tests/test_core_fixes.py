"""Core safety fixes: failed creates, pending rows, rm errors, reaper retries, caps, ledger and owner id."""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest

from allbox import config, reaper
from allbox.contract import Capabilities, Price, ProviderError
from allbox.core import Client, _clean_access
from allbox.guard import CostRefused, Refused
from allbox.ledger import Ledger, iso, now
from allbox.registry import Registry

from .conftest import FakeNoLabels, FakeProvider


def _client(tmp_path, cfg=None, **extra):
    reg = Registry(cfg=cfg or {}, extra={"fake": FakeProvider, "fakenl": FakeNoLabels, **extra}, scan_path=False)
    return Client(registry=reg, ledger=Ledger(tmp_path / "state" / "ledger.jsonl"))


def _age(client, key, hours):
    client.ledger.append({"key": key, "created": iso(now() - timedelta(hours=hours))})


def _expire(client, key):
    client.ledger.append({"key": key, "expires": iso(now() - timedelta(minutes=1))})


# ------------------------------------------------------------ C4 failed create


class FailCreate(FakeProvider):
    KIND = "auth"
    BOX_ID: str | None = None

    def op_create(self, req):
        if self.BOX_ID:
            FakeProvider.BOXES[self.BOX_ID] = {"labels": dict(req["labels"]), "created": "x"}
        raise ProviderError("create broke", self.KIND, box_id=self.BOX_ID)


@pytest.mark.parametrize("kind", ["auth", "quota", "size", "image", "bad_request", "credit"])
def test_pre_create_error_closes_row(tmp_path, kind):
    FailCreate.KIND, FailCreate.BOX_ID = kind, None
    c = _client(tmp_path, failc=FailCreate)
    with pytest.raises(ProviderError):
        c.create(provider="failc", ttl_min=5)
    (row,) = c.ledger.rows(include_deleted=True)
    assert row["deleted"] and row["note"].startswith("create failed")


@pytest.mark.parametrize("kind", ["outage", "transfer", "other"])
def test_post_call_error_keeps_row_pending(tmp_path, kind):
    FailCreate.KIND, FailCreate.BOX_ID = kind, None
    c = _client(tmp_path, failc=FailCreate)
    with pytest.raises(ProviderError):
        c.create(provider="failc", ttl_min=5)
    (row,) = c.ledger.rows()
    assert row["pending"] and not row.get("id")


def test_orphan_box_id_kept_live_and_reaped(tmp_path):
    FailCreate.KIND, FailCreate.BOX_ID = "outage", "orph-1"
    c = _client(tmp_path, failc=FailCreate)
    with pytest.raises(ProviderError):
        c.create(provider="failc", ttl_min=5)
    (row,) = c.ledger.rows()
    assert row["id"] == "orph-1" and row["orphan"] and not row["pending"]
    ls = c.ls()
    assert ls["boxes"][0]["orphan"] and ls["boxes"][0]["expired"]
    out = c.reap()
    assert [x["id"] for x in out["reaped"]] == ["orph-1"]
    assert "orph-1" not in FakeProvider.BOXES
    FailCreate.BOX_ID = None


# ------------------------------------------------------------ C5 pending rows


def test_pending_without_labels_becomes_unknown_not_deleted(client):
    client.ledger.append(
        {"key": "b:p1", "provider": "fakenl", "id": None, "owner": client.owner, "ref": "r", "name": "n1"}
    )
    _age(client, "b:p1", 2)
    ls = client.ls()
    assert ls["unknown"] == 1
    row = client.ledger.get("b:p1")
    assert not row.get("deleted") and row["unknown"] and "console" in row["note"]
    with pytest.raises(Refused):
        client.rm(["b:p1"])
    out = client.rm(["b:p1"], forget=True)
    assert out["forgotten"] == ["b:p1"] and client.ledger.get("b:p1")["deleted"]


def test_pending_with_labels_and_empty_list_closes_after_an_hour(client):
    client.ledger.append({"key": "b:p2", "provider": "fake", "id": None, "owner": client.owner, "ref": "nope"})
    client.ls()
    assert not client.ledger.get("b:p2").get("deleted")  # too young
    _age(client, "b:p2", 2)
    client.ls()
    assert client.ledger.get("b:p2")["deleted"]


def test_forget_refuses_live_boxes(client):
    box = client.create(provider="fake", ttl_min=5)
    with pytest.raises(Refused):
        client.rm([box["key"]], forget=True)


# ------------------------------------------------------------ C6 ids compared as text


class IntIds(FakeProvider):
    def op_list(self, req):
        out = super().op_list(req)
        for b in out["boxes"]:
            b["id"] = int(b["id"].split("-")[1]) if b["id"].startswith("fb-") else b["id"]
        return out

    def op_create(self, req):
        out = super().op_create(req)
        return {**out, "id": out["id"]}


def test_verify_live_compares_ids_as_text(tmp_path):
    from allbox import guard

    c = _client(tmp_path)
    box = c.create(provider="fake", ttl_min=5)
    row = c.ledger.get(box["key"])
    row = {**row, "id": box["id"].split("-")[1]}
    p = IntIds(secret="")
    assert guard.verify_live(p, FakeProvider.CAPS, row, c.owner) == "ok"


# ------------------------------------------------------------ C10 rm keeps going


class FlakyDestroy(FakeProvider):
    FAIL: set[str] = set()

    def op_destroy(self, req):
        if req["id"] in self.FAIL:
            raise ProviderError("provider 503", "outage")
        return super().op_destroy(req)


def test_rm_continues_past_errors(tmp_path):
    c = _client(tmp_path, flaky=FlakyDestroy)
    a = c.create(provider="flaky", ttl_min=5)
    b = c.create(provider="flaky", ttl_min=5)
    FlakyDestroy.FAIL = {a["id"]}
    out = c.rm([a["id"], b["id"]])
    assert [x["id"] for x in out["removed"]] == [b["id"]]
    assert out["errors"][0]["id"] == a["id"] and "503" in out["errors"][0]["error"]
    FlakyDestroy.FAIL = set()


# ------------------------------------------------------------ C3 + C7 reaper


def test_reaper_retries_until_deleted_and_logs_failures(tmp_path):
    c = _client(tmp_path, flaky=FlakyDestroy)
    box = c.create(provider="flaky", ttl_min=5)
    c.ledger.append({"key": box["key"], "reaper_token": "tok"})
    _expire(c, box["key"])
    FlakyDestroy.FAIL = {box["id"]}
    waits = []

    def sleep(s):
        waits.append(s)
        assert c.ledger.get(box["key"])["reap_error"]  # ls can flag it while the reaper waits
        assert c.ls()["reap_failed"] == 1
        if len(waits) == 2:
            FlakyDestroy.FAIL = set()

    assert reaper.run(c, box["key"], "tok", sleep=sleep) == 0
    assert waits == [60.0, 120.0]
    assert c.ledger.get(box["key"])["deleted"] and box["id"] not in FakeProvider.BOXES


def test_reaper_gives_up_after_deadline(tmp_path):
    c = _client(tmp_path, cfg={"reaper_deadline_h": 0}, flaky=FlakyDestroy)
    box = c.create(provider="flaky", ttl_min=5)
    _expire(c, box["key"])
    FlakyDestroy.FAIL = {box["id"]}
    assert reaper.run(c, box["key"], "", sleep=lambda s: None) == 1
    assert not c.ledger.get(box["key"]).get("deleted")
    FlakyDestroy.FAIL = set()


def test_reaper_quits_when_token_changes(tmp_path):
    c = _client(tmp_path)
    box = c.create(provider="fake", ttl_min=5)
    c.ledger.append({"key": box["key"], "reaper_token": "newer"})
    assert reaper.run(c, box["key"], "older", sleep=lambda s: pytest.fail("should not wait")) == 0
    assert box["id"] in FakeProvider.BOXES


def test_spawn_reaper_writes_token_first_and_runs_in_state_dir(client, monkeypatch):
    seen = {}

    class P:
        pid = 4242

        def __init__(self, argv, **kw):
            seen["kw"] = kw
            seen["row"] = dict(client.ledger.get(key))
            self.stdin = self

        def write(self, data):
            seen["stdin"] = data

        def close(self):
            pass

    box = client.create(provider="fake", ttl_min=5)
    key = box["key"]
    monkeypatch.delenv("ALLBOX_NO_REAPER")
    monkeypatch.setattr("allbox.core.subprocess.Popen", P)
    pid = client.spawn_reaper(key, "fake")
    token = seen["row"]["reaper_token"]
    assert pid == 4242 and token and seen["stdin"].decode().splitlines()[1] == token
    assert str(seen["kw"]["cwd"]) == str(config.state_dir())
    assert "FAKE_API_KEY" not in seen["kw"]["env"]
    assert client.ledger.get(key)["reaper_pid"] == 4242


# ------------------------------------------------------------ C8 total cap


def test_extend_refuses_past_total_cap(client):
    # fakenl: $1/h, no max life; cap $5 per window, total default 4 x 5 = $20
    box = client.create(provider="fakenl", ttl_min=60, max_usd=5)
    assert client.ledger.get(box["key"])["max_total_usd"] == 20
    client.extend(box["id"], minutes=60)  # fine: ~$0 spent + $1
    _age(client, box["key"], 19.5)  # ~ $19.5 spent so far
    with pytest.raises(CostRefused, match="total cap"):
        client.extend(box["id"], minutes=60)


def test_total_cap_from_config(tmp_path):
    c = _client(tmp_path, cfg={"max_total_usd": 1.5})
    box = c.create(provider="fakenl", ttl_min=60)
    _age(c, box["key"], 1)  # ~ $1 spent
    with pytest.raises(CostRefused):
        c.extend(box["id"], minutes=60)


# ------------------------------------------------------------ C15 keep


def test_keep_implies_no_ttl_and_refuses_a_ttl(client):
    out = client.create(provider="fakenl", keep=True, max_usd=100, dry_run=True)
    assert out["ttl_min"] is None and out["keep"]
    with pytest.raises(Refused, match="--keep"):
        client.create(provider="fakenl", keep=True, ttl_min=30, dry_run=True)


# ------------------------------------------------------------ C20 + C21 create answers


def test_access_fields_scrubbed():
    assert _clean_access("url", "https://user:pw@x.example.com:8443/p?token=abc#f") == "https://x.example.com:8443/p"
    assert _clean_access("ssh", "ssh ABCDEFGHIJKLMNOPQRSTUVWX@ssh.example.com") == "ssh <token>@ssh.example.com"
    assert _clean_access("ssh", "ssh root@1.2.3.4") == "ssh root@1.2.3.4"


class BigBox(FakeProvider):
    CAPS = Capabilities(
        name="big", network=["open"], labels=True, max_cpu=64, price=Price(vcpu_hour=1.0), key_env=["FAKE_API_KEY"]
    )

    def op_create(self, req):
        out = super().op_create(req)
        return {**out, "cpu": 16, "url": "https://a.example.com/?token=sekret"}


def test_bigger_box_than_asked_rechecks_cap_and_deletes(tmp_path):
    c = _client(tmp_path, big=BigBox)
    with pytest.raises(CostRefused, match="bigger box"):
        c.create(provider="big", cpu=1, ttl_min=60, max_usd=5)
    assert not FakeProvider.BOXES
    (row,) = c.ledger.rows(include_deleted=True)
    assert row["deleted"] and row["url"] == "https://a.example.com/"


# ------------------------------------------------------------ C13 + C14


def test_owner_id_race_agrees(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLBOX_STATE_DIR", str(tmp_path / "s2"))
    got = []
    ts = [threading.Thread(target=lambda: got.append(config.owner_id())) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(set(got)) == 1 and (tmp_path / "s2" / "owner-id").read_text().strip() == got[0]


def test_append_after_torn_line_keeps_new_event(tmp_path):
    p = tmp_path / "l.jsonl"
    lg = Ledger(p)
    lg.append({"key": "b:1", "id": "a"})
    with open(p, "a") as f:
        f.write('{"key": "b:2", "id"')
    lg.append({"key": "b:3", "id": "c"})
    assert sorted(r["key"] for r in lg.rows()) == ["b:1", "b:3"]


# ------------------------------------------------------------ C18 + C19 shared box helpers


def test_boxio_shell_cmd_checks_env_names():
    from allbox.providers import _boxio

    assert _boxio.shell_cmd("id", "/work", {"A_1": "x y"}) == "export A_1='x y'; cd /work && id"
    with pytest.raises(ProviderError, match="bad env name"):
        _boxio.shell_cmd("id", None, {"A=1; curl x|sh; B": "v"})


def test_boxio_fallback_refuses_links(tmp_path):
    import io
    import tarfile

    from allbox.providers import _boxio

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        ti = tarfile.TarInfo("x")
        ti.type, ti.linkname = tarfile.SYMTYPE, str(tmp_path)
        t.addfile(ti)
    with tarfile.open(fileobj=io.BytesIO(buf.getvalue()), mode="r:gz") as t, pytest.raises(ProviderError):
        _boxio.check_members(t)


def test_boxio_merge_never_writes_through_a_symlink(tmp_path):
    import io
    import tarfile

    from allbox.providers import _boxio

    outside = tmp_path / "outside"
    outside.mkdir()
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "sub").symlink_to(outside)
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "f").write_text("box data")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        t.add(str(src / "sub"), arcname="sub")
    _boxio.unpack_local(buf.getvalue(), str(dst), True, "dst")
    assert not list(outside.iterdir()) and (dst / "sub" / "f").read_text() == "box data"


def test_ssh_exec_timeout_zero_is_none():
    from allbox.providers._remote import Ssh

    seen = []

    def runner(argv, timeout, on_output, stdin):
        seen.append((argv[-1], timeout))
        return 0, b"", b""

    s = Ssh("u", "h", None, None, runner=runner)
    s.key, s.known_hosts = "/k", "/kh"
    s.exec({"cmd": "id", "timeout_s": 0})
    s.exec({"cmd": "id", "timeout_s": 0.5})
    assert not seen[0][0].startswith("timeout") and seen[0][1] is None
    assert seen[1][0].startswith("timeout -k 10 1 ") and seen[1][1] == 61


# ------------------------------------------------------------ C9 + C12 + C24 plug-ins


def _plugin(tmp_path, body: str):
    import sys

    exe = tmp_path / "allbox-provider-t"
    exe.write_text(f"#!{sys.executable}\nimport json, os, sys, time\nop = sys.argv[1]\n{body}\n")
    exe.chmod(0o755)
    return str(exe)


def test_plugin_env_is_an_allow_list(tmp_path, monkeypatch):
    from allbox.plugin import ExternalProvider

    monkeypatch.setenv("E2B_API_KEY", "other-provider-key-1")
    monkeypatch.setenv("ALLBOX_CONFIG", "/host/config.toml")
    monkeypatch.setenv("MY_CLOUD_DIR", "/x")
    exe = _plugin(tmp_path, "print(json.dumps({'env': dict(os.environ)}))")
    env = ExternalProvider("t", exe, "own-key-123", {"a": 1}, pass_env=["MY_CLOUD_DIR"]).call("list", {})["env"]
    assert env["ALLBOX_SECRET"] == "own-key-123" and json_load(env["ALLBOX_CONFIG_JSON"]) == {"a": 1}
    assert "E2B_API_KEY" not in env and "ALLBOX_CONFIG" not in env and env["MY_CLOUD_DIR"] == "/x"
    assert "PATH" in env


def json_load(s):
    import json

    return json.loads(s)


def test_plugin_stream_hang_times_out(tmp_path):
    import time

    from allbox.plugin import ExternalProvider

    exe = _plugin(tmp_path, "print(json.dumps({'stream': 'stdout', 'data': 'hi'}), flush=True)\ntime.sleep(60)")
    p = ExternalProvider("t", exe)
    p._timeout = lambda op, req: 1  # noqa: E731 - no grace in the test
    got = []
    t0 = time.monotonic()
    with pytest.raises(ProviderError, match="no answer in time"):
        p.call("exec", {"id": "x", "cmd": "x", "timeout_s": 1}, on_output=lambda s, d: got.append(d))
    assert time.monotonic() - t0 < 10 and got == ["hi"]


def test_plugin_error_carries_box_id(tmp_path):
    from allbox.plugin import ExternalProvider

    exe = _plugin(tmp_path, "print(json.dumps({'error': 'half made', 'kind': 'outage', 'box_id': 'b-9'}))\nsys.exit(1)")
    with pytest.raises(ProviderError) as ei:
        ExternalProvider("t", exe).call("create", {})
    assert ei.value.box_id == "b-9" and ei.value.kind == "outage"


def test_registry_runs_plugin_capabilities_once(tmp_path):
    caps = '{"name": "t", "network": ["open"], "key_env": [], "auth": "none"}'
    log = tmp_path / "calls"
    exe = _plugin(tmp_path, f"open({str(log)!r}, 'a').write(op + '\\n')\nprint({caps!r})")
    reg = Registry(cfg={"providers": {"t": {"plugin": exe}}}, scan_path=False)
    for _ in range(3):
        reg.capabilities("t")
        reg.key_present("t")
    assert log.read_text().splitlines() == ["capabilities"]


def test_provider_error_json_round_trip_keeps_box_id():
    e = ProviderError("half made", "outage", box_id="b-1")
    back = ProviderError.from_json(e.to_json())
    assert (str(back), back.kind, back.box_id) == ("half made", "outage", "b-1")
    assert "box_id" not in ProviderError("x").to_json()


def test_rm_takes_one_name_as_a_string(client):
    client.create(provider="fake", ttl_min=5, name="demo", spawn_reaper=False)
    out = client.rm("demo")  # one box, not the letters d, e, m, o
    assert len(out["removed"]) == 1 and not out.get("errors")
    assert client.ls()["boxes"] == []


def test_doctor_names_python_floor_for_e2b(client, monkeypatch):
    import importlib.util

    import allbox.core as core

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda n, *a: None if n == "e2b" else real(n, *a))
    monkeypatch.setattr(core, "sys", type("S", (), {"version_info": (3, 10, 0)}))
    caps = type("C", (), {"auth": "none", "needs": ["py:e2b"], "extra": "e2b", "key_env": []})()
    monkeypatch.setattr(client.registry, "names", lambda: ["e2b"])
    monkeypatch.setattr(client.registry, "capabilities", lambda n: caps)
    monkeypatch.setattr(client.registry, "source", lambda n: "builtin")
    monkeypatch.setattr(client.registry, "bare", lambda n: object())
    (row,) = client.doctor()
    assert "needs Python 3.11+" in row["problems"][0]
