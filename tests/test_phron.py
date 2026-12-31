"""Offline tests for the phron provider: HTTP faked, the box's commands run nowhere."""

from __future__ import annotations

import base64
import io
import json
import tarfile
import urllib.error
import urllib.parse

import pytest

from allbox import guard, keys
from allbox.contract import ProviderError
from allbox.providers import phron as P

SECRET = "phron-secret-value-xyz"
TOKEN = "box-access-token-abc"
LABELS = {"allbox": "1", "allbox-owner": "0123456789abcdef", "allbox-ref": "fedcba9876543210"}


class Resp(io.BytesIO):
    def __init__(self, body: bytes, headers: dict | None = None):
        super().__init__(body)
        self.headers = headers or {}


def frame(obj: dict, flags: int = 0) -> bytes:
    raw = json.dumps(obj).encode()
    return bytes([flags]) + len(raw).to_bytes(4, "big") + raw


def b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


class Phron:
    """A fake urlopen for both the API and the box's agent."""

    def __init__(self):
        self.boxes: dict[str, dict] = {}
        self.calls: list[dict] = []
        self.files: dict[str, bytes] = {}
        self.commands: list[dict] = []
        self.exec_result = lambda process: (0, "", "")
        self.fail: list[tuple[str, str, int, str]] = []  # (method, path end, status, message), used once
        self.streams: list[bytes] = []  # answers to the next Start and Connect calls, before exec_result

    def __call__(self, req, timeout=None):
        u = urllib.parse.urlsplit(req.full_url)
        q = dict(urllib.parse.parse_qsl(u.query))
        method, path = req.get_method(), u.path
        headers = {k.lower(): v for k, v in req.header_items()}
        self.calls.append(
            {"method": method, "host": u.netloc, "path": path, "query": q, "headers": headers, "data": req.data}
        )
        for i, (m, end, status, msg) in enumerate(self.fail):
            if m == method and path.endswith(end):
                del self.fail[i]
                raise self.error(req, status, msg)
        if u.netloc.startswith("49983-"):
            return self.agent(req, method, path, q, headers)
        assert headers["x-api-key"] == SECRET
        body = json.loads(req.data) if req.data else None
        if path == "/v2/sandboxes" and method == "POST":
            sid = f"sb-{len(self.boxes) + 1}"
            self.boxes[sid] = {"state": "running", "body": body}
            return self.ok({"sandboxID": sid, "envdAccessToken": TOKEN, **self.size(body)})
        if path == "/v2/sandboxes":
            ids = sorted(i for i in self.boxes if self.matches(self.boxes[i], q.get("metadata")))
            at = int(q.get("nextToken", 0))  # pages of one, to exercise x-next-token
            rows = [
                {
                    "sandboxID": i,
                    "state": self.boxes[i]["state"],
                    "startedAt": "t",
                    "metadata": self.boxes[i]["body"].get("metadata", {}),
                }
                for i in ids[at : at + 1]
            ]
            return self.ok(rows, {"x-next-token": str(at + 1)} if at + 1 < len(ids) else {})
        parts = path.removeprefix("/v2").split("/")
        sid = parts[2]
        if sid not in self.boxes:
            raise self.error(req, 404, f"Sandbox {sid} not found")
        box = self.boxes[sid]
        action = parts[3] if len(parts) > 3 else ""
        if method == "DELETE":
            del self.boxes[sid]
            return self.ok(b"")
        if action == "pause":
            box["state"] = "paused"
            return self.ok(b"")
        if action == "connect":
            box["state"] = "running"
            return self.ok({"sandboxID": sid, "envdAccessToken": TOKEN})
        if action == "timeout":
            return self.ok(b"")
        return self.ok({"sandboxID": sid, "state": box["state"], "diskSizeMB": box["body"].get("diskSizeMB", 4096)})

    @staticmethod
    def matches(box, query):
        """Phron's `metadata` list filter: the value is unquoted, split into pairs, and each half unquoted again."""
        if not query:
            return True
        unquote = urllib.parse.unquote_plus
        pairs = [p.split("=") for p in unquote(query).split("&")]
        return all(box["body"].get("metadata", {}).get(unquote(k)) == unquote(v) for k, v in pairs)

    @staticmethod
    def size(body):
        return {"cpuCount": body["cpuCount"], "memoryMB": body["memoryMB"]}

    @staticmethod
    def ok(obj, headers=None):
        return Resp(obj if isinstance(obj, bytes) else json.dumps(obj).encode(), headers)

    @staticmethod
    def error(req, status, msg):
        return urllib.error.HTTPError(
            req.full_url, status, "err", {}, io.BytesIO(json.dumps({"message": msg}).encode())
        )

    def agent(self, req, method, path, q, headers):
        assert headers["x-access-token"] == TOKEN and "x-api-key" not in headers
        if path == "/files":
            if method == "POST":
                self.files[q["path"]] = req.data
                return self.ok([])
            if q["path"] not in self.files:
                raise self.error(req, 404, "no such file")
            return Resp(self.files[q["path"]])
        process = json.loads(req.data[5:])["process"]
        if self.streams:
            self.commands.append(process)
            return Resp(self.streams.pop(0))
        self.commands.append(process)
        code, out, err = self.exec_result(process)
        end = {"exited": True, **({"exitCode": code} if code else {})}
        events = [{"data": {"stdout": b64(out)}}, {"data": {"stderr": b64(err)}}, {"end": end}]
        return Resp(b"".join(frame({"event": e}) for e in events) + frame({}, 2))


