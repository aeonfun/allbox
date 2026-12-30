"""quietrobot provider with a fake `quietrobot_sandboxes` SDK: request shapes, network modes, cleanup, error kinds."""

from __future__ import annotations

import types

import pytest

from allbox import keys
from allbox.contract import CAP, ProviderError
from allbox.providers import quietrobot as mod
from allbox.registry import Registry

KEY = "qr_live_" + "a1b2c3d4e5f6a7b8c9d0"
REF = {"allbox": "1", "allbox-ref": "ref1"}


class ApiError(Exception):
    def __init__(self, status, code, message=""):
        super().__init__(message or code)
        self.status, self.code = status, code


class Account:
    """What the API keeps, and the answers a test wants from commands and creates."""

    def __init__(self):
        self.boxes: dict[str, dict] = {}
        self.by_key: dict[str, str] = {}
        self.files: dict[str, bytes] = {}
        self.creates: list[dict] = []
        self.spawns: list[tuple[str, str, dict]] = []
        self.create_errors: list[BaseException] = []  # raised in turn, after the box was made when it is LostAnswer
        self.destroy_error: BaseException | None = None
        self.answer = lambda cmd: {"chunks": [("hi\n", "")], "exit": 0}
        self.sticky_egress = None  # an API that says yes and keeps the old mode


class LostAnswer(ConnectionResetError):
    pass


def make_sdk(acc: Account):
    def need(sid):
        if sid not in acc.boxes:
            raise ApiError(404, "not_found", "Sandbox not found")
        return acc.boxes[sid]

    class Process:
        def __init__(self, answer):
            self.id, self.answer, self.missed = "exe_1", answer, answer.get("missed", 0)
            self.execution = answer.get("execution") or {"status": "running"}
            self.chunks, self.done, self.exit_code = list(answer.get("chunks") or []), False, None

        def read(self):
            for e in self.answer.pop("read_errors", []):
                raise e
            out, err = self.chunks.pop(0) if self.chunks else ("", "")
            if not self.chunks:
                self.done, self.exit_code = True, self.answer.get("exit")
            return {"stdout": out, "stderr": err}

    class Sandbox:
        def __init__(self, client, info):
            self.client, self.info, self.id = client, info, info["id"]
            self.files = types.SimpleNamespace(write=self.write, read=self.read)
            self.ports = types.SimpleNamespace(expose=self.expose)

        def spawn(self, cmd, **kw):
            if need(self.id)["status"] == "stopped":
                raise ApiError(409, "not_running", "Sandbox is stopped")
            acc.spawns.append((self.id, cmd, kw))
            acc.last = acc.answer(cmd)
            return Process(acc.last)

        def write(self, path, data):
            acc.files[path] = data

        def read(self, path):
            if path not in acc.files:
                raise ApiError(404, "file_error", "no such file or directory")
            return acc.files[path]

        def expose(self, port, access):
            url = f"https://box-{port}.example"
            return {"url": url, "token": "tok-secret" if access == "private" else None}

        def destroy(self):
            if acc.destroy_error:
                raise acc.destroy_error
            need(self.id)["status"] = "stopped"

        def set_timeout(self, s):
            need(self.id)["timeout"] = s

        def set_egress(self, mode, allow=None):
            if not acc.sticky_egress:
                need(self.id)["egress"].update({"mode": mode, **({"allow": allow} if allow is not None else {})})

        def refresh(self):
            return need(self.id)

    class Sandboxes:
        def __init__(self, api_key, base_url=None):
            assert api_key == KEY
            self.base_url = base_url

        def create(self, **kw):
            acc.creates.append(kw)
            err = acc.create_errors.pop(0) if acc.create_errors else None
            if err is not None and not isinstance(err, LostAnswer):
                raise err
            key = kw["idempotency_key"]
            if key not in acc.by_key:
                sid = acc.by_key[key] = f"sbx_{len(acc.boxes) + 1}"
                acc.boxes[sid] = {
                    "id": sid,
                    "status": "running",
                    "cpus": kw["cpus"],
                    "memoryMb": kw["memory_mb"],
                    "diskGb": kw["disk_gb"],
                    "metadata": kw["metadata"],
                    "createdAt": "2026-01-01T00:00:00Z",
                    "egress": {"allow": [], **kw["egress"], **({"mode": "open"} if acc.sticky_egress else {})},
                }
            if err is not None:
                raise err
            return Sandbox(self, acc.boxes[acc.by_key[key]])

        def list(self, status=None, *, metadata=None, limit=None):
            assert limit == 500
            return [b for b in acc.boxes.values() if b["status"] in status]  # no label filter: ours must do it

        def execution(self, _id):
            return acc.last.get("record") or {"status": "completed", "exitCode": acc.last.get("exit")}

    return types.SimpleNamespace(Sandboxes=Sandboxes, Sandbox=Sandbox)


