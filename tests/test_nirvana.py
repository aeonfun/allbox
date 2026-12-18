"""Offline tests for the nirvana provider: HTTP and ssh are faked."""

from __future__ import annotations

import itertools

import pytest

from allbox import keys
from allbox.contract import ProviderError
from allbox.providers import nirvana as N
from tests.fakehttp import FakeHttp

SECRET = "nirvana-secret-key-abcdefgh"


class Cloud:
    def __init__(self):
        self.vms: dict[str, dict] = {}
        self.vpcs: dict[str, dict] = {}
        self.rules: dict[str, dict] = {}
        self.ids = itertools.count(1)
        self.fail_delete_vpc = 0
        self.types: dict[str, list] = {}  # region -> instance types (default list when not set)
        self.full: set[str] = set()  # regions whose VM POST answers 409 no capacity

    def op(self, rid, kind="vm"):
        return 200, {"id": f"op-{next(self.ids)}", "status": "done", "resource_id": rid, "kind": kind}

    def __call__(self, method, path, q, body):
        p = path.removeprefix("/v1")
        if p == "/projects":
            return 200, {"items": [{"id": "proj-1", "name": "Default"}]}
        if p == "/instance_types":
            if q.get("region") in self.types:
                return 200, {"items": self.types[q["region"]]}
            return 200, {
                "items": [
                    {"name": "n1-highcpu-2", "vcpu": 2, "memory_gb": 4, "available": True},
                    {"name": "n1-standard-2", "vcpu": 2, "memory_gb": 8, "available": True},
                    {"name": "n1-highcpu-64", "vcpu": 64, "memory_gb": 128, "available": False},
                ]
            }
        if p == "/compute/vms/os_images":
            return 200, {"items": [{"name": "ubuntu-noble-2026-01-01"}, {"name": "ubuntu-noble-2026-06-01"}]}
        if p == "/networking/vpcs" and method == "GET":
            return 200, {
                "items": [v for v in self.vpcs.values() if v.get("region", q.get("region")) == q.get("region")]
            }
        if p == "/networking/vpcs" and method == "POST":
            vid = f"vpc-{next(self.ids)}"
            self.vpcs[vid] = {
                "id": vid,
                "name": body["name"],
                "tags": body["tags"],
                "region": body["region"],
                "status": "ready",
                "subnet": {"id": "sub-" + vid, "cidr": "10.0.0.0/24"},
            }
            return self.op(vid, "vpc")
        if p.startswith("/networking/vpcs/"):
            parts = p.split("/")
            vpc = parts[3]
            if len(parts) == 4 and method == "DELETE":
                if self.fail_delete_vpc:
                    self.fail_delete_vpc -= 1
                    return 409, {"message": "in use"}
                self.vpcs.pop(vpc, None)
                return self.op(vpc, "vpc")
            if len(parts) == 5 and method == "GET":
                return 200, {"items": [r for r in self.rules.values() if r["vpc"] == vpc]}
            if len(parts) == 5 and method == "POST":
                rid = f"fw-{next(self.ids)}"
                self.rules[rid] = {"id": rid, "vpc": vpc, **body, "status": "ready"}
                return self.op(rid, "rule")
            if len(parts) == 6 and method == "PATCH":
                self.rules[parts[5]].update(body)
                return self.op(parts[5], "rule")
            if len(parts) == 6 and method == "DELETE":
                self.rules.pop(parts[5], None)
                return self.op(parts[5], "rule")
        if p == "/compute/vms" and method == "GET":
            rows = [v for v in self.vms.values() if v.get("region", q.get("region")) == q.get("region")]
            return 200, {"items": rows, "pagination": {}}
        if p == "/compute/vms" and method == "POST":
            if body["region"] in self.full:
                return 409, {"message": f"insufficient capacity for {body['instance_type']} in {body['region']}"}
            vid = f"vm-{next(self.ids)}"
            vpc = next(v for v in self.vpcs.values() if v["subnet"].get("id") == body["subnet_id"])
            self.vms[vid] = {
                "id": vid,
                "name": body["name"],
                "tags": body["tags"],
                "region": body["region"],
                "status": "ready",
                "public_ip": "203.0.113.9",
                "private_ip": "10.0.0.5",
                "vpc_id": vpc["id"],
                "created_at": "2026-01-01T00:00:00Z",
            }
            return self.op(vid)
        if p.startswith("/compute/vms/"):
            vid = p.split("/")[3]
            if vid not in self.vms:
                return 404, {"type": "not_found", "message": "vm not found"}
            if method == "GET":
                return 200, self.vms[vid]
            if method == "DELETE":
                self.vms.pop(vid)
                return self.op(vid)
        if p.startswith("/operations/"):
            return 200, {"id": p.split("/")[-1], "status": "done"}
        return 404, {"message": f"no route {method} {path}"}


