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
                rows.append(f"{bid}  {st}  blacksmith-testbox.yml  2026-12-09T10:00:00Z")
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
    assert "cd /work" in run["script"] and "export A='b c'" in run["script"]
    assert "timeout -k 10 30 bash" in run["wrapper"]
    assert list(run["files"]) == [next(k for k in run["files"] if k.endswith(".sh"))]  # only the script sent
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
