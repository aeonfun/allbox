"""Offline tests for the blacksmith provider: the blacksmith CLI is faked (git runs for real in temp dirs)."""

from __future__ import annotations

import io
import os
import re
import tarfile

import pytest

from allbox.contract import ProviderError
from allbox.providers import blacksmith as B

OPTS = {"repo": "someorg/somerepo", "workflow": "blacksmith-testbox.yml", "ref": "main"}
LABELS = {"allbox": "1", "allbox-owner": "0123456789abcdef", "allbox-ref": "fedcba9876543210"}


def _tgz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class FakeCli:
    """`blacksmith` for every call but `testbox run` (FakePopen below)."""

    def __init__(self):
        self.calls: list[tuple[list[str], str | None]] = []
        self.boxes: dict[str, str] = {}  # id -> status
        self.wf: dict[str, str] = {}  # id -> workflow it was warmed up from
        self.n = 0
        self.download_files = {"a.txt": b"hello", "sub/b.txt": b"deep"}

    def __call__(self, argv, cwd, timeout):
        assert argv[0] == "blacksmith" and argv[-2:] == ["--org", "someorg"]
        args = argv[1:-2]
        self.calls.append((args, cwd))
        if args[:2] == ["testbox", "warmup"]:
            assert cwd and os.path.isdir(os.path.join(cwd, ".git"))
            assert os.listdir(cwd) == [".git"]  # nothing of this machine is synced
            self.n += 1
            bid = f"tbx_fake{self.n}"
            self.boxes[bid] = "in_progress"
            self.wf[bid] = args[2]
            return 0, f"Dispatching workflow...\n{bid}\n", ""
        if args[:2] == ["testbox", "stop"]:
            bid = args[args.index("--id") + 1]
            if bid not in self.boxes:
                return 1, "", "Error: testbox not found"
            self.boxes[bid] = "completed"
            return 0, "stopped\n", ""
        if args[:2] == ["testbox", "status"]:
            bid = args[args.index("--id") + 1]
            if bid not in self.boxes:
                return 1, "", "Error: testbox not found"
            return 0, f"ID STATUS\n{bid} {self.boxes[bid]}\n", ""
        if args[:2] == ["testbox", "list"]:
            if not self.boxes:
                return 0, "No active testboxes (use --all to show all org testboxes)\n", ""
            rows = ["ID          STATUS       WORKFLOW               CREATED"]
            for bid, st in self.boxes.items():
                rows.append(f"{bid}  {st}  {self.wf.get(bid, 'blacksmith-testbox.yml')}  2026-12-09T10:00:00Z")
            rows.append("tbx_otherwf  in_progress  ci.yml  2026-12-09T10:00:00Z")
            return 0, "\n".join(rows) + "\n", ""
        if args[:2] == ["testbox", "download"]:
            local = args[-1]
            with open(local, "wb") as f:
                f.write(_tgz(self.download_files))
            return 0, "", ""
        return 2, "", f"fake: no route {args}"


class FakePopen:
    """`blacksmith testbox run`: records the script and sent files, answers like the CLI (noise, marker, output)."""

    runs: list[dict] = []
    answer = None  # fn(script) -> (exit, stdout, stderr)
    no_marker = False

    def __init__(self, argv, cwd=None, stdout=None, stderr=None, env=None):
        assert argv[1:3] == ["testbox", "run"] and env["BLACKSMITH_DISABLE_AUTO_UPDATE"] == "1"
        wrapper = argv[-1]
        mark = re.search(r"printf '\\n%s\\n' (\S+)", wrapper).group(1)
        files = {n: open(os.path.join(cwd, n), "rb").read() for n in os.listdir(cwd) if n != ".git"}
        script = next(v for k, v in files.items() if k.endswith(".sh")).decode()
        FakePopen.runs.append({"argv": argv, "files": files, "script": script, "wrapper": wrapper})
        code, out, err = (FakePopen.answer or (lambda s: (0, "ok\n", "")))(script)
        noise = "Syncing files... done in 0.4s\n"
        if FakePopen.no_marker:
            self.stdout, self.stderr = io.BytesIO(b""), io.BytesIO(b"ssh: connection closed\n")
            code = 255
        else:
            self.stdout = io.BytesIO(f"{noise}\n{mark}\n{out}".encode())
            self.stderr = io.BytesIO(f"{noise}\n{mark}\n{err}".encode())
        self.code = code

    def wait(self, timeout=None):
        return self.code

    def kill(self):
        pass