@pytest.fixture
def prov(monkeypatch):
    fake = Phron()
    monkeypatch.setattr(P.PhronProvider, "opener", staticmethod(fake))
    monkeypatch.setattr(P.PhronProvider, "sleep", staticmethod(lambda s: None))
    p = P.PhronProvider(secret=keys.remember(SECRET))
    p.fake = fake
    return p


def make(prov, **req):
    return prov.call("create", {"cpu": 1, "mem_gib": 2, "network": "open", "labels": LABELS, **req})


def test_create_sends_only_what_phron_takes(prov):
    out = make(prov, cpu=2, mem_gib=5, life_s=1800, labels=LABELS)
    assert out == {"id": "sb-1", "cpu": 2, "mem_gib": 6, "disk_gib": 4}
    assert prov.fake.boxes["sb-1"]["body"] == {
        "templateID": "base",
        "metadata": LABELS,
        "cpuCount": 2,
        "memoryMB": 6144,
        "timeout": 1800,
        "autoPause": False,
        "pausedRetentionSeconds": 86400,
    }
    create = prov.fake.calls[0]
    assert create["host"] == "api.phronsandbox.com"
    assert create["headers"]["idempotency-key"] == "allbox-fedcba9876543210"
    assert "/work" in prov.fake.commands[0]["args"][2]


def test_devbox_template_disk_and_domain_override(prov):
    prov.config = {"domain": "sandbox.example", "template": "computer"}
    make(prov, cpu=2, mem_gib=4, disk_gib=20)
    assert "diskSizeMB" not in prov.fake.boxes["sb-1"]["body"]  # the size's own disk
    make(prov, image="base@hel1", disk_gib=20)
    body = prov.fake.boxes["sb-2"]["body"]
    assert body["templateID"] == "base@hel1" and body["diskSizeMB"] == 20480
    assert prov.fake.calls[0]["host"] == "api.sandbox.example"
    assert any(c["host"] == "49983-sb-2.sandbox.example" for c in prov.fake.calls)
    for ask in (21, 40):  # past the 20 GiB of 2 vCPU: sent, not dropped
        make(prov, cpu=2, mem_gib=4, disk_gib=ask)
        assert prov.fake.boxes[f"sb-{len(prov.fake.boxes)}"]["body"]["diskSizeMB"] == ask * 1024


def test_create_retries_under_one_key_and_classifies(prov):
    prov.fake.fail = [("POST", "/v2/sandboxes", 503, "busy")]
    make(prov)
    posts = [c for c in prov.fake.calls if c["path"] == "/v2/sandboxes"]
    assert len({c["headers"]["idempotency-key"] for c in posts}) == 1 and len(posts) == 2
    for status, message, kind in (
        (404, "Template x not found", "image"),
        (400, "Your Wallet balance is empty", "credit"),
        (401, "bad key", "auth"),
    ):
        prov.fake.fail = [("POST", "/v2/sandboxes", status, message)]
        with pytest.raises(ProviderError) as e:
            make(prov)
        assert e.value.kind == kind
    with pytest.raises(ProviderError) as e:
        make(prov, cpu=25)
    assert e.value.kind == "size"


def test_sizes_per_type(prov):
    for image, ask, got in (
        ("base", (24, 96), (24, 96)),
        ("computer", (8, 32), (8, 32)),
        ("computer", (1, 5), (2, 6)),  # 1 vCPU / 6 GiB is a Performance Devbox size only
        ("computer@cpu=performance", (1, 5), (1, 6)),
        ("computer@cpu=performance", (16, 80), (16, 96)),
        ("computer@cpu=performance", (24, 48), (24, 48)),
    ):
        out = make(prov, image=image, cpu=ask[0], mem_gib=ask[1])
        assert (out["cpu"], out["mem_gib"]) == got, image
        assert prov.fake.boxes[out["id"]]["body"]["templateID"] == image
    for image, cpu in (("base", 25), ("computer", 9), ("computer@cpu=performance", 25)):
        with pytest.raises(ProviderError) as e:
            make(prov, image=image, cpu=cpu)
        assert e.value.kind == "size"


