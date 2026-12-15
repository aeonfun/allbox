"""Egress proxy: code in a box calls an API that needs a key, and the key never enters the box.

The proxy runs outside the box, on a host the box can reach (`allbox proxy serve`). A box calls
`<PROXY>/h/<host>/<path>` with a box token; the proxy checks the token, checks <host> is one of the
token's hosts and has a rule, swaps in the real auth header from a key source (keys.py: env:, pass:,
cmd:, file:) and forwards to https://<host>/<path>, streaming the answer back.

Box token: `abx1.<payload>.<sig>`, payload = base64url JSON {"v":1,"b":ledger key,"i":box id,"h":[hosts],
"e":unix expiry}, sig = HMAC-SHA256 with the proxy secret. The proxy keeps no state: a token works for
its hosts only and stops at the box's TTL. Stdlib only. See docs/SPEC.md, "Egress proxy".
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import ssl
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from . import ENV, keys
from .guard import Refused

TOKEN_PREFIX = "abx1"
SECRET_ENV = f"{ENV}_PROXY_SECRET"
TOKEN_HEADER = "x-allbox-token"
DEFAULT_LISTEN = "127.0.0.1:8790"
MAX_BODY = 64 << 20  # request body cap
MIN_SECRET = 16

_HOSTNAME = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")
_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}

# hosts common SDKs know: env var for the base URL (+ path suffix) and the env var the SDK sends as its key.
# The box gets the box token in that key var: the SDK sends it, the proxy swaps it for the real key.
SDK_ENV = {
    "api.anthropic.com": ("ANTHROPIC_BASE_URL", "", "ANTHROPIC_API_KEY"),
    "api.openai.com": ("OPENAI_BASE_URL", "/v1", "OPENAI_API_KEY"),
    "openrouter.ai": ("OPENROUTER_BASE_URL", "/api/v1", "OPENROUTER_API_KEY"),
}


class TokenError(Exception):
    pass


# ------------------------------------------------------------ tokens


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sig(secret: bytes, body: str) -> str:
    return _b64(hmac.new(secret, f"{TOKEN_PREFIX}.{body}".encode(), hashlib.sha256).digest())


def mint(secret: bytes, box: str, box_id: str, hosts: list[str], expires: float) -> str:
    """A box token for these hosts, valid until `expires` (unix seconds)."""
    payload = {"v": 1, "b": box, "i": box_id, "h": sorted(set(hosts)), "e": int(expires)}
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    return keys.remember(f"{TOKEN_PREFIX}.{body}.{_sig(secret, body)}")


def verify(secret: bytes, token: str, at: float | None = None) -> dict:
    """The token's claims, or TokenError (bad, forged, expired). Never says which secret it expected."""
    parts = (token or "").split(".")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        raise TokenError("not a box token")
    if not hmac.compare_digest(parts[2], _sig(secret, parts[1])):
        raise TokenError("bad signature")
    try:
        claims = json.loads(_unb64(parts[1]))
    except (ValueError, UnicodeDecodeError):
        raise TokenError("bad payload") from None
    if not isinstance(claims, dict) or claims.get("v") != 1 or not isinstance(claims.get("h"), list):
        raise TokenError("bad payload")
    if float(claims.get("e") or 0) <= (time.time() if at is None else at):
        raise TokenError("token expired (the box's TTL ended)")
    return claims


def secret_from(source: str = "") -> bytes:
    """The HMAC secret: a key source (env:, pass:, cmd:, file:), else $ALLBOX_PROXY_SECRET."""
    v = keys.from_source(source) if source else keys.remember(os.environ.get(SECRET_ENV, "").strip())
    if len(v) < MIN_SECRET:
        raise Refused(
            f"proxy secret missing or under {MIN_SECRET} chars: set {SECRET_ENV} or config proxy.secret "
            "(env:, pass:, cmd:, file:), the same one `allbox proxy serve` uses"
        )
    return v.encode()


# ------------------------------------------------------------ create side (the Client)


