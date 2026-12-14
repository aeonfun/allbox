"""Egress proxy: box tokens, the reverse proxy against a local fake upstream, and the create/exec/extend wiring."""

from __future__ import annotations

import http.client
import io
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from allbox import proxy
from allbox.guard import Refused
from allbox.ledger import parse_ts

SECRET = b"s" * 32
KEY = "sk-up-REAL-KEY-0123456789abcdef"


class Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list[dict] = []
    gate = threading.Event()

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.do_GET()

    def do_GET(self):
        n = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(n) if n else b""
        Upstream.seen.append({"path": self.path, "headers": dict(self.headers.items()), "body": body})
        if self.path.startswith("/v1/stream"):
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("connection", "close")
            self.end_headers()
            self.wfile.write(b"data: one\n\n")
            self.wfile.flush()
            Upstream.gate.wait(5)  # the second event only after the client saw the first
            self.wfile.write(b"data: two\n\n")
            self.wfile.flush()
            self.close_connection = True
            return
        out = json.dumps({"path": self.path, "echo_key": self.headers.get("x-api-key", "")}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("x-echo", self.headers.get("x-api-key", ""))
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture
def stack(tmp_path, monkeypatch):
    Upstream.seen = []
    Upstream.gate = threading.Event()
    up = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    up.daemon_threads = True
    threading.Thread(target=up.serve_forever, daemon=True).start()
    monkeypatch.setenv("TEST_UP_KEY", KEY)
    rules_file = tmp_path / "rules.toml"
    rules_file.write_text(
        f'[hosts."api.anthropic.com"]\nheader = "x-api-key"\nkey = "env:TEST_UP_KEY"\n'
        f'upstream = "http://127.0.0.1:{up.server_address[1]}"\n'
        f'[hosts."api.github.com"]\nkey = "env:TEST_UP_KEY"\n'
        f'upstream = "http://127.0.0.1:{up.server_address[1]}"\n'
    )
    log = io.StringIO()
    px = proxy.Proxy(proxy.load_rules(str(rules_file)), SECRET, log=log)
    srv = proxy.make_server(px, "127.0.0.1:0")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield {"port": srv.server_address[1], "log": log}
    srv.shutdown()
    up.shutdown()


def _tok(hosts=("api.anthropic.com",), exp_in=600, secret=SECRET):
    return proxy.mint(secret, "b:0123456789abcdef", "box-1", list(hosts), time.time() + exp_in)


def _call(port, path, headers=None, method="GET", body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    return r.status, dict(r.getheaders()), r.read()


def test_token_roundtrip_and_tamper():
    t = _tok()
    claims = proxy.verify(SECRET, t)
    assert claims["h"] == ["api.anthropic.com"] and claims["b"] == "b:0123456789abcdef"
    with pytest.raises(proxy.TokenError, match="signature"):
        proxy.verify(b"x" * 32, t)
    head, body, sig = t.split(".")
    forged = proxy._b64(json.dumps({"v": 1, "b": "b:x", "i": "y", "h": ["evil.com"], "e": 9e9}).encode())
    with pytest.raises(proxy.TokenError):
        proxy.verify(SECRET, f"{head}.{forged}.{sig}")
    with pytest.raises(proxy.TokenError, match="expired"):
        proxy.verify(SECRET, _tok(exp_in=-1))


def test_injects_key_and_hides_it(stack):
    t = _tok()
    st, hd, body = _call(stack["port"], "/h/api.anthropic.com/v1/messages?beta=1", {"x-api-key": t}, "POST", b'{"m":1}')
    assert st == 200
    seen = Upstream.seen[-1]
    assert seen["headers"]["x-api-key"] == KEY  # the real key went upstream
    assert t not in json.dumps(seen["headers"])  # the box token did not
    assert seen["path"] == "/v1/messages?beta=1" and seen["body"] == b'{"m":1}'
    assert KEY.encode() not in body and b"<secret>" in body  # an upstream echo is masked
    assert KEY not in json.dumps(hd)
    want = "box=b:0123456789abcdef host=api.anthropic.com method=POST path=/v1/messages status=200"
    deadline = time.monotonic() + 5  # the proxy logs after the last byte goes out: wait for the line
    while want not in stack["log"].getvalue() and time.monotonic() < deadline:
        time.sleep(0.02)
    log = stack["log"].getvalue()
    assert want in log
    assert KEY not in log and t not in log and "beta" not in log


def test_bearer_and_token_header(stack):
    st, _, _ = _call(stack["port"], "/h/api.anthropic.com/x", {"authorization": "Bearer " + _tok()})
    assert st == 200
    st, _, _ = _call(stack["port"], "/h/api.anthropic.com/x", {"x-allbox-token": _tok()})
    assert st == 200
    assert "authorization" not in {k.lower() for k in Upstream.seen[-1]["headers"]}


def test_authorization_rule_format(stack):
    st, _, _ = _call(stack["port"], "/h/api.github.com/user", {"authorization": "Bearer " + _tok(["api.github.com"])})
    assert st == 200
    assert Upstream.seen[-1]["headers"]["authorization"] == f"Bearer {KEY}"


def test_refusals(stack):
    p = stack["port"]
    assert _call(p, "/h/api.anthropic.com/x")[0] == 401  # no token
    assert _call(p, "/h/api.anthropic.com/x", {"x-api-key": _tok(exp_in=-5)})[0] == 401  # expired
    assert _call(p, "/h/api.anthropic.com/x", {"x-api-key": _tok(secret=b"z" * 32)})[0] == 401  # other secret
    assert _call(p, "/h/api.github.com/x", {"x-allbox-token": _tok()})[0] == 403  # host not in the token
    assert _call(p, "/h/evil.com/x", {"x-allbox-token": _tok(["evil.com"])})[0] == 403  # no rule
    assert _call(p, "/v1/messages", {"x-allbox-token": _tok()})[0] == 404
    assert Upstream.seen == []
    assert KEY not in stack["log"].getvalue()


def test_streaming(stack):
    c = http.client.HTTPConnection("127.0.0.1", stack["port"], timeout=10)
    c.request("GET", "/h/api.anthropic.com/v1/stream", headers={"x-api-key": _tok()})
    r = c.getresponse()
    assert r.status == 200
    first = r.read1(100)  # arrives while the upstream still holds the second event back
    assert first == b"data: one\n\n"
    Upstream.gate.set()
    assert r.read() == b"data: two\n\n"


def test_masker_split_key():
    m = proxy._Masker([b"SECRETKEY"])
    out = m.feed(b"abc SECR") + m.feed(b"ETKEY def SEC") + m.feed(b"x") + m.flush()
    assert out == b"abc <secret> def SECx"
    m = proxy._Masker([b"SECRETKEY"])
    assert m.feed(b"data: hello\n\n") == b"data: hello\n\n"  # nothing held back that can not start a key


# ------------------------------------------------------------ create / exec / extend wiring


@pytest.fixture
def secret_env(monkeypatch):
    monkeypatch.setenv(proxy.SECRET_ENV, SECRET.decode())


def test_create_sets_token_and_exec_env(client, secret_env):
    from tests.conftest import FakeProvider

    out = client.create(provider="fake", ttl_min=30, proxy="http://px.example:8790/", creds=["api.anthropic.com"])
    assert out["proxy"] == {"url": "http://px.example:8790", "hosts": ["api.anthropic.com"]}
    assert "proxy_token" not in out
    row = client.ledger.get(out["key"])
    claims = proxy.verify(SECRET, row["proxy_token"])
    assert claims["h"] == ["api.anthropic.com"] and claims["i"] == out["id"]
    assert claims["e"] == int(parse_ts(row["expires"]).timestamp())
    client.exec(out["key"], "true", env={"A": "1"})
    env = [r for op, r in FakeProvider.CALLS if op == "exec"][-1]["env"]
    assert env["A"] == "1"
    assert env["ANTHROPIC_BASE_URL"] == "http://px.example:8790/h/api.anthropic.com"
    assert env["ANTHROPIC_API_KEY"] == env["ALLBOX_PROXY_TOKEN"] == row["proxy_token"]
    assert env["ALLBOX_PROXY_URL"] == "http://px.example:8790"
    old = row["proxy_token"]
    client.extend(out["key"], 90)
    new = client.ledger.get(out["key"])["proxy_token"]
    assert new != old and proxy.verify(SECRET, new)["e"] > claims["e"]
    with pytest.raises(Refused, match="keep"):
        client.extend(out["key"], keep=True)


def test_create_refusals(client, secret_env, monkeypatch):
    with pytest.raises(Refused, match="network none"):
        client.create(provider="fake", ttl_min=5, network="none", proxy="http://p:1", creds=["api.openai.com"])
    with pytest.raises(Refused, match="--proxy URL"):
        client.create(provider="fake", ttl_min=5, creds=["api.openai.com"])
    with pytest.raises(Refused, match="needs --cred"):
        client.create(provider="fake", ttl_min=5, proxy="http://p:1")
    with pytest.raises(Refused, match="plain host"):
        client.create(provider="fake", ttl_min=5, proxy="http://p:1", creds=["https://x.com/a"])
    with pytest.raises(Refused, match="no user"):
        client.create(provider="fake", ttl_min=5, proxy="http://u:pw@p:1", creds=["api.openai.com"])
    with pytest.raises(Refused, match="TTL"):
        client.create(provider="fakenl", keep=True, proxy="http://p:1", creds=["api.openai.com"])
    monkeypatch.delenv(proxy.SECRET_ENV)
    with pytest.raises(Refused, match="secret"):
        client.create(provider="fake", ttl_min=5, proxy="http://p:1", creds=["api.openai.com"])
    assert client.ledger.rows() == []  # nothing made


def test_package_network_adds_proxy_host(client, secret_env):
    from tests.conftest import FakeProvider

    out = client.create(
        provider="fake", ttl_min=5, network="package", proxy="https://px.example.org", creds=["api.openai.com"]
    )
    req = [r for op, r in FakeProvider.CALLS if op == "create"][-1]
    assert "px.example.org" in req["hosts"]
    plan = client.create(
        provider="fake", ttl_min=5, proxy="https://px.example.org", creds=["api.openai.com"], dry_run=True
    )
    assert "OPENAI_BASE_URL" in plan["proxy"]["env"] and out["proxy"]["hosts"] == ["api.openai.com"]


def test_mcp_creds_need_config(client, secret_env):
    from allbox.mcp import ToolFailed, Tools

    t = Tools(client)
    with pytest.raises(ToolFailed, match="mcp.proxy_hosts"):
        t.create(ttl_min=5, provider="fake", creds=["api.anthropic.com"])
    client.cfg.setdefault("mcp", {})["proxy_hosts"] = ["api.anthropic.com"]
    client.cfg["proxy"] = {"url": "http://px:8790"}
    out = t.create(ttl_min=5, provider="fake", creds=["api.anthropic.com"])
    assert out["proxy"]["hosts"] == ["api.anthropic.com"]


def test_cli_cred_without_proxy(capsys, secret_env):
    from allbox.cli import main

    assert main(["create", "-p", "local", "--ttl", "5", "--cred", "api.openai.com", "--json"]) == 2
    assert "--proxy URL" in capsys.readouterr().out
