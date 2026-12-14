"""Background jobs (allbox/jobs.py) on the local provider: real detached processes, built on exec only."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import time
from contextlib import redirect_stdout

import pytest

from allbox import cli, jobs
from allbox.contract import ProviderError
from allbox.core import Client
from allbox.guard import Refused
from allbox.mcp import Tools
from allbox.registry import Registry


@pytest.fixture
def local():
    return Client(registry=Registry(cfg={}, scan_path=False))


@pytest.fixture
def box(local):
    b = local.create(provider="local", ttl_min=10)
    yield b["id"]
    local.rm([b["id"]])


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _until(fn, timeout=10.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    return fn()


def run_cli(argv, client):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.run(argv, client=client)
    return code, buf.getvalue()


def test_start_outlives_the_call_and_logs(local, box):
    j = local.start_job(box, "echo one; sleep 1; echo two > /work/marker; echo two", name="slow")
    assert j["state"] == "running" and jobs.JOB_ID.match(j["job"]) and j["started"]
    assert local.exec(box, "test -f /work/marker")["exit"] == 1  # start returned before the job finished
    done = local.wait_job(box, "slow", timeout_s=20)
    assert done["state"] == "exited" and done["exit"] == 0 and not done["timed_out"]
    assert local.exec(box, "cat /work/marker")["stdout"] == "two\n"
    lg = local.job_logs(box, j["job"])
    assert lg["data"] == "one\ntwo\n" and lg["offset"] == lg["size"] == 8 and lg["state"] == "exited"
    assert local.job_logs(box, j["job"], offset=4)["data"] == "two\n"
    assert local.job_logs(box, j["job"], tail=1)["data"] == "two\n"
    rows = local.jobs(box)["jobs"]
    assert [r["job"] for r in rows] == [j["job"]] and rows[0]["name"] == "slow"


def test_stdin_write_close_and_exit_code(local, box):
    j = local.start_job(box, "read a; echo got $a; cat; echo err >&2; exit 7")
    assert local.write_job_stdin(box, j["job"], "hello\n")["bytes"] == 6
    local.write_job_stdin(box, j["job"], "rest 'quoted' $HOME %s\n")
    assert local.job_status(box, j["job"])["state"] == "running"  # stdin still open
    local.close_job_stdin(box, j["job"])
    done = local.wait_job(box, j["job"], timeout_s=10)
    assert done["exit"] == 7
    assert local.job_logs(box, j["job"])["data"] == "got hello\nrest 'quoted' $HOME %s\n"
    assert local.job_logs(box, j["job"], stderr=True)["data"] == "err\n"
    with pytest.raises(ProviderError, match="ended"):
        local.write_job_stdin(box, j["job"], "late\n")


def test_kill_takes_the_whole_group(local, box):
    j = local.start_job(box, "sleep 60 & echo $! > /work/child; wait")
    child = int(_until(lambda: local.exec(box, "cat /work/child 2>/dev/null")["stdout"].strip()))
    assert _alive(child)
    out = local.kill_job(box, j["job"])
    assert out["sent"] and out["signal_sent"] == "TERM"
    row = _until(lambda: (r := local.job_status(box, j["job"]))["state"] != "running" and r)
    assert row["state"] in ("exited", "killed")
    assert _until(lambda: not _alive(child)), "background child of the job survived the group kill"
    assert jobs.exit_code(row) in (143, 128 + 15)
    assert not local.kill_job(box, j["job"], signal="KILL")["sent"]  # already done
    with pytest.raises(ProviderError, match="bad signal"):
        local.kill_job(box, j["job"], signal="TERM; rm -rf /")


def test_wait_timeout_and_env_cwd(local, box):
    local.exec(box, "mkdir -p /work/sub")
    j = local.start_job(box, 'pwd; echo "$MYVAR"; sleep 30', cwd="/work/sub", env={"MYVAR": "a b'c"})
    w = local.wait_job(box, j["job"], timeout_s=0.5)
    assert w["timed_out"] and w["state"] == "running" and jobs.exit_code(w) == 124
    lg = _until(lambda: (x := local.job_logs(box, j["job"]))["size"] > 0 and "a b'c" in x["data"] and x)
    assert "/work/sub" in lg["data"]
    local.kill_job(box, j["job"], signal="KILL")
    row = _until(lambda: (r := local.job_status(box, j["job"]))["state"] != "running" and r)
    assert row["state"] in ("killed", "exited")


def test_follow_reads_until_the_end(local, box):
    j = local.start_job(box, "for i in 1 2 3; do echo line$i; sleep 0.3; done; exit 2")
    chunks = list(jobs.follow(local, box, j["job"], interval_s=0.1))
    assert "".join(c["data"] for c in chunks) == "line1\nline2\nline3\n"
    assert chunks[-1]["state"] == "exited" and chunks[-1]["exit"] == 2


def test_bad_names_and_unknown_jobs(local, box):
    with pytest.raises(ProviderError, match="job name"):
        local.start_job(box, "true", name="bad name;")
    with pytest.raises(ProviderError, match="no job named"):
        local.job_status(box, "nosuch")
    with pytest.raises(ProviderError, match="no job"):
        local.job_logs(box, "j0123456789")
    with pytest.raises(ProviderError, match="needs a command"):
        local.start_job(box, "  ")


def test_foreign_box_refused(local):
    with pytest.raises(Refused):
        local.start_job("someone-elses-box", "true")
    with pytest.raises(Refused):
        local.jobs("someone-elses-box")


def test_cli_start_wait_logs_kill(local, box):
    code, out = run_cli(["start", box, "--name", "c1", "--", "sh", "-c", "echo hi there; exit 5"], local)
    assert code == 0 and jobs.JOB_ID.match(out.strip())
    code, out = run_cli(["wait", box, "c1", "--timeout", "20"], local)
    assert code == 5
    code, out = run_cli(["logs", box, "c1"], local)
    assert code == 0 and out == "hi there\n"
    code, out = run_cli(["logs", box, "c1", "--follow", "--json"], local)
    assert json.loads(out.splitlines()[-1])["exit"] == 5
    code, out = run_cli(["jobs", box, "--json"], local)
    assert json.loads(out)["jobs"][0]["name"] == "c1"
    code, out = run_cli(["start", box, "--json", "--", "sleep 30"], local)
    jid = json.loads(out)["job"]
    assert run_cli(["wait", box, jid, "--timeout", "0.3"], local)[0] == 124
    code, out = run_cli(["kill", box, jid, "-s", "KILL"], local)
    assert code == 0 and "sent KILL" in out
    _until(lambda: local.job_status(box, jid)["state"] != "running")
    with pytest.raises(ProviderError, match="ended"):  # the job is gone
        run_cli(["write", box, jid, "x"], local)


def test_cli_follow_ctrl_c(local, box, monkeypatch):
    def boom(*a, **k):
        raise KeyboardInterrupt
        yield  # pragma: no cover

    monkeypatch.setattr(jobs, "follow", boom)
    assert run_cli(["logs", box, "j0123456789", "-f"], local)[0] == 130


def test_mcp_tools(local, box):
    t = Tools(local)
    j = t.start_job(box, "cat; echo done", name="m1")
    t.write_job_stdin(box, "m1", "abc\n", close=True)
    w = t.wait_job(box, "m1", timeout_s=10)
    assert w["exit"] == 0
    assert t.job_logs(box, j["job"])["data"] == "abc\ndone\n"
    assert t.job_status(box)["jobs"][0]["job"] == j["job"]
    assert t.job_status(box, "m1")["state"] == "exited"
    assert not t.kill_job(box, "m1")["sent"]
    with pytest.raises(Exception, match="timeout_s"):
        t.wait_job(box, "m1", timeout_s=0)
    with pytest.raises(Exception, match="not created by this install"):
        t.start_job("foreign", "true")


class ShellClient:
    """Runs the jobs scripts through one given shell (dash, busybox): checks they stay plain POSIX sh."""

    def __init__(self, argv: list[str], home: str):
        self.argv, self.home = argv, home

    def exec(self, target, cmd, cwd="", env=None, timeout_s=60, on_output=None):
        e = {"PATH": os.environ["PATH"], "HOME": self.home, **(env or {})}
        p = subprocess.run([*self.argv, cmd], cwd=cwd or self.home, env=e, capture_output=True, text=True,
                           timeout=timeout_s)  # fmt: skip
        return {"exit": p.returncode, "stdout": p.stdout, "stderr": p.stderr}


SHELLS = [
    pytest.param(["dash", "-c"], id="dash"),
    pytest.param(["busybox", "sh", "-c"], id="busybox"),
]


@pytest.mark.parametrize("argv", SHELLS)
def test_posix_shells(argv, tmp_path):
    if not shutil.which(argv[0]):
        pytest.skip(f"{argv[0]} not installed")
    c = ShellClient(argv, str(tmp_path))
    j = jobs.start(c, "x", "read a; echo got $a; sleep 60 & wait", name="p")
    jobs.write(c, "x", "p", "v\n")
    assert _until(lambda: jobs.logs(c, "x", "p")["data"] == "got v\n")
    assert jobs.kill(c, "x", j["job"])["sent"]
    row = jobs.wait(c, "x", j["job"], timeout_s=10)
    assert row["state"] in ("exited", "killed") and not row["timed_out"]
