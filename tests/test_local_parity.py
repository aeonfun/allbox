"""local (subprocess) features a host that drives boxes leans on in its own tests (nimrod adapter parity):
snapshots in one or two calls, create from a snapshot or a prebuilt folder, the network op, unenforced modes,
home paths, get of one file, the test hooks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from allbox.contract import ProviderError
from allbox.providers.local import LocalProvider

ROOT = Path(__file__).resolve().parents[1]


def prov(tmp_path, **cfg):
    return LocalProvider(config={"root": str(tmp_path / "root"), **cfg})


def test_caps_advertise_new_ops(tmp_path):
    caps = prov(tmp_path).capabilities()
    assert {"snapshot", "drop_snapshot", "network"} <= set(caps.ops)
    assert caps.snapshots and caps.set_network and caps.network == ["open"]
    assert prov(tmp_path, allow_unenforced=True).capabilities().network == ["open"]  # never claims to enforce


def test_unenforced_modes_need_the_option(tmp_path):
    with pytest.raises(ProviderError) as e:
        prov(tmp_path).call("create", {"network": "none"})
    assert e.value.kind == "unsupported"
    p = prov(tmp_path, allow_unenforced=True)
    box = p.call("create", {"network": "package"})
    assert p.call("exec", {"id": box["id"], "cmd": "echo $ALLBOX_LOCAL_NETWORK"})["stdout"] == "package\n"
    with pytest.raises(ProviderError):
        prov(tmp_path).call("network", {"id": box["id"], "network": "none"})


def test_network_op_recorded_and_env_name(tmp_path):
    p = prov(tmp_path, allow_unenforced=True, network_env="NIMROD_LOCAL_NETWORK")
    box = p.call("create", {"network": "open"})
    assert p.call("network", {"id": box["id"], "network": "none"}) == {}
    assert p.call("exec", {"id": box["id"], "cmd": "echo $NIMROD_LOCAL_NETWORK"})["stdout"] == "none\n"
    with pytest.raises(ProviderError, match="fail_network"):
        prov(tmp_path, allow_unenforced=True, fail_network=True).call("network", {"id": box["id"], "network": "none"})


def test_snapshot_one_call_and_from(tmp_path):
    p = prov(tmp_path)
    box = p.call("create", {"labels": {"install": "i1"}})
    p.call("exec", {"id": box["id"], "cmd": "echo saved > /work/a.txt; echo h > $HOME/h.txt"})
    snap = p.call("snapshot", {"id": box["id"], "labels": {"install": "i1", "folder": "f1"}})
    assert snap["ready"] is True and snap["snapshot"].startswith("snap-")
    b2 = p.call("create", {"from": snap["snapshot"]})
    assert p.call("exec", {"id": b2["id"], "cmd": "cat /work/a.txt $HOME/h.txt"})["stdout"] == "saved\nh\n"
    with pytest.raises(ProviderError) as e:
        p.call("create", {"from": "snap-nope"})
    assert e.value.kind == "image"


def test_snapshot_start_wait_list_drop(tmp_path):
    p = prov(tmp_path, async_snapshots=True)
    box = p.call("create", {})
    lab = {"nimrod": "1", "install": "i1", "folder": "f1"}
    start = p.call("snapshot", {"id": box["id"], "start": True, "labels": lab, "tail": "0a1b2c3d"})
    name = start["snapshot"]
    assert start["ready"] is False and name.endswith("0a1b2c3d")
    with pytest.raises(ProviderError) as e:  # still saving: no box from it
        p.call("create", {"from": name})
    assert e.value.kind == "image"
    listed = p.call("list", {"snapshots": True, "labels": {"install": "i1"}})["snapshots"]
    assert [s["name"] for s in listed] == [name] and listed[0]["state"] == "saving"
    assert listed[0]["labels"] == {**lab, "tail": "0a1b2c3d"} and listed[0]["created"]
    assert p.call("list", {"snapshots": True, "labels": {"install": "other"}})["snapshots"] == []
    assert p.call("snapshot", {"id": box["id"], "snapshot": name}) == {"snapshot": name, "ready": True}
    assert p.call("list", {"snapshots": True})["snapshots"][0]["state"] == "active"
    p.call("create", {"from": name})
    assert p.call("drop_snapshot", {"snapshot": name}) == {}
    with pytest.raises(ProviderError) as e:
        p.call("drop_snapshot", {"snapshot": name})
    assert e.value.kind == "gone"
    with pytest.raises(ProviderError) as e:
        p.call("snapshot", {"id": box["id"], "snapshot": name})
    assert e.value.kind == "gone"


def test_snapshot_test_hooks(tmp_path):
    box = prov(tmp_path).call("create", {})
    with pytest.raises(ProviderError, match="fail_snapshot_start"):
        prov(tmp_path, fail_snapshot_start=True).call("snapshot", {"id": box["id"], "start": True})
    made = prov(tmp_path).call("list", {"snapshots": True})["snapshots"]
    assert len(made) == 1  # the copy was made before the start failed, as a provider's late save
    with pytest.raises(ProviderError, match="fail_snapshot_wait"):
        prov(tmp_path, fail_snapshot_wait=True).call("snapshot", {"id": box["id"], "snapshot": made[0]["name"]})


def test_prebuilt_home_and_floors(tmp_path):
    img = tmp_path / "img"
    img.mkdir()
    (img / "tool").write_text("T")
    big = tmp_path / "big"
    big.mkdir()
    (big / "MIN-CPU").write_text("8")
    p = prov(tmp_path, prebuilt={"lean": str(img), "big": str(big), "lost": str(tmp_path / "nope")})
    box = p.call("create", {"prebuilt": "lean"})
    assert p.call("exec", {"id": box["id"], "cmd": "cat $HOME/tool"})["stdout"] == "T"
    plain = p.call("create", {"prebuilt": "unmapped"})
    assert p.call("exec", {"id": plain["id"], "cmd": "ls -A $HOME"})["stdout"] == ""
    with pytest.raises(ProviderError) as e:
        p.call("create", {"prebuilt": "lost"})
    assert e.value.kind == "image"
    with pytest.raises(ProviderError) as e:
        p.call("create", {"prebuilt": "big", "cpu": 2})
    assert e.value.kind == "size"
    assert p.call("create", {"prebuilt": "big", "cpu": 8})["id"]


def test_home_paths_and_get_file(tmp_path):
    p = prov(tmp_path)
    box = p.call("create", {})
    home = p.call("exec", {"id": box["id"], "cmd": "mkdir -p $HOME/t && echo x > $HOME/t/f && echo $HOME"})["stdout"]
    home = home.strip()
    p.call("get", {"id": box["id"], "remote": home + "/t", "local": str(tmp_path / "back")})
    assert (tmp_path / "back" / "f").read_text() == "x\n"
    p.call("exec", {"id": box["id"], "cmd": "echo one > /work/one; ln -s one /work/link; mkdir /work/d"})
    p.call("get", {"id": box["id"], "remote": "/work/link", "local": str(tmp_path / "o" / "f"), "file": True})
    assert (tmp_path / "o" / "f").read_text() == "one\n"
    for bad in ("/work/d", "/work/missing"):
        with pytest.raises(ProviderError) as e:
            p.call("get", {"id": box["id"], "remote": bad, "local": str(tmp_path / "z"), "file": True})
        assert e.value.kind == "bad_request"
    with pytest.raises(ProviderError) as e:
        p.call("get", {"id": box["id"], "remote": home + "/../x", "local": str(tmp_path / "z")})
    assert e.value.kind == "bad_request"


def test_fail_destroy(tmp_path):
    box = prov(tmp_path).call("create", {})
    with pytest.raises(ProviderError, match="fail_destroy"):
        prov(tmp_path, fail_destroy=True).call("destroy", {"id": box["id"]})
    assert prov(tmp_path).call("destroy", {"id": box["id"]}) == {}


def test_plugin_passes_new_fields_through(tmp_path):
    """python -m allbox.plugin local <op>: start/tail/labels in, ready out; snapshots list; file get."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(ROOT),
        "ALLBOX_CONFIG_JSON": json.dumps({"root": str(tmp_path / "root"), "async_snapshots": True}),
        "ALLBOX_STATE_DIR": str(tmp_path / "state"),
    }

    def run(op, req):
        p = subprocess.run(
            [sys.executable, "-m", "allbox.plugin", "local", op],
            input=json.dumps(req),
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
        )
        assert p.returncode == 0, p.stdout + p.stderr
        return json.loads(p.stdout.strip().splitlines()[-1])

    box = run("create", {"labels": {"install": "i9"}})
    start = run("snapshot", {"id": box["id"], "start": True, "labels": {"install": "i9"}, "tail": "deadbeef"})
    assert start["ready"] is False
    assert run("snapshot", {"id": box["id"], "snapshot": start["snapshot"]})["ready"] is True
    snaps = run("list", {"snapshots": True, "labels": {"install": "i9"}})["snapshots"]
    assert snaps[0]["labels"]["tail"] == "deadbeef"
    run("exec", {"id": box["id"], "cmd": "echo f > /work/f"})
    run("get", {"id": box["id"], "remote": "/work/f", "local": str(tmp_path / "f"), "file": True})
    assert (tmp_path / "f").read_text() == "f\n"
    assert "snapshot" in run("capabilities", {})["ops"]