@pytest.fixture
def acc(monkeypatch):
    a = Account()
    sdk = make_sdk(a)
    monkeypatch.setattr(mod, "_sdk", lambda: sdk)
    monkeypatch.setattr(mod.QuietRobotProvider, "sleep", staticmethod(lambda s: None))
    keys.remember(KEY)
    return a


def prov(**cfg):
    return mod.QuietRobotProvider(secret=KEY, config=cfg)


def create(p, **req):
    return p.call("create", {"cpu": 1, "mem_gib": 1, "network": "open", "life_s": 900, "labels": dict(REF), **req})


def fails(p, op, req):
    with pytest.raises(ProviderError) as e:
        p.call(op, req)
    return e.value


# ---------------------------------------------------------------- create


def test_create_is_ephemeral_with_ttl_labels_and_work(acc):
    out = create(prov())
    assert out == {"id": "sbx_1", "cpu": 1, "mem_gib": 2, "disk_gib": 8}
    c = acc.creates[0]
    assert c["ephemeral"] is True and c["timeout_sec"] == 900 and c["metadata"] == REF
    assert c["template"] == "base" and c["cpu_class"] == "eco" and c["idempotency_key"] == "allbox-ref1"
    assert "mkdir -p /work" in acc.spawns[0][1]


def test_ttl_floor_and_keep(acc):
    p = prov()
    create(p, life_s=3)
    create(p, life_s=0, labels={"allbox-ref": "ref2"})
    assert [c["timeout_sec"] for c in acc.creates] == [10, 0]


@pytest.mark.parametrize(
    "cls,ask,want",
    [
        ("eco", (1, 1, 0), (1, 2, 8)),
        ("eco", (1, 3, 9), (2, 4, 16)),
        ("eco", (0.5, 16, 32), (8, 16, 32)),
        ("performance", (1, 4, 8), (1, 4, 8)),
        ("performance", (3, 9, 17), (4, 16, 32)),
    ],
)
def test_size_is_rounded_up_to_one_we_sell(cls, ask, want):
    assert prov(cpu_class=cls).pick_size(dict(zip(("cpu", "mem_gib", "disk_gib"), ask, strict=True))) == want


@pytest.mark.parametrize("ask", [{"cpu": 9}, {"mem_gib": 17}, {"disk_gib": 33}])
def test_too_big_is_kind_size_and_makes_nothing(acc, ask):
    with pytest.raises(ProviderError) as e:
        create(prov(), **ask)
    assert e.value.kind == "size" and not acc.creates


def test_network_modes_at_create(acc):
    p = prov()
    for i, mode in enumerate(("none", "package", "open")):
        create(p, network=mode, hosts=["example.org"] if mode == "package" else [], labels={"allbox-ref": f"r{i}"})
    none, package, open_ = (c["egress"] for c in acc.creates)
    assert none == {"mode": "deny"} and open_ == {"mode": "open"}
    assert package["mode"] == "allowlist" and {"pypi.org", "example.org"} <= set(package["allow"])


