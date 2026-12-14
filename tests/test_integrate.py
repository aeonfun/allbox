"""Where two features meet: create fallback x snapshots x egress proxy, jobs x proxy env, CLI and MCP lists."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest

from allbox import cli, proxy
from allbox.contract import ProviderError
from allbox.core import Client
from allbox.guard import Refused
from allbox.registry import Registry

from .test_create_fallback import Aone, Btwo, _caps, _err, mk  # noqa: F401 - mk is a fixture

ROOT = Path(__file__).resolve().parents[1]
SECRET = b"s" * 32


@pytest.fixture
def secret_env(monkeypatch):
    monkeypatch.setenv(proxy.SECRET_ENV, SECRET.decode())


@pytest.fixture
def snap_caps(monkeypatch):
    for k in (Aone, Btwo):
        c = _caps(k.name)
        monkeypatch.setattr(k, "CAPS", dataclasses.replace(c, ops=[*c.ops, "snapshot"]))


def test_create_from_snapshot_never_falls_back(mk, snap_caps):  # noqa: F811
    Aone.ERRS = [_err("cores quota reached", "quota")]
    c = mk()
    with pytest.raises(ProviderError) as ei:
        c.create(provider="aone", from_snapshot="snap-1", ttl_min=10)
    assert Btwo.TRIES == 0 and [a["provider"] for a in ei.value.attempts] == ["aone"]
    with pytest.raises(Refused, match="drop --fallback"):
        c.create(provider="aone", from_snapshot="snap-1", fallback=["btwo"], ttl_min=10)
    assert Btwo.TRIES == 0


def test_create_from_snapshot_reaches_the_provider(mk, snap_caps):  # noqa: F811
    from .conftest import FakeProvider

    out = mk().create(provider="aone", from_snapshot="snap-1", ttl_min=10)
    assert out["provider"] == "aone" and out["from"] == "snap-1"
    assert [r for op, r in FakeProvider.CALLS if op == "create"][-1]["from"] == "snap-1"


def test_image_still_falls_back(mk, monkeypatch):  # noqa: F811
    for k in (Aone, Btwo):  # a routed --image create only goes to providers that take any registry image
        monkeypatch.setattr(k, "CAPS", dataclasses.replace(_caps(k.name), images=True))
    Aone.ERRS = [_err("no such template", "image")]
    out = mk().create(image="python:3.12", ttl_min=10)
    assert out["provider"] == "btwo" and [a["provider"] for a in out["attempts"]] == ["aone", "btwo"]


def test_proxy_token_is_for_the_box_that_was_made(mk, secret_env):  # noqa: F811
    Aone.ERRS = [_err("cores quota reached", "quota")]
    c = mk()
    out = c.create(ttl_min=30, proxy="http://px.example:8790", creds=["api.anthropic.com"])
    assert out["provider"] == "btwo"
    failed, made = c.ledger.rows(include_deleted=True)
    assert failed["deleted"] and "proxy_token" not in failed
    claims = proxy.verify(SECRET, made["proxy_token"])
    assert claims["b"] == made["key"] == out["key"] and claims["i"] == out["id"]


def test_proxy_refusal_costs_no_attempt(mk, secret_env):  # noqa: F811
    c = mk()
    with pytest.raises(Refused, match="network none"):
        c.create(ttl_min=5, network="none", proxy="http://p:1", creds=["api.openai.com"])
    assert Aone.TRIES == 0 and Btwo.TRIES == 0 and c.ledger.rows(include_deleted=True) == []


def test_package_proxy_host_added_once_after_fallback(mk, secret_env):  # noqa: F811
    from .conftest import FakeProvider

    Aone.ERRS = [_err("cores quota reached", "quota")]
    mk().create(ttl_min=5, network="package", proxy="https://px.example.org", creds=["api.openai.com"])
    req = [r for op, r in FakeProvider.CALLS if op == "create"][-1]
    assert req["hosts"].count("px.example.org") == 1


def test_background_job_gets_the_proxy_env(secret_env):
    c = Client(registry=Registry(cfg={}, scan_path=False))
    b = c.create(provider="local", ttl_min=10, proxy="http://px.example:8790", creds=["api.anthropic.com"])
    try:
        token = c.ledger.get(b["key"])["proxy_token"]
        j = c.start_job(b["id"], 'printf "%s %s" "$ALLBOX_PROXY_TOKEN" "$ANTHROPIC_BASE_URL"')
        assert c.wait_job(b["id"], j["job"], timeout_s=20)["state"] == "exited"
        data = c.job_logs(b["id"], j["job"])["data"]
        assert data == f"{token} http://px.example:8790/h/api.anthropic.com"
    finally:
        c.rm([b["id"]])


def _cli_commands() -> list[str]:
    sub = next(a for a in cli.build()._actions if a.__class__.__name__ == "_SubParsersAction")
    return list(sub.choices)


def test_every_command_once_in_cli_and_spec():
    cmds = _cli_commands()
    assert len(cmds) == len(set(cmds))
    for c in ("snapshot", "snapshots", "snapshot-rm", "pause", "resume", "url", "net", "start", "jobs", "logs"):
        assert c in cmds
    for c in ("wait", "kill", "write", "close-stdin", "sync", "proxy"):
        assert c in cmds
    spec = (ROOT / "docs" / "SPEC.md").read_text()
    table = spec.split("## CLI", 1)[1].split("\n### ", 1)[0]
    listed = set(re.findall(r"`allbox ([a-z-]+)", table))
    assert set(cmds) <= listed, set(cmds) - listed


def test_mcp_tools_listed_in_spec_and_skill():
    from .test_mcp import TOOLS

    spec = (ROOT / "docs" / "SPEC.md").read_text().split("## MCP server", 1)[1].split("\n## ", 1)[0]
    head = spec.split("Same guards", 1)[0]
    assert set(re.findall(r"`([a-z_]+)`", head)) - {"mcp", "skills", "proxy", "allbox"} >= TOOLS
    skill = (ROOT / "skills" / "allbox" / "SKILL.md").read_text()
    line = skill.split("Tools:", 1)[1].split("`create` requires", 1)[0]
    assert {t.strip(" .\n") for t in re.split(r",", line.replace("(no watch)", ""))} == TOOLS
