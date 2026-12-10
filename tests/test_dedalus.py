"""Offline tests for the dedalus provider: HTTP faked, guest commands canned."""

from __future__ import annotations

import base64
import itertools

import pytest

from allbox import keys
from allbox.contract import ProviderError
from allbox.providers import dedalus as D
from tests.fakehttp import FakeHttp

SECRET = "dsk_dedalus-secret-value-xyz"
LABELS = {"allbox": "1", "allbox-owner": "0123456789abcdef", "allbox-ref": "fedcba9876543210"}


class Org:
    def __init__(self):
        self.machines: dict[str, dict] = {}
        self.execs: dict[str, dict] = {}
        self.ids = itertools.count(1)
        self.idem_seen: dict[str, str] = {}
        self.exec_result = lambda argv, stdin: (0, "allbox-ready\n", "")
        self.fail_create_once = False
        self.limit = None

    def __call__(self, method, path, q, body):
        p = path.removeprefix("/v1")
        if p == "/machines" and method == "POST":
            if self.fail_create_once:
                self.fail_create_once = False
                return 503, {"error_code": "UNAVAILABLE", "message": "try again", "retryable": True}
            mid = f"dm-{next(self.ids)}"
            self.machines[mid] = {
                "machine_id": mid,
                "vcpu": body["vcpu"],
                "memory_mib": body["memory_mib"],
                "storage_gib": body["storage_gib"],
                "status": {"phase": "running"},
                "created_at": "2026-01-01T00:00:00Z",
            }
            return 200, self.machines[mid]
        if p == "/organization/autoresizing":
            if self.limit is None:
                return 404, {"error_code": "RESOURCE_NOT_FOUND", "message": "no plan"}
            return 200, {"effective_cpu_max_vcpu": self.limit[0], "effective_memory_max_mib": self.limit[1]}
        if p == "/machines" and method == "GET":
            return 200, {"items": list(self.machines.values())}
        parts = p.split("/")
        mid = parts[2]
        if mid not in self.machines:
            return 404, {"error_code": "RESOURCE_NOT_FOUND", "message": "no machine"}
        m = self.machines[mid]
        if len(parts) == 3:
            if method == "GET":
                return 200, m
            if method == "DELETE":
                m["status"] = {"phase": "destroying"}
                return 200, {}
        if parts[3] == "executions" and method == "POST":
            eid = f"ex-{next(self.ids)}"
            code, out, err = self.exec_result(body["command"], body.get("stdin"))
            self.execs[eid] = {
                "execution_id": eid,
                "status": "running",
                "code": code,
                "out": out,
                "err": err,
                "started_at": "x",
                "body": body,
            }
            return 200, {"execution_id": eid, "status": "queued"}
        if parts[3] == "executions" and len(parts) == 5:
            e = self.execs[parts[4]]
            return 200, {
                "execution_id": e["execution_id"],
                "status": "succeeded" if e["code"] == 0 else "failed",
                "exit_code": e["code"],
                "started_at": "x",
            }
        if parts[3] == "executions" and parts[5] == "output":
            e = self.execs[parts[4]]
            return 200, {"stdout": e["out"], "stderr": e["err"]}
        if parts[3] in ("sleep", "wake"):
            m["status"] = {"phase": "sleeping" if parts[3] == "sleep" else "running"}
            return 200, {}
        return 404, {"message": f"no route {method} {path}"}


@pytest.fixture
def prov(monkeypatch):
    org = Org()
    http = FakeHttp(org)
    monkeypatch.setattr(D.DedalusProvider, "opener", staticmethod(http))
    monkeypatch.setattr(D.DedalusProvider, "sleep", staticmethod(lambda s: None))
    p = D.DedalusProvider(secret=keys.remember(SECRET))
    p.org, p.http = org, http
    return p


def test_create_shape_idempotency_and_record(prov):
    prov.org.fail_create_once = True  # a 503 is sent again under the same Idempotency-Key
    out = prov.call("create", {"cpu": 0.3, "mem_gib": 1.5, "disk_gib": 0, "network": "open", "labels": LABELS})
    posts = prov.http.find("POST", "/v1/machines")
    creates = [c for c in posts if c["path"] == "/v1/machines"]
    assert len(creates) == 2
    assert creates[0]["headers"]["Idempotency-key"] == creates[1]["headers"]["Idempotency-key"]
    assert creates[0]["body"]["vcpu"] == 0.5 and creates[0]["body"]["memory_mib"] == 1536
    assert creates[0]["body"]["storage_gib"] == 10 and creates[0]["body"]["autosleep"] == "1800s"
    assert out["id"] == "dm-1" and out["cpu"] == 0.5 and out["mem_gib"] == 1.5
    marker = [c for c in prov.http.calls if c["body"] and "/var/lib/allbox/owner" in str(c["body"].get("command"))]
    assert marker and "fedcba9876543210" in marker[0]["body"]["stdin"]
    assert prov.records()["dm-1"]["labels"] == LABELS
    for c in prov.http.calls:
        assert SECRET not in c["url"] and SECRET not in str(c["body"])


