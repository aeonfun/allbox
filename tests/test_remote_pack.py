"""_remote.pack: the put cache (cache, cache_keep) and options.put_never, used by the SSH providers."""

from __future__ import annotations

import io
import os
import tarfile
import time

import pytest

from allbox.contract import ProviderError
from allbox.providers import _remote as R


def _names(data: bytes) -> set[str]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
        return set(t.getnames())


def _tree(root):
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.txt").write_text("a")
    (root / "x" / ".hidden" / "host").mkdir(parents=True)
    (root / "x" / ".hidden" / "host" / "secret.json").write_text("{}")
    (root / ".hidden" / "host").mkdir(parents=True)
    (root / ".hidden" / "host" / "k.json").write_text("{}")
    (root / ".hidden" / "ok.txt").write_text("ok")
    return root


def test_put_never_leaves_folder_out_at_any_depth_and_refuses_it(tmp_path):
    root = _tree(tmp_path / "ws")
    data, is_dir = R.pack(str(root), never=[".hidden/host"])
    names = _names(data)
    assert is_dir and "src/a.txt" in names and ".hidden/ok.txt" in names
    assert not any("host" in n.split("/") for n in names)
    with pytest.raises(ProviderError) as ei:
        R.pack(str(root / ".hidden" / "host" / "k.json"), never=[".hidden/host"])
    assert ei.value.kind == "bad_request"
    # no never: everything goes
    assert "x/.hidden/host/secret.json" in _names(R.pack(str(root))[0])


def test_put_cache_reuses_tarball_by_digest_and_keeps_newest(tmp_path):
    root = _tree(tmp_path / "ws")
    cache = tmp_path / "cache"
    req = {"local": str(root), "skip": ["x"], "cache": str(cache), "cache_keep": 2}
    first, is_dir = R.pack_req(req, {"put_never": [".hidden/host"]})
    (tgz,) = list(cache.glob("*.tgz"))
    assert is_dir and tgz.read_bytes() == first
    assert not any(n.startswith("x") for n in _names(first))
    again, _ = R.pack_req(req, {"put_never": [".hidden/host"]})
    assert again == first  # read back from the cache, not packed again
    (root / "src" / "b.txt").write_text("b")
    R.pack_req(req, {"put_never": [".hidden/host"]})
    (root / "src" / "c.txt").write_text("c")
    old = cache / "dead.part"
    old.write_bytes(b"x")
    os.utime(old, (time.time() - 7200, time.time() - 7200))
    R.pack_req(req, {"put_never": [".hidden/host"]})
    assert len(list(cache.glob("*.tgz"))) == 2 and not old.exists()
    # a file put, or cache_keep 0, never writes the cache
    R.pack_req({"local": str(root / "src" / "a.txt"), "cache": str(tmp_path / "c2"), "cache_keep": 4})
    R.pack_req({"local": str(root), "cache": str(tmp_path / "c3"), "cache_keep": 0})
    assert not (tmp_path / "c2").exists() and not (tmp_path / "c3").exists()


def test_ssh_put_uses_options_and_cache(tmp_path):
    root = _tree(tmp_path / "ws")
    seen = {}

    def runner(argv, timeout, on_output=None, stdin=None, stdout_file=None):
        seen["data"] = stdin
        return 0, b"", b""

    s = R.Ssh("u", "h", tmp_path / "k", tmp_path / "kh", runner=runner)
    s.put({"local": str(root), "remote": "/work"}, {"put_never": [".hidden/host"]})
    assert ".hidden/host/k.json" not in _names(seen["data"]) and "src/a.txt" in _names(seen["data"])


def test_one_copy_of_the_tar_helpers():
    from allbox.providers import _boxio

    for n in ("pack", "pack_req", "prebuilt_ref", "pack_remote_cmd", "unpack_remote_cmd", "unpack_local", "MKWORK"):
        assert getattr(R, n) is getattr(_boxio, n), n
    for n in ("_never", "_skipped", "pack_digest", "_cache_put", "_merge"):
        assert not hasattr(R, n), n
    assert R.prebuilt_ref({"prebuilt": {"py": " img:1 "}}, {"prebuilt": "py"}) == "img:1"


def test_unpack_local_takes_a_path_and_a_folder_target(tmp_path):
    from allbox.providers import _boxio

    f = tmp_path / "f.txt"
    f.write_text("hi")
    data, is_dir = _boxio.pack(str(f))
    tgz = tmp_path / "x.tgz"
    tgz.write_bytes(data)
    out = tmp_path / "out"
    out.mkdir()
    _boxio.unpack_local(str(tgz), str(out), is_dir, "f.txt")  # a path, into an existing folder
    assert (out / "f.txt").read_text() == "hi"
    _boxio.unpack_local(data, str(tmp_path / "g.txt"), is_dir, "f.txt")
    assert (tmp_path / "g.txt").read_text() == "hi"


def test_unpack_local_across_disks(tmp_path, monkeypatch):
    import errno

    from allbox.providers import _boxio

    src = _tree(tmp_path / "src")
    data, is_dir = _boxio.pack(str(src))
    calls = []

    def exdev(a, b):
        calls.append(a)
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(_boxio.os, "replace", exdev)
    _boxio.unpack_local(data, str(tmp_path / "dst"), is_dir, "src")
    assert (tmp_path / "dst" / "src" / "a.txt").read_text() == "a" and calls