def parse_hosts(items: list[str] | None) -> list[str]:
    out: list[str] = []
    for it in items or []:
        for h in str(it).split(","):
            h = h.strip().lower()
            if not h:
                continue
            if not _HOSTNAME.match(h):
                raise Refused(f"--cred {h!r}: want a plain host name like api.anthropic.com")
            if h not in out:
                out.append(h)
    return out


def check_url(url: str) -> str:
    u = urlsplit(url or "")
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query:
        raise Refused(f"--proxy {url!r}: want http(s)://HOST[:PORT][/PATH], no user or query")
    return url.rstrip("/")


def prepare(cfg: dict, url: str, creds: list[str] | None, network: str, keep: bool) -> dict | None:
    """Check a create's proxy ask before any box is made. None = no proxy asked."""
    pc = dict(cfg.get("proxy") or {})
    hosts = parse_hosts(creds)
    if not hosts:
        if url:
            raise Refused("--proxy needs --cred HOST[,HOST] (the hosts the box may call through it)")
        return None
    url = url or str(pc.get("url") or "")
    if not url:
        raise Refused("--cred needs --proxy URL (or config proxy.url): where `allbox proxy serve` runs")
    url = check_url(url)
    if network == "none":
        raise Refused("--network none: the box can not reach the proxy; use package (the proxy host is added) or open")
    if keep:
        raise Refused("--cred needs a TTL: the box token ends with the box, so --keep is refused")
    secret = secret_from(str(pc.get("secret") or ""))
    host = urlsplit(url).hostname or ""
    return {"url": url, "hosts": hosts, "secret": secret, "allow_host": host if network == "package" else ""}


def box_env(url: str, token: str, hosts: list[str]) -> dict:
    """Env set on every exec in a box made with --cred."""
    env = {f"{ENV}_PROXY_URL": url, f"{ENV}_PROXY_TOKEN": token}
    for h in hosts:
        if h in SDK_ENV:
            base, suffix, keyvar = SDK_ENV[h]
            env[base] = f"{url}/h/{h}{suffix}"
            env[keyvar] = token
    return env


def env_names(hosts: list[str]) -> list[str]:
    return sorted(box_env("x", "x", hosts))


# ------------------------------------------------------------ rules (the server)


def load_rules(path: str) -> dict:
    """Rules file (TOML): top-level `secret` (a key source), and [hosts."NAME"] tables with
    `header` (default authorization), `key` (a key source), `format` (default "Bearer {key}" for
    authorization, else "{key}") and `upstream` (default https://NAME)."""
    from .config import tomllib

    with open(Path(path).expanduser(), "rb") as f:
        raw = tomllib.load(f)
    rules = {}
    for host, r in (raw.get("hosts") or {}).items():
        h = str(host).lower()
        if not _HOSTNAME.match(h):
            raise ValueError(f"rules: bad host {host!r}")
        if not r.get("key"):
            raise ValueError(f"rules: host {h} has no key source")
        header = str(r.get("header") or "authorization").lower()
        fmt = str(r.get("format") or ("Bearer {key}" if header == "authorization" else "{key}"))
        if "{key}" not in fmt:
            raise ValueError(f"rules: host {h} format must hold {{key}}")
        up = urlsplit(str(r.get("upstream") or f"https://{h}"))
        if up.scheme not in ("http", "https") or not up.hostname:
            raise ValueError(f"rules: host {h} upstream must be http(s)://HOST[:PORT]")
        rules[h] = {
            "header": header,
            "format": fmt,
            "key": str(r["key"]),
            "scheme": up.scheme,
            "host": up.hostname,
            "port": up.port,
            "prefix": up.path.rstrip("/"),
        }
    return {"secret": str(raw.get("secret") or ""), "hosts": rules}


class _Masker:
    """Replace the keys in a byte stream, holding back only a tail that could start a key."""

    def __init__(self, secrets: list[bytes]):
        self.secrets = [s for s in secrets if s]
        self.held = b""

    def feed(self, data: bytes) -> bytes:
        buf = self.held + data
        for s in self.secrets:
            buf = buf.replace(s, b"<secret>")
        keep = 0
        for s in self.secrets:
            for n in range(min(len(s) - 1, len(buf)), keep, -1):
                if s.startswith(buf[-n:]):
                    keep = n
                    break
        self.held = buf[len(buf) - keep :] if keep else b""
        return buf[: len(buf) - keep]

    def flush(self) -> bytes:
        out, self.held = self.held, b""
        return out