class SshLog:
    def __init__(self):
        self.calls = []
        self.stdins = []

    def __call__(self, argv, timeout, on_output=None, stdin=None, stdout_file=None):
        self.calls.append(argv)
        self.stdins.append(stdin)
        remote = argv[-1]
        if "exit 7" in remote:
            return 7, b"", b"boom"
        return 0, b"hi\n", b""


@pytest.fixture
def prov(monkeypatch):
    cloud = Cloud()
    http = FakeHttp(cloud)
    ssh = SshLog()
    monkeypatch.setattr(N.NirvanaProvider, "opener", staticmethod(http))
    monkeypatch.setattr(N.NirvanaProvider, "ssh_runner", staticmethod(ssh))
    monkeypatch.setattr(N.NirvanaProvider, "sleep", staticmethod(lambda s: None))
    monkeypatch.setattr(N.R, "my_ip", lambda urls=None, opener=None: "198.51.100.7")
    monkeypatch.setattr(N.R, "box_key", _fake_key)
    p = N.NirvanaProvider(secret=keys.remember(SECRET))
    p.cloud, p.http, p.sshlog = cloud, http, ssh
    return p


def _fake_key(provider, box):
    from allbox.providers._remote import safe_name, state

    d = state(provider) / "keys" / safe_name(box)
    d.mkdir(parents=True, exist_ok=True)
    k = d / "id_ed25519"
    k.write_text("PRIVATE")
    (d / "id_ed25519.pub").write_text("ssh-ed25519 AAAA test")
    return k


LABELS = {"allbox": "1", "allbox-owner": "0123456789abcdef", "allbox-ref": "fedcba9876543210", "team": "x y"}


def test_tags_round_trip():
    tags = N.label_tags(LABELS)
    assert "al:allbox:1" in tags and any(t.startswith("alx:") for t in tags)  # "x y" has a space: hex form
    assert N.labels_of(tags) == LABELS


def test_create_request_shape_vpc_rule_and_list(prov):
    out = prov.call("create", {"cpu": 2, "mem_gib": 4, "disk_gib": 0, "network": "open", "labels": LABELS})
    assert out["cpu"] == 2 and out["mem_gib"] == 4 and out["disk_gib"] == 64
    post = prov.http.find("POST", "/compute/vms")[0]["body"]
    assert post["instance_type"] == "n1-highcpu-2"  # cheapest type that fits
    assert post["os_image_name"] == "ubuntu-noble-2026-06-01"
    assert post["name"].startswith("allbox-") and "allbox" in post["tags"]
    assert post["boot_volume"] == {"size": 64, "type": "abs"}
    # key only in the header, never in a body or URL
    for c in prov.http.calls:
        assert SECRET not in c["url"] and SECRET not in str(c["body"])
        assert c["headers"].get("Authorization") == "Bearer " + SECRET
    vpc = next(iter(prov.cloud.vpcs.values()))
    assert vpc["name"] == "allbox-vpc"
    rule = next(iter(prov.cloud.rules.values()))
    assert rule["source_address"] == "198.51.100.7/32" and rule["destination_address"] == "10.0.0.5/32"
    assert rule["destination_ports"] == ["22"]
    boxes = prov.call("list", {"labels": {"allbox-ref": "fedcba9876543210"}})["boxes"]
    assert [b["id"] for b in boxes] == [out["id"]] and boxes[0]["labels"] == LABELS


def test_vpc_reused_then_deleted_with_last_box(prov):
    a = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    b = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert len(prov.http.find("POST", "/networking/vpcs")) == 1 + 2  # one VPC create + two rule creates
    assert len(prov.cloud.vpcs) == 1
    prov.call("destroy", {"id": a["id"]})
    assert len(prov.cloud.vpcs) == 1  # b still in it
    prov.call("destroy", {"id": b["id"]})
    assert prov.cloud.vpcs == {} and prov.cloud.rules == {}


def test_keep_vpc_keeps_it_after_the_last_box(prov):
    prov.config = {"keep_vpc": True}
    a = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    prov.call("destroy", {"id": a["id"]})
    assert len(prov.cloud.vpcs) == 1 and prov.cloud.rules == {}  # VPC kept, the VM's rule still dropped
    prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert len(prov.http.find("POST", "/networking/vpcs")) == 1 + 2  # reused: still one VPC create