@pytest.fixture
def cli(monkeypatch):
    fake = FakeCli()
    FakePopen.runs, FakePopen.answer, FakePopen.no_marker = [], None, False
    monkeypatch.setattr(B.BlacksmithProvider, "runner", staticmethod(fake))
    monkeypatch.setattr(B.BlacksmithProvider, "popen", FakePopen)
    return fake


@pytest.fixture
def prov(cli):
    return B.BlacksmithProvider(config=dict(OPTS))


def test_create_warmup_setup_and_record(prov, cli):
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "network": "open", "life_s": 1500, "labels": LABELS})
    assert out == {"id": "tbx_fake1", "cpu": 2, "mem_gib": 7, "disk_gib": 74}
    (args, _cwd) = cli.calls[0]
    assert args[:3] == ["testbox", "warmup", "blacksmith-testbox.yml"]
    assert args[args.index("--ref") + 1] == "main" and args[args.index("--idle-timeout") + 1] == "25"
    assert "mkdir -p /work" in FakePopen.runs[0]["script"]
    assert prov.records()["tbx_fake1"]["labels"] == LABELS
    boxes = prov.call("list", {"labels": {"allbox-ref": LABELS["allbox-ref"]}})["boxes"]
    assert [b["id"] for b in boxes] == ["tbx_fake1"] and boxes[0]["labels"] == LABELS


def test_create_refusals(prov, cli):
    for req, kind in (
        ({"network": "none"}, "unsupported"),
        ({"network": "package"}, "unsupported"),
        ({"cpu": 4}, "size"),
        ({"mem_gib": 16}, "size"),
        ({"image": "ubuntu"}, "image"),
        ({"arch": "arm64"}, "unsupported"),
    ):
        with pytest.raises(ProviderError) as ei:
            prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS, **req})
        assert ei.value.kind == kind, req
    assert cli.calls == []
    with pytest.raises(ProviderError) as ei:
        B.BlacksmithProvider(config={}).call("create", {"cpu": 1, "mem_gib": 1})
    assert ei.value.kind == "bad_request" and "options.repo" in str(ei.value)


def test_size_and_arch_from_options(cli):
    p = B.BlacksmithProvider(config={**OPTS, "size": {"cpu": 4, "mem_gib": 16, "disk_gib": 100}, "arch": "arm64"})
    out = p.call("create", {"cpu": 4, "mem_gib": 8, "arch": "arm64", "labels": LABELS})
    assert out["cpu"] == 4 and out["mem_gib"] == 16 and out["disk_gib"] == 100


def test_failed_setup_stops_the_box(prov, cli):
    FakePopen.answer = lambda s: (1, "", "mkdir: denied")
    with pytest.raises(ProviderError):
        prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert cli.boxes["tbx_fake1"] == "completed" and prov.records() == {}


def test_exec_cuts_cli_noise_streams_and_passes_exit(prov, cli):
    bid = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    FakePopen.answer = lambda s: (7 if "exit 7" in s else 0, "hi\n", "warn\n")
    got = []
    out = prov.call(
        "exec",
        {"id": bid, "cmd": "echo hi; exit 7", "env": {"A": "b c"}, "timeout_s": 30},
        on_output=lambda k, d: got.append((k, d)),
    )
    assert out == {"exit": 7, "stdout": "hi\n", "stderr": "warn\n"}
    assert ("stdout", "hi\n") in got and not any("Syncing" in d for _, d in got)
    run = FakePopen.runs[-1]
    assert "cd /work" in run["script"] and "b c" not in run["script"]  # env value never in the script text
    assert "b c" not in " ".join(run["argv"])
    assert "timeout -k 10 30 bash" in run["wrapper"]
    (envf,) = [k for k in run["files"] if k.endswith(".env")]
    assert run["files"][envf] == b"export A='b c'\n"
    assert run["script"].startswith(f". ./{envf} || exit 125; rm -f ./{envf}; ")
    prov.call("exec", {"id": bid, "cmd": "true"})
    assert list(FakePopen.runs[-1]["files"]) == [next(k for k in FakePopen.runs[-1]["files"] if k.endswith(".sh"))]
    with pytest.raises(ProviderError) as ei:
        prov.call("exec", {"id": bid, "cmd": "true", "env": {"A;rm": "x"}})
    assert ei.value.kind == "bad_request"
    assert run["argv"][run["argv"].index("--id") + 1] == bid