def test_external_plugin_sees_state_dir_not_keys(tmp_path, monkeypatch):
    """ExternalProvider hands a plug-in the host's state dir (local boxes, ledgers), never other keys."""
    from allbox.plugin import ExternalProvider

    exe = tmp_path / "envdump"
    exe.write_text(f"#!{sys.executable}\nimport json, os\nprint(json.dumps(dict(os.environ)))\n")
    exe.chmod(0o755)
    monkeypatch.setenv("ALLBOX_STATE_DIR", str(tmp_path / "st"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("E2B_API_KEY", "should-not-leak")
    monkeypatch.setenv("ALLBOX_CONFIG", str(tmp_path / "cfg.toml"))
    env = ExternalProvider("x", str(exe), secret="s1").call("list", {})
    assert env["ALLBOX_STATE_DIR"] == str(tmp_path / "st") and env["XDG_STATE_HOME"] == str(tmp_path / "xdg")
    assert "E2B_API_KEY" not in env and "ALLBOX_CONFIG" not in env and env["ALLBOX_SECRET"] == "s1"


def test_put_uses_shared_pack_cache_and_put_never(tmp_path):
    p = prov(tmp_path, put_never=[".nimrod/host"])
    box = p.call("create", {})
    src = tmp_path / "ws"
    (src / ".nimrod" / "host").mkdir(parents=True)
    (src / ".nimrod" / "host" / "known.json").write_text("secret")
    (src / ".git").mkdir()
    (src / ".git" / "x").write_text("x")
    (src / "a.txt").write_text("a")
    cache = tmp_path / "cache"
    req = {"id": box["id"], "local": str(src), "remote": "/work/ws", "cache": str(cache), "cache_keep": 2}
    p.call("put", {**req, "skip": [".git"]})
    assert len(list(cache.glob("*.tgz"))) == 1
    out = p.call("exec", {"id": box["id"], "cmd": "cd /work/ws && find . -type f | sort"})["stdout"].split()
    assert out == ["./a.txt"]
    with pytest.raises(ProviderError) as e:
        p.call("put", {"id": box["id"], "local": str(src / ".nimrod" / "host" / "known.json"), "remote": "/work/k"})
    assert e.value.kind == "bad_request"
    p.call("put", {"id": box["id"], "local": str(src / "a.txt"), "remote": "/work/sub/b.txt"})
    assert p.call("exec", {"id": box["id"], "cmd": "cat /work/sub/b.txt"})["stdout"] == "a"
