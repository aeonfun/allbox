from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")
anyio = pytest.importorskip("anyio")

from allbox.core import Client  # noqa: E402
from allbox.mcp import build_server  # noqa: E402
from allbox.registry import Registry  # noqa: E402

DASHES = {chr(0x2013), chr(0x2014)}
ROOT = Path(__file__).resolve().parents[1]
TOOLS = {"providers", "route", "create", "exec", "put", "get", "ls", "rm", "extend", "cost", "reap", "doctor", "sync"}
TOOLS |= {"snapshot", "snapshots", "snapshot_rm", "pause", "resume", "url", "net"}
TOOLS |= {"start_job", "job_status", "job_logs", "wait_job", "kill_job", "write_job_stdin"}


def _text(content) -> str:
    return "".join(getattr(c, "text", "") for c in content or [])


def _decode(r) -> dict:
    """Normalize call_tool results across mcp 1.x and 2.x into a dict (errors as {"_error": {...}})."""
    if hasattr(r, "content"):  # CallToolResult (2.x server, any client session)
        text = _text(r.content)
        if getattr(r, "isError", False) or getattr(r, "is_error", False):
            return {"_error": _err(text)}
        sc = getattr(r, "structuredContent", None) or getattr(r, "structured_content", None)
        if isinstance(sc, dict) and "result" not in sc:
            return sc
        return json.loads(text)
    if isinstance(r, tuple):  # 1.x FastMCP: (content, structured)
        r = r[0]
    return json.loads(_text(r))


def _err(text: str) -> dict:
    i = text.find("{")
    return json.loads(text[i:]) if i >= 0 else {"error": text}


def call(srv, name: str, args: dict | None = None) -> dict:
    async def go():
        try:
            return _decode(await srv.call_tool(name, args or {}))
        except Exception as e:  # noqa: BLE001 - 1.x raises ToolError for tool errors
            return {"_error": _err(str(e))}

    return anyio.run(go)


@pytest.fixture
def local_srv(tmp_path):
    cfg = {"mcp": {"allow_local": True, "root": str(tmp_path)}}
    return build_server(Client(registry=Registry(cfg=cfg, scan_path=False)))


@pytest.fixture
def fake_srv(client):
    return build_server(client)


def test_tools_listed_with_descriptions(local_srv):
    tools = anyio.run(local_srv.list_tools)
    names = {t.name for t in tools}
    assert names == TOOLS
    for t in tools:
        assert t.description and len(t.description) < 300
        assert not DASHES & set(t.description)
    create = next(t for t in tools if t.name == "create")
    schema = getattr(create, "inputSchema", None) or create.input_schema
    assert "ttl_min" in schema.get("required", [])
    assert "keep" not in schema["properties"]


def test_local_flow_every_tool(local_srv, tmp_path):
    assert any(p["name"] == "local" for p in call(local_srv, "providers")["providers"])
    assert any(p["name"] == "local" for p in call(local_srv, "doctor")["providers"])
    assert "excluded" in call(local_srv, "route", {"cpu": 1, "allow": ["local"]})
    dry = call(local_srv, "create", {"provider": "local", "ttl_min": 5, "dry_run": True})
    assert dry["dry_run"] is True and call(local_srv, "ls")["boxes"] == []

    box = call(local_srv, "create", {"provider": "local", "ttl_min": 10, "name": "m1"})
    assert box["provider"] == "local" and box["name"] == "m1" and box["expires"]
    out = call(local_srv, "exec", {"box": "m1", "command": "echo hi; echo err >&2; exit 3"})
    assert out["exit"] == 3 and "hi" in out["stdout"] and "err" in out["stderr"]

    src = tmp_path / "in.txt"
    src.write_text("payload")
    assert call(local_srv, "put", {"box": "m1", "local": str(src), "remote": "/work/in.txt"})["ok"]
    assert call(local_srv, "exec", {"box": "m1", "command": "cat /work/in.txt"})["stdout"] == "payload"
    back = tmp_path / "back.txt"
    assert call(local_srv, "get", {"box": "m1", "remote": "/work/in.txt", "local": str(back)})["ok"]
    assert back.read_text() == "payload"

    big = call(local_srv, "exec", {"box": "m1", "command": "yes x | head -c 5000", "max_output_chars": 100})
    assert len(big["stdout"]) == 100 and big["stdout_truncated"] is True

    assert [b["name"] for b in call(local_srv, "ls")["boxes"]] == ["m1"]
    assert call(local_srv, "extend", {"box": "m1", "minutes": 20})["expires"]
    assert call(local_srv, "cost")["boxes"][0]["name"] == "m1"
    assert call(local_srv, "reap", {"dry_run": True})["reaped"] == []
    gone = call(local_srv, "rm", {"boxes": ["m1"]})
    assert gone["removed"][0]["state"] == "deleted"
    assert call(local_srv, "ls")["boxes"] == []