def test_a_devbox_brings_10_gib_of_disk_per_vcpu(prov):
    make(prov, image="computer@cpu=performance", cpu=16, mem_gib=32, disk_gib=160)
    make(prov, image="computer@cpu=performance", cpu=2, mem_gib=4, disk_gib=21)
    assert "diskSizeMB" not in prov.fake.boxes["sb-1"]["body"]
    assert prov.fake.boxes["sb-2"]["body"]["diskSizeMB"] == 21 * 1024


def test_failed_work_dir_deletes_the_box(prov):
    prov.fake.exec_result = lambda process: (1, "", "no sudo")
    with pytest.raises(ProviderError):
        make(prov)
    assert prov.fake.boxes == {}


def test_exec_streams_env_cwd_and_timeout(prov):
    make(prov)
    prov.fake.exec_result = lambda process: (124, "out\n", "")
    seen = []
    r = prov.call(
        "exec",
        {"id": "sb-1", "cmd": "sleep 9", "cwd": "/work", "env": {"A": "v-1"}, "timeout_s": 5},
        on_output=lambda s, d: seen.append((s, d)),
    )
    assert r["exit"] == 124 and r["stdout"] == "out\n" and "timed out after 5s" in r["stderr"]
    assert seen == [("stdout", "out\n")]
    process = prov.fake.commands[-1]
    assert process["cwd"] == "/work" and process["envs"] == {"A": "v-1"}
    assert process["args"][2] == "exec timeout -k 10 5 /bin/bash -c 'sleep 9'"


def events(*evs: dict) -> bytes:
    return b"".join(frame({"event": e}) for e in evs)


def out(s: str, stream: str = "stdout") -> dict:
    return {"data": {stream: b64(s)}}


START = {"start": {"pid": 42}}


def test_exec_takes_a_cut_stream_up_again(prov):
    """Phron ends a request after 30 min: the command goes on, and a connect replays its output from the start."""
    make(prov)
    replay = [START, out("one\ntwo\n"), out("warn\n", "stderr")]
    prov.fake.streams = [
        events(START, out("one\n"), out("warn\n", "stderr"), out("tw")),
        events(*replay) + frame({"error": {"code": "unavailable", "message": "cut"}}, 2),
        events(*replay, out("three\n"), {"end": {"exited": True, "exitCode": 3}}) + frame({}, 2),
    ]
    seen = []
    r = prov.call("exec", {"id": "sb-1", "cmd": "long", "timeout_s": 7200}, on_output=lambda s, d: seen.append((s, d)))
    assert (r["exit"], r["stdout"], r["stderr"]) == (3, "one\ntwo\nthree\n", "warn\n")
    assert "".join(d for s, d in seen if s == "stdout") == "one\ntwo\nthree\n"
    assert prov.fake.commands[-2:] == [{"pid": 42}, {"pid": 42}]
    assert [c["path"].rsplit("/", 1)[1] for c in prov.fake.calls if "/process.Process/" in c["path"]][-3:] == [
        "Start",
        "Connect",
        "Connect",
    ]


def test_exec_says_when_a_reconnect_may_repeat_output(prov, monkeypatch):
    make(prov)
    monkeypatch.setattr(P, "REPLAY", 4)
    prov.fake.streams = [events(START, out("12345")), events(START, out("345"), out("6"), {"end": {"exited": True}})]
    r = prov.call("exec", {"id": "sb-1", "cmd": "long"})
    assert r["exit"] == 0 and r["stdout"] == "123453456" and "may repeat" in r["stderr"]


def test_exec_gives_up_on_a_command_it_cannot_reach(prov):
    make(prov)
    prov.fake.streams = [events(START)] * (P.RECONNECTS + 1)
    with pytest.raises(ProviderError, match="it may still run") as e:
        prov.call("exec", {"id": "sb-1", "cmd": "long"})
    assert e.value.kind == "outage" and prov.fake.streams == []
    prov.fake.streams = [b""]  # no pid: never sent twice
    with pytest.raises(ProviderError) as e:
        prov.call("exec", {"id": "sb-1", "cmd": "long"})
    assert e.value.kind == "outage" and prov.fake.streams == []


def test_exec_gives_up_when_only_the_replay_comes_back(prov, monkeypatch):
    """Past REPLAY the replayed output looks new: a stream that keeps breaking must still end the call."""
    make(prov)
    monkeypatch.setattr(P, "REPLAY", 4)
    prov.fake.streams = [events(START, out("12345"))] * (P.RECONNECTS + 1)
    with pytest.raises(ProviderError, match="it may still run"):
        prov.call("exec", {"id": "sb-1", "cmd": "long"})
    assert prov.fake.streams == []


