"""The real SSH path of _remote (run_stream, Ssh.exec/put/get) through a local fake `ssh` that runs the
remote command here with sh. Moves 5+ MB both ways: get used to pass through the capped exec buffer."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
from pathlib import Path

import pytest

from allbox.contract import ProviderError
from allbox.providers import _remote as R

pytestmark = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("tar")), reason="needs bash and tar")


def install_fake_ssh(tmp_path, monkeypatch) -> Path:
    """A local `ssh` on PATH that runs the remote shell line here; returns the argv log path."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "argv.log"
    ssh = bin_dir / "ssh"
    # Like sshd: the last argument is a shell line for the remote shell. Log the argv to check what a
    # process list on the box would show.
    ssh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {log}\nfor a; do last=$a; done\nexec /bin/sh -c "$last"\n')
    ssh.chmod(ssh.stat().st_mode | stat.S_IEXEC)
    if not shutil.which("timeout"):
        t = bin_dir / "timeout"  # timeout -k 10 N CMD... -> CMD...
        t.write_text('#!/bin/sh\nshift 3\nexec "$@"\n')
        t.chmod(t.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))  # bash -l reads no user profile
    return log


@pytest.fixture
def fake_ssh(tmp_path, monkeypatch):
    log = install_fake_ssh(tmp_path, monkeypatch)
    return R.Ssh("u", "box", tmp_path / "key", tmp_path / "known_hosts"), log


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_put_get_5mb_round_trip(fake_ssh, tmp_path):
    s, _ = fake_ssh
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("hello\n")
    (src / "sub" / "big.bin").write_bytes(os.urandom(5_500_000))  # random: the tar.gz stays over 5 MB
    box = tmp_path / "box" / "work" / "in"
    s.put({"local": str(src), "remote": str(box)})
    assert _sha(box / "sub" / "big.bin") == _sha(src / "sub" / "big.bin")

    out = tmp_path / "out"
    s.get({"remote": str(box), "local": str(out)})
    assert _sha(out / "sub" / "big.bin") == _sha(src / "sub" / "big.bin")
    assert (out / "a.txt").read_text() == "hello\n"

    one = tmp_path / "one.bin"
    s.get({"remote": str(box / "sub" / "big.bin"), "local": str(one)})
    assert one.stat().st_size == 5_500_000 and _sha(one) == _sha(src / "sub" / "big.bin")


def test_get_missing_path_is_bad_request_not_gone(fake_ssh, tmp_path):
    s, _ = fake_ssh
    with pytest.raises(ProviderError) as e:
        s.get({"remote": str(tmp_path / "nope"), "local": str(tmp_path / "x")})
    assert e.value.kind == "bad_request"


def test_exec_env_goes_over_stdin_never_argv(fake_ssh, tmp_path):
    s, log = fake_ssh
    secret = "s3cr3t-value 'quoted' $HOME"
    r = s.exec({"cmd": 'printf "%s|%s" "$TOKEN" "$(pwd)"', "cwd": str(tmp_path), "env": {"TOKEN": secret}})
    assert r["exit"] == 0, r
    assert r["stdout"] == f"{secret}|{tmp_path}" or r["stdout"].endswith(f"{secret}|{tmp_path}")
    assert "s3cr3t" not in log.read_text()


def test_exec_bad_env_name_refused(fake_ssh):
    s, _ = fake_ssh
    with pytest.raises(ProviderError) as e:
        s.exec({"cmd": "true", "env": {"A B": "x"}})
    assert e.value.kind == "bad_request"


def test_run_stream_file_has_no_cap(tmp_path):
    f = tmp_path / "o"
    code, out, _ = R.run_stream(["sh", "-c", "head -c 5000000 /dev/zero"], 60, stdout_file=str(f))
    assert code == 0 and out == b"" and f.stat().st_size == 5_000_000