class Proxy:
    """The server state: secret, rules with resolved keys, a log sink."""

    def __init__(self, rules: dict, secret: bytes, log=None):
        self.secret = secret
        self.hosts = rules["hosts"]
        self.log_sink = log or sys.stderr
        self._lock = threading.Lock()
        self.masked: list[bytes] = []
        for h, r in self.hosts.items():
            v = keys.from_source(r["key"])
            if not v:
                raise ValueError(f"rules: host {h}: key source gave nothing")
            r["value"] = r["format"].replace("{key}", v)
            keys.remember(r["value"])
            self.masked += [v.encode(), r["value"].encode()]

    def log(self, **f) -> None:
        line = " ".join(f"{k}={v}" for k, v in f.items())
        with self._lock:
            self.log_sink.write(keys.scrub(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {line}\n"))
            self.log_sink.flush()


def _mask_text(v: str, secrets: list[bytes]) -> str:
    for s in sorted(secrets, key=len, reverse=True):
        v = v.replace(s.decode("latin-1"), "<secret>")
    return v


def _find_token(headers, rule_header: str | None) -> str:
    cands = [headers.get(TOKEN_HEADER, ""), headers.get("authorization", "")]
    if rule_header:
        cands.append(headers.get(rule_header, ""))
    cands.append(headers.get("x-api-key", ""))
    for c in cands:
        c = (c or "").strip()
        if c.lower().startswith("bearer "):
            c = c[7:].strip()
        if c.startswith(TOKEN_PREFIX + "."):
            return c
    return ""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "allbox-proxy"
    sys_version = ""
    proxy: Proxy  # set on the subclass by make_server

    def log_message(self, format, *args):  # noqa: A002 - the default logs the raw request line (query and all)
        pass

    def _json(self, status: int, msg: str) -> None:
        body = json.dumps({"error": msg}).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.send_header("connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def _body(self) -> bytes | None:
        te = (self.headers.get("transfer-encoding") or "").lower()
        if "chunked" in te:
            out = bytearray()
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return bytes(out)
                if len(out) + size > MAX_BODY:
                    raise ValueError("body too large")
                out += self.rfile.read(size)
                self.rfile.readline()
        n = int(self.headers.get("content-length") or 0)
        if n > MAX_BODY:
            raise ValueError("body too large")
        return self.rfile.read(n) if n else None

    def _handle(self) -> None:
        px = self.proxy
        t0 = time.monotonic()
        path = self.path
        if path in ("/healthz", "/health"):
            return self._ok()
        box, host, status, nbytes = "-", "-", 0, 0
        logpath = path.split("?", 1)[0][:200]
        try:
            if not path.startswith("/h/"):
                status = 404
                return self._json(404, "want /h/<host>/<path>")
            host, _, rest = path[3:].partition("/")
            host = host.lower()
            logpath = "/" + rest.split("?", 1)[0][:200]
            rule = px.hosts.get(host)
            token = _find_token(self.headers, rule and rule["header"])
            if not token:
                status = 401
                return self._json(401, "no box token (x-allbox-token, Authorization: Bearer, or the API key header)")
            try:
                claims = verify(px.secret, token)
            except TokenError as e:
                status = 401
                return self._json(401, str(e))
            box = str(claims.get("b") or "-")
            if host not in claims["h"]:
                status = 403
                return self._json(403, f"this box may not call {host}")
            if not rule:
                status = 403
                return self._json(403, f"no rule for {host} on this proxy")
            try:
                body = self._body()
            except ValueError as e:
                status = 413
                return self._json(413, str(e))
            drop = _HOP | {TOKEN_HEADER, rule["header"], "authorization", "x-api-key"}
            out_headers = {k: v for k, v in self.headers.items() if k.lower() not in drop}
            out_headers["Host"] = rule["host"] + (f":{rule['port']}" if rule["port"] else "")
            out_headers[rule["header"]] = rule["value"]
            if body is not None:
                out_headers["Content-Length"] = str(len(body))
            conn_cls = http.client.HTTPSConnection if rule["scheme"] == "https" else http.client.HTTPConnection
            kw = {"context": ssl.create_default_context()} if rule["scheme"] == "https" else {}
            conn = conn_cls(rule["host"], rule["port"], timeout=600, **kw)
            try:
                try:
                    conn.request(self.command, rule["prefix"] + "/" + rest, body=body, headers=out_headers)
                    resp = conn.getresponse()
                except (OSError, http.client.HTTPException) as e:
                    status = 502
                    return self._json(502, f"upstream {host}: {type(e).__name__}")
                status = resp.status
                nbytes = self._relay(resp)
            finally:
                conn.close()
        finally:
            px.log(
                box=box, host=host, method=self.command, path=logpath, status=status, bytes=nbytes,
                ms=int((time.monotonic() - t0) * 1000),
            )  # fmt: skip

    def _ok(self) -> None:
        body = b"ok\n"
        self.send_response(200)
        self.send_header("content-type", "text/plain")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _relay(self, resp) -> int:
        px = self.proxy
        mask = _Masker(px.masked)
        self.send_response(resp.status, resp.reason)
        for k, v in resp.getheaders():
            if k.lower() not in _HOP:
                # Upstream values go back out as raw header lines: drop CR/LF so a
                # hostile upstream cannot split the response.
                self.send_header(_no_crlf(k), _no_crlf(_mask_text(v, px.masked)))
        no_body = self.command == "HEAD" or resp.status in (204, 304) or 100 <= resp.status < 200
        self.send_header("connection", "close")
        self.close_connection = True
        if no_body:
            self.end_headers()
            return 0
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        n = 0
        while True:
            data = resp.read1(65536)
            if not data:
                break
            n += len(data)
            self._chunk(mask.feed(data))
        self._chunk(mask.flush())
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
        return n

    def _chunk(self, data: bytes) -> None:
        if data:
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            self.wfile.flush()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle


def _no_crlf(s: str) -> str:
    return s.replace("\r", "").replace("\n", "")


def parse_listen(s: str) -> tuple[str, int]:
    host, _, port = (s or DEFAULT_LISTEN).rpartition(":")
    if not port.isdigit():
        raise Refused(f"--listen {s!r}: want HOST:PORT")
    return host.strip("[]") or "127.0.0.1", int(port)


def make_server(proxy: Proxy, listen: str = DEFAULT_LISTEN, certfile: str = "", keyfile: str = ""):
    host, port = parse_listen(listen)
    handler = type("BoundHandler", (Handler,), {"proxy": proxy})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    if certfile:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile, keyfile or None)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    return srv


def serve(cfg: dict, listen: str = "", rules_path: str = "", certfile: str = "", keyfile: str = "") -> int:
    """`allbox proxy serve`: runs until interrupted."""
    pc = dict(cfg.get("proxy") or {})
    rules_path = rules_path or str(pc.get("rules") or "")
    if not rules_path:
        raise Refused("proxy serve needs --rules FILE (or config proxy.rules)")
    rules = load_rules(rules_path)
    secret = secret_from(rules["secret"] or str(pc.get("secret") or ""))
    px = Proxy(rules, secret)
    srv = make_server(px, listen or str(pc.get("listen") or DEFAULT_LISTEN), certfile, keyfile)
    host, port = srv.server_address[:2]
    scheme = "https" if certfile else "http"
    sys.stderr.write(f"allbox proxy on {scheme}://{host}:{port} for {', '.join(sorted(px.hosts)) or 'no hosts'}\n")
    if not certfile and host not in ("127.0.0.1", "localhost", "::1"):
        sys.stderr.write("warning: plain http: box tokens cross the network in clear; use --tls-cert or a TLS front\n")
    sys.stderr.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