def test_other_vpc_and_foreign_vm_never_touched(prov):
    prov.cloud.vpcs["other"] = {"id": "other", "name": "someone-vpc", "tags": [], "status": "ready", "subnet": {}}
    prov.cloud.vms["vm-x"] = {"id": "vm-x", "name": "prod-db", "tags": [], "status": "ready", "vpc_id": "other"}
    a = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    with pytest.raises(ProviderError):
        prov.call("destroy", {"id": "vm-x"})
    with pytest.raises(ProviderError):
        prov.call("exec", {"id": "vm-x", "cmd": "true"})
    prov.call("destroy", {"id": a["id"]})
    assert "vm-x" in prov.cloud.vms and "other" in prov.cloud.vpcs
    # foreign VM shows in list {} with no labels, so the core refuses it
    boxes = prov.call("list", {})["boxes"]
    assert boxes == [{"id": "vm-x", "labels": {}, "created": "", "state": "ready"}]


def test_exec_repoints_rule_when_ip_moves(prov, monkeypatch):
    a = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    prov._ip = "192.0.2.44"
    out = prov.call("exec", {"id": a["id"], "cmd": "echo hi", "cwd": "/work", "env": {"A": "b c"}, "timeout_s": 30})
    assert out["exit"] == 0 and out["stdout"] == "hi\n"
    rule = next(iter(prov.cloud.rules.values()))
    assert rule["source_address"] == "192.0.2.44/32"
    assert len(prov.http.find("PATCH", "/firewall_rules/")) == 1
    remote = prov.sshlog.calls[-1][-1]
    assert remote.startswith("timeout -k 10 30 bash -lc ") and "b c" not in remote  # env never in argv
    assert prov.sshlog.stdins[-1] == b"export A='b c'\n"
    assert prov.call("exec", {"id": a["id"], "cmd": "exit 7"})["exit"] == 7


def test_destroy_gone_is_success_and_errors_scrubbed(prov):
    assert prov.call("destroy", {"id": "vm-missing"}) == {}

    def bad(method, path, q, body):
        return 401, {"message": f"bad key {SECRET}"}

    prov.http.handler = bad
    with pytest.raises(ProviderError) as ei:
        prov.call("list", {})
    assert ei.value.kind == "auth" and SECRET not in str(ei.value)


def test_network_none_refused(prov):
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"cpu": 1, "mem_gib": 1, "network": "none", "labels": LABELS})
    assert ei.value.kind == "unsupported"
    assert prov.http.calls == []


def test_no_key_is_auth():
    with pytest.raises(ProviderError) as ei:
        N.NirvanaProvider(secret="").call("list", {})
    assert ei.value.kind == "auth"


def test_failed_create_cleanup_failing_raises_with_box_id(prov):
    def broken(argv, timeout, on_output=None, stdin=None, stdout_file=None):
        return 1, b"", b"cloud-init exploded"

    prov.ssh_runner = staticmethod(broken)
    real = prov.cloud.__call__

    def no_delete(method, path, q, body):
        if method == "DELETE" and "/compute/vms/" in path:
            return 500, {"message": "busy"}
        return real(method, path, q, body)

    prov.http.handler = no_delete
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    (vid,) = prov.cloud.vms
    assert ei.value.box_id == vid and "may still bill" in str(ei.value)


def test_failed_create_deletes_its_vm(prov):
    prov.ssh_runner = staticmethod(lambda argv, timeout, on_output=None, stdin=None, stdout_file=None: (1, b"", b"x"))
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert ei.value.box_id is None and prov.cloud.vms == {} and prov.cloud.vpcs == {}


def test_lost_create_answer_finds_and_deletes_the_vm(prov):
    real = prov.cloud.__call__

    def lost(method, path, q, body):
        code, ans = real(method, path, q, body)
        if method == "POST" and path.endswith("/compute/vms"):
            return 503, {"message": "gateway lost the answer"}  # the VM was made all the same
        return code, ans

    prov.http.handler = lost
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert ei.value.kind == "outage" and prov.cloud.vms == {}


def test_vpc_kept_while_an_own_vm_is_still_unplaced(prov):
    a = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    prov.cloud.vms["vm-new"] = {"id": "vm-new", "name": "allbox-other", "tags": ["allbox"], "status": "creating"}
    prov.call("destroy", {"id": a["id"]})
    assert len(prov.cloud.vpcs) == 1  # another process's create is about to land in it
    del prov.cloud.vms["vm-new"]
    prov.maybe_drop_vpc()
    assert prov.cloud.vpcs == {}


