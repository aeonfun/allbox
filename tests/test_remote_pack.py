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
