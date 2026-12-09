"""A fake urlopen for provider tests: routes (method, path) to a handler, records every request."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse


class FakeResp:
    def __init__(self, body: bytes):
        self.body = body

    def read(self, n: int = -1) -> bytes:
        return self.body if n < 0 else self.body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeHttp:
    """handler(method, path, query: dict, body) -> (status, obj). Calls kept in .calls."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def __call__(self, req, timeout=None):
        u = urllib.parse.urlsplit(req.full_url)
        body = json.loads(req.data) if req.data else None
        q = dict(urllib.parse.parse_qsl(u.query))
        self.calls.append(
            {
                "method": req.get_method(),
                "url": req.full_url,
                "path": u.path,
                "query": q,
                "body": body,
                "headers": dict(req.header_items()),
            }
        )
        status, obj = self.handler(req.get_method(), u.path, q, body)
        raw = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "err", {}, io.BytesIO(raw))
        return FakeResp(raw)

    def find(self, method: str, path_part: str) -> list[dict]:
        return [c for c in self.calls if c["method"] == method and path_part in c["path"]]