def test_put_sends_one_tgz(prov, cli, tmp_path):
    bid = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    src = tmp_path / "in"
    (src / ".git").mkdir(parents=True)
    (src / "a.txt").write_text("x")
    (src / ".git" / "HEAD").write_text("ref")
    assert prov.call("put", {"id": bid, "local": str(src), "remote": "/work/in", "skip": [".git"]}) == {}
    run = FakePopen.runs[-1]
    (tgz,) = [k for k in run["files"] if k.endswith(".tgz")]
    with tarfile.open(fileobj=io.BytesIO(run["files"][tgz])) as t:
        assert t.getnames() == ["a.txt"]
    assert "/work/in" in run["script"] and "tar --no-same-owner -xzf" in run["script"]


def test_get_dir_round_trip(prov, cli, tmp_path):
    bid = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    FakePopen.answer = lambda s: (0, "DIR\n" if "tar -czf" in s else "", "")
    dst = tmp_path / "out"
    assert prov.call("get", {"id": bid, "remote": "/work/in", "local": str(dst)}) == {}
    assert (dst / "a.txt").read_bytes() == b"hello" and (dst / "sub" / "b.txt").read_bytes() == b"deep"
    assert "rm -f" in FakePopen.runs[-1]["script"]  # the box's tar.gz is removed after


def test_destroy_gone_is_success_and_foreign_ids_refused(prov, cli):
    bid = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    assert prov.call("destroy", {"id": bid}) == {}
    assert prov.call("destroy", {"id": "tbx_missing"}) == {}
    assert prov.records() == {}
    for bad in ("i-123", "tbx_a;rm -rf /", "../tbx_x"):
        for op in ("destroy", "exec"):
            with pytest.raises(ProviderError) as ei:
                prov.call(op, {"id": bad, "cmd": "true"})
            assert ei.value.kind == "bad_request"


def test_list_others_have_no_labels_and_other_workflows_hidden(prov, cli):
    cli.boxes["tbx_someoneelse"] = "in_progress"
    boxes = prov.call("list", {})["boxes"]
    assert boxes == [{"id": "tbx_someoneelse", "labels": {}, "created": "2026-12-09T10:00:00Z", "state": "in_progress"}]
    assert prov.call("list", {"labels": {"allbox-ref": "x"}})["boxes"] == []
    cli.boxes.clear()
    assert prov.call("list", {})["boxes"] == []


def test_run_without_marker_maps_to_gone(prov, cli):
    bid = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    cli.boxes[bid] = "completed"
    FakePopen.no_marker = True
    with pytest.raises(ProviderError) as ei:
        prov.call("exec", {"id": bid, "cmd": "true"})
    assert ei.value.kind == "gone"


def test_auth_error_kind(prov, cli):
    prov.runner = lambda argv, cwd, timeout: (1, "", "Error: not authenticated. Run blacksmith auth login")
    with pytest.raises(ProviderError) as ei:
        prov.call("list", {})
    assert ei.value.kind == "auth"


def test_get_missing_path_is_bad_request_and_tar_failure_is_transfer(prov, cli, tmp_path):
    bid = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    FakePopen.answer = lambda s: (B.NO_PATH, "", "")
    with pytest.raises(ProviderError) as ei:
        prov.call("get", {"id": bid, "remote": "/work/nope", "local": str(tmp_path / "o")})
    assert ei.value.kind == "bad_request" and "test -e /work/nope || exit 3" in FakePopen.runs[-1]["script"]
    FakePopen.answer = lambda s: (2, "", "tar: write error")
    with pytest.raises(ProviderError) as ei:
        prov.call("get", {"id": bid, "remote": "/work/x", "local": str(tmp_path / "o")})
    assert ei.value.kind == "transfer"


def test_ttl_is_the_reapers_and_idle_timeout_never_past_it(prov, cli):
    assert prov.capabilities().native_ttl is False
    for life, idle in ((1500, "25"), (1559, "25"), (90, "1"), (30, "1")):
        prov.call("create", {"cpu": 1, "mem_gib": 1, "life_s": life, "labels": LABELS})
        args = [a for a, _ in cli.calls if a[:2] == ["testbox", "warmup"]][-1]
        assert args[args.index("--idle-timeout") + 1] == idle, life
    bid = prov.call("create", {"cpu": 1, "mem_gib": 1, "life_s": 600, "labels": LABELS})["id"]
    assert prov.call("destroy", {"id": bid}) == {} and cli.boxes[bid] == "completed"