def test_list_filters_on_record_labels_and_foreign_is_refused(prov):
    a = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    prov.org.machines["dm-foreign"] = {"machine_id": "dm-foreign", "status": {"phase": "running"}, "created_at": "z"}
    mine = prov.call("list", {"labels": {"allbox-ref": "fedcba9876543210"}})["boxes"]
    assert [b["id"] for b in mine] == [a["id"]]
    every = {b["id"]: b["labels"] for b in prov.call("list", {})["boxes"]}
    assert every["dm-foreign"] == {}
    for op, req in (("destroy", {}), ("exec", {"cmd": "true"}), ("pause", {})):
        with pytest.raises(ProviderError):
            prov.call(op, {"id": "dm-foreign", **req})
    assert prov.org.machines["dm-foreign"]["status"]["phase"] == "running"
    assert not prov.http.find("DELETE", "dm-foreign")


def test_destroy_and_gone_is_success(prov):
    a = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert prov.call("destroy", {"id": a["id"]}) == {}
    d = prov.http.find("DELETE", a["id"])[0]
    assert d["query"] == {"force": "true"}
    assert a["id"] not in prov.records()
    assert prov.call("destroy", {"id": a["id"]}) == {}
    assert prov.call("destroy", {"id": "dm-never"}) == {}


def test_exec_wraps_timeout_cwd_env_and_exit(prov):
    a = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    prov.org.exec_result = lambda argv, stdin: (3, "out\n", "err\n")
    seen = []
    r = prov.call(
        "exec", {"id": a["id"], "cmd": "make", "env": {"K": "v"}, "timeout_s": 9}, on_output=lambda s, t: seen.append(s)
    )
    assert r == {"exit": 3, "stdout": "out\n", "stderr": "err\n"}
    body = prov.org.execs[max(prov.org.execs, key=lambda k: int(k.split("-")[1]))]["body"]
    line = body["command"][2]
    assert "timeout -k 10 9 /bin/bash -c" in line and "cd /work" in line
    assert "K=v" not in line and body["stdin"] == "export K=v\n"  # env on stdin, never in the command
    assert seen == ["stdout", "stderr"]
    prov.org.exec_result = lambda argv, stdin: (0, "", "")
    prov.org.execs.clear()

    def expired(method, path, q, body, inner=prov.http.handler):
        st, obj = inner(method, path, q, body)
        if method == "GET" and "/executions/" in path and not path.endswith("output"):
            obj = {**obj, "status": "expired", "exit_code": None}
        return st, obj

    prov.http.handler = expired
    assert prov.call("exec", {"id": a["id"], "cmd": "sleep 99", "timeout_s": 1})["exit"] == 124


def test_put_chunks_reassemble(prov, tmp_path, monkeypatch):
    a = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    monkeypatch.setattr(D, "PUT_CHUNK", 1000)
    src = tmp_path / "blob.bin"
    data = __import__("os").urandom(5000)
    src.write_bytes(data)
    lines = []
    monkeypatch.setattr(
        prov, "sh", lambda mid, line, stdin=None, timeout_s=120, kind="other": lines.append((line, stdin)) or ""
    )
    prov.call("put", {"id": a["id"], "local": str(src), "remote": "/work/x/blob.bin"})
    chunks = [base64.b64decode(s) for line, s in lines if s and "base64 -d" in line]
    assert len(chunks) >= 2
    tgz = b"".join(chunks)
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(tgz)) as t:
        assert t.extractfile("blob.bin").read() == data
    assert "/work/x/blob.bin" in lines[-1][0]


def test_network_and_errors(prov):
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"network": "none", "labels": LABELS})
    assert ei.value.kind == "unsupported"

    def denied(method, path, q, body):
        return 401, {"error_code": "AUTH_REQUIRED", "message": f"key {SECRET} rejected"}

    prov.http.handler = denied
    with pytest.raises(ProviderError) as ei:
        prov.call("list", {})
    assert ei.value.kind == "auth" and SECRET not in str(ei.value)


def test_pause_resume(prov):
    a = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    prov.call("pause", {"id": a["id"]})
    assert prov.org.machines[a["id"]]["status"]["phase"] == "sleeping"
    prov.call("resume", {"id": a["id"]})
    assert prov.org.machines[a["id"]]["status"]["phase"] == "running"


def test_create_answers_lost_are_learned_under_the_same_key(prov):
    real = prov.org.__call__
    keys_seen = []
    n = itertools.count()

    def flaky(method, path, q, body):
        if method == "POST" and path.endswith("/machines"):
            keys_seen.append({k.lower(): v for k, v in prov.http.calls[-1]["headers"].items()}["idempotency-key"])
            if next(n) < 4:  # the server made it, but four answers in a row are lost
                if not prov.org.machines:
                    real(method, path, q, body)
                return 503, {"error_code": "UNAVAILABLE", "message": "lost", "retryable": True}
            return 200, next(iter(prov.org.machines.values()))
        return real(method, path, q, body)

    prov.http.handler = flaky
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert out["id"] in prov.org.machines and len(keys_seen) == 5
    assert len(set(keys_seen)) == 1 and keys_seen[0].startswith("allbox-create-")