def test_create_deletes_a_box_whose_network_is_not_the_one_asked(acc):
    acc.sticky_egress = True
    with pytest.raises(ProviderError, match="asked for egress deny, the box has open"):
        create(prov(), network="none")
    assert acc.boxes["sbx_1"]["status"] == "stopped"


def test_failed_setup_deletes_the_box(acc):
    acc.answer = lambda cmd: {"chunks": [("", "no sudo")], "exit": 1}
    with pytest.raises(ProviderError, match="mkdir /work failed: no sudo"):
        create(prov())
    assert acc.boxes["sbx_1"]["status"] == "stopped"


def test_failed_cleanup_names_the_box(acc):
    acc.answer = lambda cmd: {"exit": 1}
    acc.destroy_error = ApiError(403, "insufficient_scope", "read-only key")
    with pytest.raises(ProviderError) as e:
        create(prov())
    assert e.value.box_id == "sbx_1"


def test_lost_answer_is_sent_again_and_makes_one_box(acc):
    acc.create_errors = [LostAnswer("reset"), ApiError(409, "idempotency_in_progress")]
    assert create(prov())["id"] == "sbx_1"
    assert len(acc.boxes) == 1 and len({c["idempotency_key"] for c in acc.creates}) == 1 and len(acc.creates) == 3


def test_box_of_a_create_that_never_answered_is_deleted(acc):
    acc.create_errors = [LostAnswer("reset") for _ in range(4)]
    with pytest.raises(ProviderError) as e:
        create(prov())
    assert e.value.kind == "outage" and acc.boxes["sbx_1"]["status"] == "stopped"


def test_image_is_a_template_and_from_is_refused(acc):
    create(prov(), image="docker")
    assert acc.creates[0]["template"] == "docker"
    with pytest.raises(ProviderError) as e:
        create(prov(), **{"from": "snap_1"})
    assert e.value.kind == "unsupported" and len(acc.creates) == 1


# ---------------------------------------------------------------- exec


def test_exec_streams_and_passes_env_beside_the_command(acc):
    p, seen = prov(), []
    sid = create(p)["id"]
    acc.answer = lambda cmd: {"chunks": [("a\n", ""), ("", "e\n"), ("b\n", "")], "exit": 7}
    req = {"id": sid, "cmd": "make", "cwd": "/work", "env": {"K": "v"}, "timeout_s": 5}
    r = p.call("exec", req, on_output=lambda s, d: seen.append((s, d)))
    assert r == {"exit": 7, "stdout": "a\nb\n", "stderr": "e\n"}
    assert seen == [("stdout", "a\n"), ("stderr", "e\n"), ("stdout", "b\n")]
    _, cmd, kw = acc.spawns[-1]
    assert cmd == "make" and kw["env"] == {"K": "v"} and kw["cwd"] == "/work" and kw["timeout_ms"] == 5000


def test_exec_timeout_is_124_and_a_real_137_is_kept(acc):
    p = prov()
    sid = create(p)["id"]
    acc.answer = lambda cmd: {"exit": 137, "record": {"status": "completed", "timedOut": True, "exitCode": 137}}
    r = p.call("exec", {"id": sid, "cmd": "sleep 9", "timeout_s": 2})
    assert r["exit"] == 124 and "timed out after 2s" in r["stderr"]
    acc.answer = lambda cmd: {"exit": 137, "record": {"status": "completed", "timedOut": False, "exitCode": 137}}
    assert p.call("exec", {"id": sid, "cmd": "x", "timeout_s": 2})["exit"] == 137


def test_exec_keeps_the_tail_and_says_what_was_dropped(acc):
    p = prov()
    sid = create(p)["id"]
    acc.answer = lambda cmd: {"chunks": [("a" * CAP, ""), ("END", "")], "exit": 0, "missed": 12}
    r = p.call("exec", {"id": sid, "cmd": "x"})
    assert len(r["stdout"]) == CAP and r["stdout"].endswith("aEND") and "12 bytes" in r["stderr"]