def test_caps_follow_options_size_and_arch_price(cli):
    assert B.BlacksmithProvider(config=dict(OPTS)).capabilities().max_cpu == 2
    p = B.BlacksmithProvider(config={**OPTS, "size": {"cpu": 16, "mem_gib": 64, "disk_gib": 200}})
    c = p.capabilities()
    assert (c.max_cpu, c.max_mem_gib, c.max_disk_gib, c.price.vcpu_hour) == (16, 64, 200, 0.12)
    assert c.arch == ["x64"]
    a = B.BlacksmithProvider(config={**OPTS, "arch": "arm64"}).capabilities()
    assert a.arch == ["arm64"] and a.price.vcpu_hour == 0.075 and a.max_cpu == 2
    with pytest.raises(ProviderError) as ei:
        B.BlacksmithProvider(config={**OPTS, "arch": "riscv"}).capabilities()
    assert ei.value.kind == "bad_request"


def test_failed_cleanup_keeps_box_id(prov, cli):
    FakePopen.answer = lambda s: (1, "", "mkdir: denied")
    real = cli.__call__

    def stop_fails(argv, cwd, timeout):
        if argv[1:3] == ["testbox", "stop"]:
            return 1, "", "Error: 503 service unavailable"
        return real(argv, cwd, timeout)

    prov.runner = stop_fails
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert ei.value.box_id == "tbx_fake1" and "cleanup of box tbx_fake1 failed" in str(ei.value)
    assert "tbx_fake1" in prov.records()  # kept, so ls and reap still find it


def test_lock_lives_in_state_dir_and_refuses_links(prov, cli, tmp_path):
    bid = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    d = B.R.state("blacksmith") / "locks"
    assert (d / f"{bid}.lock").exists() and oct(d.stat().st_mode & 0o777) == "0o700"
    (d / "tbx_linked.lock").symlink_to(tmp_path / "victim")
    with pytest.raises(OSError):
        prov.lock_file("tbx_linked")
    assert not (tmp_path / "victim").exists()


def test_get_file_is_one_download_no_box_shell(prov, cli, tmp_path):
    bid = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    runs = len(FakePopen.runs)
    real = cli.__call__

    def dl(argv, cwd, timeout):
        args = argv[1:-2]
        if args[:2] == ["testbox", "download"]:
            cli.calls.append((args, cwd))
            if args[-2] == "/work/dir":
                os.mkdir(args[-1])
            else:
                with open(args[-1], "wb") as f:
                    f.write(b"raw bytes")
            return 0, "", ""
        return real(argv, cwd, timeout)

    prov.runner = dl
    dst = tmp_path / "deep" / "out.bin"
    assert prov.call("get", {"id": bid, "remote": "/work/./a.bin", "local": str(dst), "file": True}) == {}
    assert dst.read_bytes() == b"raw bytes" and len(FakePopen.runs) == runs  # no testbox run, no tar
    assert cli.calls[-1][0][-2] == "/work/a.bin"
    with pytest.raises(ProviderError) as ei:
        prov.call("get", {"id": bid, "remote": "/work/dir", "local": str(tmp_path / "d"), "file": True})
    assert ei.value.kind == "bad_request" and not (tmp_path / "d").exists()


def test_list_snapshots_is_empty_and_prebuilt_is_plain_base(prov, cli):
    assert prov.call("list", {"snapshots": True, "labels": LABELS}) == {"snapshots": []}
    assert cli.calls == []
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "prebuilt": "lean-janus", "labels": LABELS})
    assert out["id"] == "tbx_fake1"
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"cpu": 1, "mem_gib": 1, "from": "snap-1", "labels": LABELS})
    assert ei.value.kind == "image"


def _warmups(cli):
    return [a for a, _ in cli.calls if a[:2] == ["testbox", "warmup"]]