def test_create_never_answered_names_the_key(prov):
    prov.http.handler = lambda method, path, q, body: (503, {"error_code": "UNAVAILABLE", "retryable": True})
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert ei.value.kind == "outage" and "Idempotency-Key allbox-create-" in str(ei.value)


def test_failed_create_cleanup_failing_raises_with_box_id(prov):
    prov.org.exec_result = lambda argv, stdin: (1, "", "no shell")
    real = prov.org.__call__

    def no_delete(method, path, q, body):
        if method == "DELETE":
            return 500, {"error_code": "INTERNAL", "message": "busy"}
        return real(method, path, q, body)

    prov.http.handler = no_delete
    prov.clock = iter(range(0, 10**6, 100)).__next__  # wait_ready gives up fast
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    (mid,) = prov.org.machines
    assert ei.value.box_id == mid and mid in prov.records()


def test_get_missing_path_is_bad_request(prov, tmp_path):
    a = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    prov.org.exec_result = lambda argv, stdin: (44, "", "")
    with pytest.raises(ProviderError) as ei:
        prov.call("get", {"id": a["id"], "remote": "/work/nope", "local": str(tmp_path / "x")})
    assert ei.value.kind == "bad_request"


def test_record_file_is_private(prov):
    import os
    import stat

    prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert stat.S_IMODE(os.stat(prov._record_path()).st_mode) == 0o600


# ---- nimrod adapter parity


def test_plan_limit_is_a_size_error_before_create(prov):
    prov.org.limit = (4, 8192)
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"cpu": 8, "mem_gib": 4, "labels": {"a": "1"}})
    assert ei.value.kind == "size" and prov.org.machines == {}
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"cpu": 2, "mem_gib": 16, "labels": {"a": "1"}})
    assert ei.value.kind == "size"
    assert prov.call("create", {"cpu": 4, "mem_gib": 8, "labels": {"a": "1"}})["cpu"] == 4


def test_prebuilt_image_and_probe_files(prov):
    prov.config = {"prebuilt": {"lean": "img-lean"}}
    prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": {"a": "1"}, "prebuilt": "lean"})
    posts = [c for c in prov.http.calls if c["method"] == "POST" and c["url"].endswith("/v1/machines")]
    assert posts[-1]["body"]["image_id"] == "img-lean"
    prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": {"a": "1"}, "prebuilt": "lean", "image": "img-x"})
    posts = [c for c in prov.http.calls if c["method"] == "POST" and c["url"].endswith("/v1/machines")]
    assert posts[-1]["body"]["image_id"] == "img-x"
    for f in ("/usr/bin/tr", "/usr/bin/mv", "/usr/bin/head", "/usr/bin/tar"):
        assert f in D.PROBE


def test_kind_of_parity():
    assert D.kind_of(400, "AUTH_REQUIRED", "") == "auth"
    assert D.kind_of(400, "BETA_ACCESS_REQUIRED", "") == "auth"
    assert D.kind_of(403, "", "autoresizing is off for this org") == "other"
    assert D.kind_of(403, "", "nope") == "auth"


def test_list_sleeping_box_has_stopped_and_snapshots_empty(prov):
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": {"a": "1"}})
    prov.org.machines[out["id"]]["status"] = {"phase": "sleeping", "last_transition_at": "2026-12-09T01:00:00Z"}
    (b,) = prov.call("list", {"labels": {"a": "1"}})["boxes"]
    assert b["state"] == "sleeping" and b["stopped"] == "2026-12-09T01:00:00Z"
    assert prov.call("list", {"snapshots": True, "labels": {}}) == {"snapshots": []}


def test_get_file_refuses_directory(prov, tmp_path):
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": {"a": "1"}})
    prov.org.exec_result = lambda argv, stdin: (0, "DIR\n", "")
    with pytest.raises(ProviderError) as ei:
        prov.call("get", {"id": out["id"], "remote": "/work/d", "local": str(tmp_path / "d"), "file": True})
    assert ei.value.kind == "bad_request" and "regular file" in str(ei.value)


def test_invalid_state_execution_is_outage(prov):
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": {"a": "1"}})
    real = prov.org.__call__

    def patched(method, path, q, body):
        st, b = real(method, path, q, body)
        if "/executions/" in path and not path.endswith("/output") and method == "GET":
            b = {**b, "status": "failed", "error_code": "INVALID_STATE", "exit_code": None}
        return st, b

    prov.http.handler = patched
    with pytest.raises(ProviderError) as ei:
        prov.call("exec", {"id": out["id"], "cmd": "true", "timeout_s": 5})
    assert ei.value.kind == "outage"


def test_create_answers_whole_sizes_as_ints(prov):
    """nimrod decodes the sizes into Go ints, which reject 2.0; a part size stays a float."""
    import json

    out = prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS})
    assert json.dumps({k: out[k] for k in ("cpu", "mem_gib", "disk_gib")}) == '{"cpu": 2, "mem_gib": 4, "disk_gib": 10}'
    out = prov.call("create", {"cpu": 0.3, "mem_gib": 1.5, "labels": LABELS})
    assert (out["cpu"], out["mem_gib"]) == (0.5, 1.5)