def test_a_lost_read_is_sent_again_but_the_command_is_not(acc):
    p = prov()
    sid = create(p)["id"]
    acc.answer = lambda cmd: {"chunks": [("ok", "")], "exit": 0, "read_errors": [ConnectionResetError("reset")]}
    n = len(acc.spawns)
    assert p.call("exec", {"id": sid, "cmd": "x"})["stdout"] == "ok" and len(acc.spawns) == n + 1


def test_exec_held_by_an_approval_rule_is_an_error_at_once(acc):
    p = prov()
    sid = create(p)["id"]
    acc.answer = lambda cmd: {"execution": {"status": "pending_approval", "approval": {"reason": "sudo"}}}
    e = fails(p, "exec", {"id": sid, "cmd": "sudo ls"})
    assert e.kind == "other" and "holds the command (sudo)" in str(e)
    assert acc.spawns[-1][2]["wait_for_approval"] is False


def test_exec_on_a_stopped_or_unknown_box_is_gone(acc):
    p = prov()
    sid = create(p)["id"]
    p.call("destroy", {"id": sid})
    assert fails(p, "exec", {"id": sid, "cmd": "true"}).kind == "gone"
    assert fails(p, "exec", {"id": "sbx_nope", "cmd": "true"}).kind == "gone"
    assert fails(p, "exec", {"id": sid, "cmd": "true", "env": {"a b": "1"}}).kind == "bad_request"


# ---------------------------------------------------------------- files


def test_put_and_get(acc, tmp_path):
    p = prov()
    sid = create(p)["id"]
    (tmp_path / "a.txt").write_text("hello")
    p.call("put", {"id": sid, "local": str(tmp_path / "a.txt"), "remote": "/work/a.txt"})
    (tgz,) = acc.files
    assert tgz.startswith("/tmp/allbox-") and tgz in acc.spawns[-1][1]

    def tar(cmd):  # the box's tar: the archive that was put, at the path get asked for
        if "tar -czf" in cmd:
            acc.files[cmd.split("tar -czf ")[1].split()[0]] = acc.files[tgz]
        return {"chunks": [("FILE\n", "")], "exit": 0}

    acc.answer = tar
    p.call("get", {"id": sid, "remote": "/work/a.txt", "local": str(tmp_path / "b.txt")})
    assert (tmp_path / "b.txt").read_text() == "hello"
    acc.files["/work/one"] = b"1"
    p.call("get", {"id": sid, "remote": "/work/one", "local": str(tmp_path / "one"), "file": True})
    assert (tmp_path / "one").read_bytes() == b"1"


def test_missing_paths_and_failed_transfers(acc, tmp_path, monkeypatch):
    p = prov()
    sid = create(p)["id"]
    to = str(tmp_path / "x")
    assert fails(p, "get", {"id": sid, "remote": "/nope", "local": to, "file": True}).kind == "bad_request"
    acc.answer = lambda cmd: {"exit": 3}
    assert fails(p, "get", {"id": sid, "remote": "/nope", "local": to}).kind == "bad_request"
    acc.answer = lambda cmd: {"exit": 1}
    (tmp_path / "f").write_text("x")
    put = {"id": sid, "local": str(tmp_path / "f"), "remote": "/work/f"}
    assert fails(p, "put", put).kind == "transfer"

    def reset(self, path, data):
        raise ConnectionResetError("reset")

    monkeypatch.setattr(mod._sdk().Sandbox, "write", reset)
    assert fails(p, "put", put).kind == "transfer"


# ---------------------------------------------------------------- destroy, list, extend, network, url


def test_destroy_of_a_gone_box_is_success(acc):
    p = prov()
    sid = create(p)["id"]
    assert p.call("destroy", {"id": sid}) == {} == p.call("destroy", {"id": sid})
    assert p.call("destroy", {"id": "sbx_nope"}) == {}
    acc.destroy_error = ApiError(401, "unauthorized")
    assert fails(p, "destroy", {"id": sid}).kind == "auth"