def test_max_label_picks_the_smallest_runner_that_fits(cli):
    p = B.BlacksmithProvider(config={**OPTS, "max_label": "blacksmith-16vcpu-ubuntu-2404"})
    c = p.capabilities()
    assert (c.max_cpu, c.max_mem_gib, c.max_disk_gib, c.arch) == (16, 59, 698, ["x64"])
    small = p.call("create", {"labels": LABELS})
    assert small["cpu"] == 2 and small["runner"] == "blacksmith-2vcpu-ubuntu-2404"
    mid = p.call("create", {"cpu": 3, "mem_gib": 8, "labels": LABELS})
    assert (mid["cpu"], mid["mem_gib"], mid["runner"]) == (4, 14, "blacksmith-4vcpu-ubuntu-2404")
    ram = p.call("create", {"cpu": 2, "mem_gib": 40, "labels": LABELS})  # RAM alone moves it up
    assert ram["runner"] == "blacksmith-16vcpu-ubuntu-2404"
    assert [a[2] for a in _warmups(cli)] == [
        "blacksmith-testbox-2vcpu.yml",
        "blacksmith-testbox-4vcpu.yml",
        "blacksmith-testbox-16vcpu.yml",
    ]
    assert p.records()[ram["id"]]["runner"] == "blacksmith-16vcpu-ubuntu-2404"
    with pytest.raises(ProviderError) as e:
        p.call("create", {"cpu": 32, "labels": LABELS})
    assert e.value.kind == "size" and "blacksmith-16vcpu-ubuntu-2404" in str(e.value)
    assert len(_warmups(cli)) == 3  # nothing dispatched for a refused size
    # list shows the boxes of every label's workflow, still not other workflows
    assert {b["id"] for b in p.call("list", {})["boxes"]} == {small["id"], mid["id"], ram["id"]}


def test_workflows_map_limits_labels_and_names_files(cli):
    wfs = {"blacksmith-2vcpu-ubuntu-2404": "blacksmith-testbox.yml", "blacksmith-16vcpu-ubuntu-2404": "big.yml"}
    p = B.BlacksmithProvider(config={**OPTS, "workflows": wfs})
    assert p.capabilities().max_cpu == 16
    out = p.call("create", {"cpu": 4, "labels": LABELS})  # no 4 or 8 vCPU workflow: the 16 one
    assert out["runner"] == "blacksmith-16vcpu-ubuntu-2404" and _warmups(cli)[-1][2] == "big.yml"
    p.call("create", {"labels": LABELS})
    assert _warmups(cli)[-1][2] == "blacksmith-testbox.yml"
    # max_label caps a workflows map
    q = B.BlacksmithProvider(config={**OPTS, "workflows": wfs, "max_label": "blacksmith-8vcpu-ubuntu-2404"})
    assert q.capabilities().max_cpu == 2


def test_max_label_arm64(cli):
    p = B.BlacksmithProvider(config={**OPTS, "max_label": "blacksmith-32vcpu-ubuntu-2404-arm"})
    c = p.capabilities()
    assert (c.max_cpu, c.max_mem_gib, c.arch, c.price.vcpu_hour) == (32, 89, ["arm64"], 0.075)
    out = p.call("create", {"cpu": 8, "labels": LABELS})
    assert out["runner"] == "blacksmith-8vcpu-ubuntu-2404-arm"
    assert _warmups(cli)[-1][2] == "blacksmith-testbox-8vcpu-arm.yml"
    with pytest.raises(ProviderError) as e:
        p.call("create", {"arch": "x64", "labels": LABELS})
    assert e.value.kind == "unsupported"


def test_bad_labels_refused(cli):
    for cfg in (
        {"max_label": "ubuntu-latest"},
        {"max_label": "blacksmith-6vcpu-macos-15"},
        {"workflows": {"blacksmith-2vcpu-ubuntu-2404": "a.yml", "blacksmith-4vcpu-ubuntu-2404-arm": "b.yml"}},
        {"max_label": "blacksmith-8vcpu-ubuntu-2404", "arch": "arm64"},
    ):
        with pytest.raises(ProviderError) as e:
            B.BlacksmithProvider(config={**OPTS, **cfg}).capabilities()
        assert e.value.kind == "bad_request", cfg


def test_one_label_mode_unchanged(prov, cli):
    out = prov.call("create", {"labels": LABELS})
    assert "runner" not in out and _warmups(cli)[-1][2] == "blacksmith-testbox.yml"
    assert prov.capabilities() is B.BlacksmithProvider.CAPS