def test_exec_keeps_a_chatty_command_whose_streams_stay_open(prov, monkeypatch):
    """Past REPLAY, each stream that stayed open counts as reaching the command again."""
    make(prov)
    monkeypatch.setattr(P, "REPLAY", 4)
    clock = iter(range(0, 10_000, P.STEADY_S))
    monkeypatch.setattr(P.time, "monotonic", lambda: next(clock))
    cuts = [events(START, out("12345"))] * (P.RECONNECTS * 2)
    prov.fake.streams = cuts + [events(START, {"end": {"exited": True}})]
    assert prov.call("exec", {"id": "sb-1", "cmd": "long"})["exit"] == 0


def test_exec_does_not_wake_a_box_paused_meanwhile(prov):
    make(prov)
    prov.fake.streams = [events(START)]
    states = iter(["running", "paused"])
    prov.info = lambda sid: {"state": next(states)}
    with pytest.raises(ProviderError, match="paused"):
        prov.call("exec", {"id": "sb-1", "cmd": "long"})
    assert prov.fake.commands[-1].get("cmd")  # no Connect was sent


def test_exec_connect_names_no_timeout(prov):
    """A connect with no timeout leaves the end time of a running box as it is."""
    make(prov)
    prov.call("exec", {"id": "sb-1", "cmd": "true"})
    (connect,) = [c for c in prov.fake.calls if c["path"].endswith("/connect")]
    assert json.loads(connect["data"]) == {}


def test_put_and_get(prov, tmp_path):
    make(prov)
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("hello")
    prov.call("put", {"id": "sb-1", "local": str(src), "remote": "/work/x"})
    (part,) = prov.fake.files
    with tarfile.open(fileobj=io.BytesIO(prov.fake.files[part]), mode="r:gz") as t:
        assert t.getnames() == ["a.txt"]
    prov.fake.files["/work/one"] = b"data"
    prov.call("get", {"id": "sb-1", "remote": "/work/one", "local": str(tmp_path / "one"), "file": True})
    assert (tmp_path / "one").read_bytes() == b"data"
    with pytest.raises(ProviderError) as e:
        prov.call("get", {"id": "sb-1", "remote": "/nope", "local": str(tmp_path / "n"), "file": True})
    assert e.value.kind == "bad_request"


def test_pause_refuses_exec_until_resume(prov):
    make(prov)
    prov.call("pause", {"id": "sb-1"})
    before = len(prov.fake.calls)
    with pytest.raises(ProviderError, match="paused"):
        prov.call("exec", {"id": "sb-1", "cmd": "true"})
    assert prov.call("extend", {"id": "sb-1", "life_s": 600}) == {}
    assert [c["method"] for c in prov.fake.calls[before:]] == ["GET", "GET"]  # nothing woke the box
    prov.call("resume", {"id": "sb-1", "life_s": 600})
    assert json.loads(prov.fake.calls[-1]["data"]) == {"timeout": 600}
    assert prov.call("exec", {"id": "sb-1", "cmd": "true"})["exit"] == 0


def test_list_pages_destroy_and_bad_id(prov):
    make(prov)
    make(prov)
    assert [b["id"] for b in prov.call("list", {})["boxes"]] == ["sb-1", "sb-2"]
    assert prov.call("list", {"labels": {"allbox-ref": "x"}}) == {"boxes": []}
    assert prov.call("destroy", {"id": "sb-1"}) == {}
    assert prov.call("destroy", {"id": "sb-1"}) == {}  # gone = success
    with pytest.raises(ProviderError) as e:
        prov.call("exec", {"id": "evil.example/", "cmd": "true"})
    assert e.value.kind == "bad_request"


def test_labels_are_metadata_and_checked_on_the_live_box(prov):
    make(prov)
    other = {**LABELS, "allbox-ref": "0000000000000000", "team": "a b&c=d+%"}
    make(prov, labels=other)
    assert prov.fake.boxes["sb-2"]["body"]["metadata"] == other
    found = prov.call("list", {"labels": {"team": "a b&c=d+%"}})["boxes"]
    assert [(b["id"], b["labels"]) for b in found] == [("sb-2", other)]
    owner = LABELS["allbox-owner"]
    row = {"id": "sb-1", "owner": owner, "ref": LABELS["allbox-ref"]}
    caps = prov.capabilities()
    assert guard.verify_live(prov, caps, row, owner) == "ok"
    prov.fake.boxes["sb-1"]["body"]["metadata"] = {"team": "x"}
    with pytest.raises(guard.Refused, match="labels do not match"):
        guard.verify_live(prov, caps, row, owner)


def test_key_never_in_errors(prov):
    prov.fake.fail = [("POST", "/v2/sandboxes", 400, f"bad {SECRET}")]
    with pytest.raises(ProviderError) as e:
        make(prov)
    assert SECRET not in str(e.value)