def test_put_get_5mb_through_local_ssh(prov, tmp_path, monkeypatch):
    import hashlib
    import os

    from tests.test_remote_ssh import install_fake_ssh

    a = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    install_fake_ssh(tmp_path, monkeypatch)
    prov.ssh_runner = None  # the real runner, through the local fake ssh
    src = tmp_path / "big.bin"
    src.write_bytes(os.urandom(5_200_000))
    box = tmp_path / "box" / "big.bin"
    prov.call("put", {"id": a["id"], "local": str(src), "remote": str(box)})
    back = tmp_path / "back.bin"
    prov.call("get", {"id": a["id"], "remote": str(box), "local": str(back)})
    assert hashlib.sha256(back.read_bytes()).digest() == hashlib.sha256(src.read_bytes()).digest()
    with pytest.raises(ProviderError) as ei:
        prov.call("get", {"id": a["id"], "remote": str(tmp_path / "nope"), "local": str(back)})
    assert ei.value.kind == "bad_request"


# ---- myapp adapter parity


def test_get_file_uses_scp_no_shell(prov, tmp_path):
    out = prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS})
    prov.sshlog.calls.clear()
    prov.call("get", {"id": out["id"], "remote": "/work/bin/tool", "local": str(tmp_path / "d" / "tool"), "file": True})
    (argv,) = prov.sshlog.calls
    assert argv[0] == "scp" and argv[-2] == "ubuntu@203.0.113.9:/work/bin/tool"
    assert argv[-1] == str(tmp_path / "d" / "tool") and (tmp_path / "d").is_dir()
    assert "-F" in argv and "BatchMode=yes" in argv


def test_get_file_scp_failure_kinds(prov, tmp_path, monkeypatch):
    out = prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS})
    for code, err, kind in (
        (1, b"scp: /work/x: not a regular file", "other"),
        (255, b"ssh: connect: Connection timed out", "transfer"),
    ):
        monkeypatch.setattr(N.NirvanaProvider, "ssh_runner", staticmethod(lambda *a, c=code, e=err, **k: (c, b"", e)))
        with pytest.raises(ProviderError) as ei:
            prov.call("get", {"id": out["id"], "remote": "/work/x", "local": str(tmp_path / "x"), "file": True})
        assert ei.value.kind == kind


def test_prebuilt_from_and_snapshots_list(prov):
    prov.config = {"prebuilt": {"lean": "ubuntu-noble-lean-2026"}}
    prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS, "prebuilt": "lean"})
    assert prov.http.find("POST", "/compute/vms")[-1]["body"]["os_image_name"] == "ubuntu-noble-lean-2026"
    prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS, "prebuilt": "nope"})
    assert prov.http.find("POST", "/compute/vms")[-1]["body"]["os_image_name"] == "ubuntu-noble-2026-06-01"
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS, "from": "snap-1"})
    assert ei.value.kind == "unsupported"
    assert prov.call("list", {"snapshots": True, "labels": {}}) == {"snapshots": []}


class _Proc:
    def __init__(self, argv, **kw):
        self.argv, self.kw, self.data = argv, kw, b""
        self.stdin = self

    def write(self, b):
        self.data += b

    def close(self):
        pass


def test_reaper_option_spawns_detached_reaper_and_reap_deletes(prov, monkeypatch):
    spawned = []
    monkeypatch.setattr(
        N.NirvanaProvider, "spawn", staticmethod(lambda argv, **kw: spawned.append(_Proc(argv, **kw)) or spawned[-1])
    )
    prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS, "life_s": 600})
    assert spawned == []  # off by default: the allbox reaper ends boxes
    prov.config = {"reaper": True}
    out = prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS, "life_s": 600})
    (p,) = spawned
    assert p.argv[1:] == ["-m", "allbox.plugin", "nirvana", "_reap"]
    assert p.kw["start_new_session"] and p.kw["env"]["ALLBOX_SECRET"] == SECRET
    assert SECRET not in " ".join(p.argv)
    req = __import__("json").loads(p.data)
    assert req["id"] == out["id"] and req["at"] > 0
    assert out["id"] in prov.cloud.vms
    assert prov.call("_reap", {"id": out["id"], "at": 0}) == {}
    assert out["id"] not in prov.cloud.vms


def test_caps_follow_the_types_on_sale():
    # biggest on sale in us-sva-2 (2026-12-17): n1-highcpu-64, n1-standard-64 (64/256), n1-highmem-48 (48/384)
    c = N.NirvanaProvider.CAPS
    assert (c.max_cpu, c.max_mem_gib) == (64, 384)