def test_list_filters_on_labels_and_leaves_out_stopped(acc):
    p = prov()
    a = create(p, labels={"allbox-ref": "a"})["id"]
    b = create(p, labels={"allbox-ref": "b"})["id"]
    c = create(p, labels={"allbox-ref": "c"})["id"]
    p.call("destroy", {"id": c})
    assert [x["id"] for x in p.call("list", {"labels": {"allbox-ref": "a"}})["boxes"]] == [a]
    rows = p.call("list", {"labels": {}})["boxes"]
    assert [x["id"] for x in rows] == [a, b]
    assert rows[0] == {
        "id": a,
        "labels": {"allbox-ref": "a"},
        "created": "2026-01-01T00:00:00Z",
        "state": "running",
    }


def test_extend(acc):
    p = prov()
    sid = create(p)["id"]
    p.call("extend", {"id": sid, "life_s": 1200})
    assert acc.boxes[sid]["timeout"] == 1200
    p.call("extend", {"id": sid, "life_s": 0})
    assert acc.boxes[sid]["timeout"] == 0


def test_network_is_read_back(acc):
    p = prov()
    sid = create(p)["id"]
    p.call("network", {"id": sid, "network": "package", "hosts": ["example.org"]})
    assert acc.boxes[sid]["egress"]["mode"] == "allowlist" and "example.org" in acc.boxes[sid]["egress"]["allow"]
    p.call("network", {"id": sid, "network": "none", "hosts": []})
    assert acc.boxes[sid]["egress"]["mode"] == "deny"
    acc.sticky_egress = True
    assert "asked for egress open, the box has deny" in str(fails(p, "network", {"id": sid, "network": "open"}))


def test_url_is_private_unless_asked(acc):
    p = prov()
    sid = create(p)["id"]
    assert p.call("url", {"id": sid, "port": 80}) == {"url": "https://box-80.example/?qr_token=tok-secret"}
    assert prov(url_access="public").call("url", {"id": sid, "port": 80}) == {"url": "https://box-80.example"}
    assert fails(prov(url_access="x"), "url", {"id": sid, "port": 80}).kind == "bad_request"


# ---------------------------------------------------------------- errors, capabilities


@pytest.mark.parametrize(
    "status,code,message,kind",
    [
        (400, "size_not_offered", "", "size"),
        (400, "invalid_request", "Unknown template. Use one of: base", "image"),
        (400, "invalid_request", "", "bad_request"),
        (401, "unauthorized", "", "auth"),
        (402, "no_credit", "", "credit"),
        (403, "plan_limit", "", "quota"),
        (403, "insufficient_scope", "", "auth"),
        (404, "not_found", "", "image"),  # on a create, only its template can be missing
        (429, "limit_reached", "", "quota"),
        (429, "rate_limited", "", "rate"),
        (503, "no_capacity", "", "outage"),
    ],
)
def test_error_kinds_of_a_create(acc, status, code, message, kind):
    acc.create_errors = [ApiError(status, code, message)]
    with pytest.raises(ProviderError) as e:
        create(prov())
    assert e.value.kind == kind and len(acc.creates) == 1


def test_errors_never_show_the_key(acc):
    acc.create_errors = [ApiError(401, "unauthorized", f"bad key {KEY}")]
    with pytest.raises(ProviderError) as e:
        create(prov())
    assert KEY not in str(e.value)


def test_capabilities_and_price_by_class():
    reg = Registry(cfg={"providers": {"quietrobot": {"options": {"cpu_class": "performance"}}}}, scan_path=False)
    assert reg.capabilities("quietrobot").price.vcpu_hour == 0.05
    caps = prov().capabilities()
    assert caps.price.rate(2, 4, 8) == pytest.approx(0.09)
    assert caps.network == ["none", "package", "open"] and caps.set_network and not caps.native_ttl
    assert all(hasattr(mod.QuietRobotProvider, "op_" + op) for op in caps.ops)
    assert prov(cpu_class="nope").capabilities().price == mod.PRICES["eco"]  # `allbox providers` still answers
    assert fails(prov(cpu_class="nope"), "create", {}).kind == "bad_request"