def test_guards_hold(fake_srv, client):
    err = call(fake_srv, "create", {"provider": "fake", "ttl_min": 0})["_error"]
    assert err["kind"] == "refused" and err["exit"] == 2
    # cost cap: 8 vCPU x 0.05 + 16 x 0.01 = 0.56 $/h x 24 h = 13.4 > 5
    err = call(fake_srv, "create", {"provider": "fake", "cpu": 8, "mem_gib": 16, "ttl_min": 1440})["_error"]
    assert err["kind"] == "cost" and err["exit"] == 4 and "--max-usd" in err["error"]
    err = call(fake_srv, "create", {"provider": "fake", "cpu": 8, "mem_gib": 16, "ttl_min": 1440, "max_usd": 20})[
        "_error"
    ]
    assert err["kind"] == "refused" and "allow_cap_override" in err["error"]
    client.cfg["mcp"] = {"allow_cap_override": True}
    err = call(fake_srv, "create", {"provider": "fake", "cpu": 8, "mem_gib": 16, "ttl_min": 1440, "max_usd": 20})[
        "_error"
    ]
    assert err["kind"] == "refused" and "max_usd_reason" in err["error"]
    ok = call(
        fake_srv,
        "create",
        {"provider": "fake", "cpu": 8, "mem_gib": 16, "ttl_min": 1440, "max_usd": 20, "max_usd_reason": "big build"},
    )
    assert ok["id"] and ok["cap_reason"] == "big build"
    assert client.ledger.get(ok["key"])["cap_reason"] == "big build"
    # a lower cap never needs a reason
    assert call(fake_srv, "create", {"provider": "fake", "ttl_min": 10, "max_usd": 1})["id"]
    # foreign box: refused, never touched
    err = call(fake_srv, "exec", {"box": "not-mine", "command": "id"})["_error"]
    assert err["kind"] == "refused"
    err = call(fake_srv, "rm", {"boxes": [ok["id"], "not-mine"]})["_error"]
    assert err["kind"] == "refused" and ok["id"] in {b["id"] for b in call(fake_srv, "ls")["boxes"]}
    assert call(fake_srv, "rm", {})["_error"]["kind"] == "bad_request"
    assert call(fake_srv, "extend", {"box": ok["id"], "minutes": 0})["_error"]["kind"] == "refused"
    # errors never carry the key
    err = call(fake_srv, "create", {"provider": "fake", "ttl_min": 5, "image": "boom"})["_error"]
    assert "fake-secret-value-123" not in json.dumps(err)
    assert len(call(fake_srv, "rm", {"mine": True})["removed"]) == 2


def test_stdio_server_round_trip(tmp_path):
    """`python -m allbox mcp` over real stdio: create, exec, rm on local."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[mcp]\nallow_local = true\nroot = "{tmp_path}"\n')
    env = {
        **os.environ,
        "ALLBOX_STATE_DIR": str(tmp_path / "st"),
        "ALLBOX_CONFIG": str(cfg),
        "ALLBOX_NO_REAPER": "1",
        "PYTHONPATH": str(ROOT),
    }
    params = StdioServerParameters(command=sys.executable, args=["-m", "allbox", "mcp"], env=env, cwd=str(tmp_path))

    async def go():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            names = {t.name for t in (await s.list_tools()).tools}
            box = _decode(await s.call_tool("create", {"provider": "local", "ttl_min": 5, "name": "s1"}))
            ran = _decode(await s.call_tool("exec", {"box": "s1", "command": "echo over-stdio"}))
            gone = _decode(await s.call_tool("rm", {"boxes": ["s1"]}))
            refused = _decode(await s.call_tool("exec", {"box": "s1", "command": "id"}))
            return names, box, ran, gone, refused

    names, box, ran, gone, refused = anyio.run(go)
    assert names == TOOLS
    assert box["name"] == "s1"
    assert ran["exit"] == 0 and ran["stdout"].strip() == "over-stdio"
    assert gone["removed"][0]["state"] == "deleted"
    assert refused["_error"]["kind"] == "refused"


def test_put_get_confined_to_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "in.txt").write_text("ok")
    secret = tmp_path / "outside.txt"
    secret.write_text("host secret")
    (root / "link").symlink_to(secret)
    srv = build_server(
        Client(registry=Registry(cfg={"mcp": {"allow_local": True, "root": str(root)}}, scan_path=False))
    )
    call(srv, "create", {"provider": "local", "ttl_min": 5, "name": "r1"})
    for bad in (str(secret), "../outside.txt", "link", str(root / "link"), "~/.ssh/id_ed25519"):
        err = call(srv, "put", {"box": "r1", "local": bad, "remote": "/work/x"})["_error"]
        assert err["kind"] == "refused" and "outside the MCP root" in err["error"], bad
    assert call(srv, "put", {"box": "r1", "local": "in.txt", "remote": "/work/in.txt"})["ok"]
    # get: outside refused, existing refused without overwrite, symlink escape refused even with overwrite
    err = call(srv, "get", {"box": "r1", "remote": "/work/in.txt", "local": str(tmp_path / "x.txt")})["_error"]
    assert err["kind"] == "refused"
    err = call(srv, "get", {"box": "r1", "remote": "/work/in.txt", "local": "in.txt"})["_error"]
    assert err["kind"] == "refused" and "overwrite" in err["error"]
    err = call(srv, "get", {"box": "r1", "remote": "/work/in.txt", "local": "link", "overwrite": True})["_error"]
    assert err["kind"] == "refused" and secret.read_text() == "host secret"
    assert call(srv, "get", {"box": "r1", "remote": "/work/in.txt", "local": "sub/back.txt"})["ok"]
    assert (root / "sub" / "back.txt").read_text() == "ok"
    assert call(srv, "get", {"box": "r1", "remote": "/work/in.txt", "local": "in.txt", "overwrite": True})["ok"]
    call(srv, "rm", {"boxes": ["r1"]})


def test_local_provider_refused_without_config(client):
    srv = build_server(Client(registry=Registry(cfg={}, scan_path=False)))
    err = call(srv, "create", {"provider": "local", "ttl_min": 5, "dry_run": True})["_error"]
    assert err["kind"] == "refused" and "allow_local" in err["error"]


def test_cap_override_limit(client):
    client.cfg["mcp"] = {"allow_cap_override": True, "max_usd_limit": 10}
    srv = build_server(client)
    args = {"provider": "fake", "cpu": 8, "mem_gib": 16, "ttl_min": 1440, "max_usd": 20, "max_usd_reason": "x"}
    err = call(srv, "create", args)["_error"]
    assert err["kind"] == "refused" and "max_usd_limit" in err["error"]