def _t(name, cpu, mem, available=True):
    return {"name": name, "vcpu": cpu, "memory_gb": mem, "available": available}


SVA = [_t("n1-highcpu-2", 2, 4), _t("n1-highcpu-16", 16, 32, False)]
WDC = [_t("n1-highcpu-2", 2, 4), _t("n1-highcpu-16", 16, 32)]


def test_regions_next_region_when_no_type_fits(prov):
    prov.config = {"regions": ["us-sva-2", "us-wdc-1"]}
    prov.cloud.types = {"us-sva-2": SVA, "us-wdc-1": WDC}
    out = prov.call("create", {"cpu": 16, "mem_gib": 32, "labels": LABELS})
    post = prov.http.find("POST", "/compute/vms")[0]["body"]
    assert post["region"] == "us-wdc-1" and post["instance_type"] == "n1-highcpu-16" and out["cpu"] == 16
    assert [v["region"] for v in prov.cloud.vpcs.values()] == ["us-wdc-1"]  # VPC made in that region only
    # a small ask stays in the first region; list covers both
    small = prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS})
    assert prov.cloud.vms[small["id"]]["region"] == "us-sva-2"
    assert {b["id"] for b in prov.call("list", {})["boxes"]} == {out["id"], small["id"]}
    prov.call("destroy", {"id": out["id"]})
    assert [v["region"] for v in prov.cloud.vpcs.values()] == ["us-sva-2"]  # wdc VPC went with its last VM


def test_regions_next_region_on_capacity_refusal(prov):
    prov.config = {"regions": ["us-sva-2", "us-wdc-1"]}
    prov.cloud.full = {"us-sva-2"}
    out = prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS})
    assert [c["body"]["region"] for c in prov.http.find("POST", "/compute/vms")] == ["us-sva-2", "us-wdc-1"]
    assert prov.cloud.vms[out["id"]]["region"] == "us-wdc-1"


def test_regions_none_fits_is_size_and_leaves_nothing(prov):
    prov.config = {"regions": ["us-sva-2", "us-wdc-1"]}
    prov.cloud.types = {"us-sva-2": SVA, "us-wdc-1": SVA}
    with pytest.raises(ProviderError) as e:
        prov.call("create", {"cpu": 16, "mem_gib": 32, "labels": LABELS})
    assert e.value.kind == "size" and "us-sva-2" in str(e.value) and "us-wdc-1" in str(e.value)
    assert prov.cloud.vms == {} and not prov.http.find("POST", "/compute/vms")
    from allbox.providers._remote import state

    assert not list((state("nirvana") / "keys").glob("*/id_ed25519"))  # no key left behind


def test_last_region_capacity_refusal_raises(prov):
    prov.cloud.full = {"us-sva-2"}
    with pytest.raises(ProviderError):
        prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS})
    assert prov.cloud.vms == {}


def test_keep_vpc_per_region(prov):
    prov.config = {"regions": ["us-sva-2", "us-wdc-1"], "keep_vpc": ["us-sva-2"]}
    prov.cloud.types = {"us-sva-2": SVA, "us-wdc-1": WDC}
    a = prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS})
    b = prov.call("create", {"cpu": 16, "mem_gib": 32, "labels": LABELS})
    prov.call("destroy", {"id": a["id"]})
    prov.call("destroy", {"id": b["id"]})
    assert [v["region"] for v in prov.cloud.vpcs.values()] == ["us-sva-2"]  # kept there, dropped in wdc


def test_ready_check_timeout_is_retried_until_ready_s(prov):
    tries = []

    def slow_once(argv, timeout, on_output=None, stdin=None, stdout_file=None):
        if "cloud-init status" in argv[-1]:
            tries.append(timeout)
            if len(tries) == 1:
                return 124, b"", b"timed out"
        return 0, b"", b""

    prov.ssh_runner = staticmethod(slow_once)
    out = prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS})
    assert len(tries) == 2 and out["id"] in prov.cloud.vms  # one 240 s try ran out: tried again, not failed
    assert all(30 <= t <= 240 for t in tries)


def test_ready_check_timeout_past_ready_s_fails_and_deletes(prov):
    prov.config = {"ready_s": 1}

    def always_slow(argv, timeout, on_output=None, stdin=None, stdout_file=None):
        if "cloud-init status" in argv[-1]:
            __import__("time").sleep(1.1)  # past the deadline
            return 124, b"", b"timed out"
        return 0, b"", b""

    prov.ssh_runner = staticmethod(always_slow)
    with pytest.raises(ProviderError) as e:
        prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS})
    assert "exit 124" in str(e.value) and prov.cloud.vms == {}
