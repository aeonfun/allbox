from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import subprocess
import threading
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from allbox import cli, sync
from allbox.core import Client
from allbox.guard import Refused
from allbox.mcp import ToolFailed, Tools
from allbox.registry import Registry


@pytest.fixture
def c():
    return Client(registry=Registry(cfg={}, scan_path=False))


@pytest.fixture
def box(c):
    return c.create(provider="local", ttl_min=10)


def tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def boxed(c, b, path: str) -> dict[str, str]:
    """Every regular file under path in the box: relative path -> text, trailing newline dropped."""
    py = (
        "import json, os, sys\n"
        "r = sys.argv[1]\n"
        "out = {}\n"
        "for d, ds, fs in os.walk(r):\n"
        "    for n in fs:\n"
        "        p = os.path.join(d, n)\n"
        "        if os.path.isfile(p) and not os.path.islink(p):\n"
        "            out[os.path.relpath(p, r)] = open(p).read().rstrip(chr(10))\n"
        "print(json.dumps(out))\n"
    )
    out = c.exec(b["id"], f"python3 -c {shlex.quote(py)} {path}")
    assert out["exit"] == 0, out
    return json.loads(out["stdout"])


def calls(c, monkeypatch):
    seen = []
    for op in ("put", "get", "exec"):
        orig = getattr(c, op)

        def spy(*a, _op=op, _orig=orig, **k):
            seen.append(_op)
            return _orig(*a, **k)

        monkeypatch.setattr(c, op, spy)
    return seen


def test_first_sync_then_only_changed_file_moves(c, box, tmp_path, monkeypatch):
    src = tree(tmp_path / "src", {"a.txt": "A", "sub/b.txt": "B", "sub/deep/c.txt": "C"})
    (src / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (src / "run.sh").chmod(0o755)
    dst = f"{box['id']}:/work/proj"
    out = c.sync(str(src), dst)
    assert out["counts"]["add"] == 4 and out["moved"] == 4
    assert boxed(c, box, "/work/proj") == {
        "a.txt": "A",
        "run.sh": "#!/bin/sh\necho hi",
        "sub/b.txt": "B",
        "sub/deep/c.txt": "C",
    }
    assert c.exec(box["id"], "/work/proj/run.sh")["stdout"] == "hi\n"  # exec bit kept
    assert c.exec(box["id"], "ls -a ~ /work/proj")["stdout"].count(".allbox-sync-") == 0  # staging cleaned
    again = c.sync(str(src), dst)
    assert again["moved"] == 0 and again["counts"]["unchanged"] == 4
    (src / "sub" / "b.txt").write_text("B2")
    seen = calls(c, monkeypatch)
    one = c.sync(str(src), dst)
    assert one["update"] == ["sub/b.txt"] and one["moved"] == 1 and one["bytes"] == 2
    assert seen.count("put") == 1 and seen.count("get") == 0
    assert boxed(c, box, "/work/proj")["sub/b.txt"] == "B2"
    (src / "a.txt").chmod(0o700)
    mode = c.sync(str(src), dst)
    assert mode["update"] == ["a.txt"] and mode["bytes"] == 0
    assert c.exec(box["id"], "stat -c %a /work/proj/a.txt || stat -f %Lp /work/proj/a.txt")["stdout"].strip() == "700"


def test_delete_and_dry_run(c, box, tmp_path):
    src = tree(tmp_path / "src", {"keep.txt": "k", "old.txt": "o", "d/x.txt": "x"})
    dst = f"{box['id']}:/work/p"
    c.sync(str(src), dst)
    (src / "old.txt").unlink()
    shutil.rmtree(src / "d")
    (src / "new.txt").write_text("n")
    plan = c.sync(str(src), dst, delete=True, dry_run=True)
    assert plan["dry_run"] and plan["add"] == ["new.txt"] and sorted(plan["delete"]) == ["d/x.txt", "old.txt"]
    assert set(boxed(c, box, "/work/p")) == {"keep.txt", "old.txt", "d/x.txt"}  # dry run moved nothing
    no_del = c.sync(str(src), dst)
    assert no_del["delete"] == [] and "old.txt" in boxed(c, box, "/work/p")
    c.sync(str(src), dst, delete=True)
    assert set(boxed(c, box, "/work/p")) == {"keep.txt", "new.txt"}
    assert "d" not in c.exec(box["id"], "ls /work/p")["stdout"].split()  # emptied folder removed too


def test_gitignore_outside_git_and_never_delete_ignored(c, box, tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "in_git", lambda root: False)
    src = tree(
        tmp_path / "src",
        {
            ".gitignore": "*.log\nbuild/\n/top.tmp\n!keep.log\n",
            "a.py": "a",
            "x.log": "l",
            "keep.log": "k",
            "top.tmp": "t",
            "sub/top.tmp": "t2",
            "build/out.bin": "b",
            "sub/.gitignore": "secret.txt\n",
            "sub/secret.txt": "s",
            "sub/ok.txt": "o",
            ".git/config": "g",
        },
    )
    dst = f"{box['id']}:/work/g"
    c.sync(str(src), dst)
    assert set(boxed(c, box, "/work/g")) == {
        ".gitignore",
        "a.py",
        "keep.log",
        "sub/top.tmp",
        "sub/.gitignore",
        "sub/ok.txt",
    }
    c.exec(box["id"], "mkdir -p /work/g/build && echo made > /work/g/build/art && echo z > /work/g/stray.txt")
    out = c.sync(str(src), dst, delete=True)
    assert out["delete"] == ["stray.txt"]
    assert "build/art" in boxed(c, box, "/work/g")
    every = c.sync(str(src), dst, gitignore=False, dry_run=True)
    assert "x.log" in every["add"] and not any(p.startswith(".git/") for p in every["add"])


def test_gitignore_in_a_git_repo(c, box, tmp_path):
    if not shutil.which("git"):
        pytest.skip("no git")
    repo = tree(tmp_path / "repo", {".gitignore": "node_modules/\n*.pyc\n", "app/main.py": "m", "app/x.pyc": "c"})
    tree(repo, {"app/node_modules/dep.js": "d", "app/.gitignore": "local.cfg\n", "app/local.cfg": "l"})
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    out = c.sync(str(repo / "app"), f"{box['id']}:/work/app")  # a subfolder: the repo's top .gitignore counts
    assert sorted(out["add"]) == [".gitignore", "main.py"]


def test_symlinks_kept_and_escape_refused(c, box, tmp_path):
    src = tree(tmp_path / "src", {"real/f.txt": "F"})
    os.symlink("real/f.txt", src / "link.txt")
    os.symlink("real", src / "dirlink")
    c.sync(str(src), f"{box['id']}:/work/s")
    assert c.exec(box["id"], "readlink /work/s/link.txt; cat /work/s/dirlink/f.txt")["stdout"] == "real/f.txt\nF"
    os.symlink("../../etc/passwd", src / "real" / "bad")
    with pytest.raises(Refused, match="outside"):
        c.sync(str(src), f"{box['id']}:/work/s")
    (src / "real" / "bad").unlink()
    os.symlink("/etc/passwd", src / "abs")
    with pytest.raises(Refused, match="abs -> /etc/passwd"):
        c.sync(str(src), f"{box['id']}:/work/s")
    assert c.sync(str(src), f"{box['id']}:/work/s", skip=["abs"])["moved"] == 0


def test_refusals(c, box, tmp_path):
    src = tree(tmp_path / "src", {"a": "a"})
    with pytest.raises(Refused, match="box on at least one side"):
        c.sync(str(src), str(tmp_path / "other"))
    with pytest.raises(Refused, match="root"):
        c.sync("/", f"{box['id']}:/work/x")
    with pytest.raises(Refused, match="root"):
        c.sync(str(src), f"{box['id']}:/")
    with pytest.raises(Refused, match="overlap"):
        c.sync(f"{box['id']}:/work/a", f"{box['id']}:/work/a/b")
    with pytest.raises(Refused, match="absolute"):
        c.sync(str(src), f"{box['id']}:work/x")
    with pytest.raises(Refused, match="not created by this install"):
        c.sync(str(src), "nosuchbox:/work/x")
    with pytest.raises(Refused, match="no such folder"):
        c.sync(f"{box['id']}:/work/missing", str(tmp_path / "down"))


def test_box_to_local_and_box_to_box(c, box, tmp_path, monkeypatch):
    c.exec(
        box["id"], "mkdir -p /work/out/n && echo one > /work/out/a && echo two > /work/out/n/b && chmod 755 /work/out/a"
    )
    c.exec(box["id"], "ln -s n/b /work/out/lb")
    down = tmp_path / "down"
    tree(down, {"extra.txt": "e", "n/b": "stale"})
    out = c.sync(f"{box['id']}:/work/out", str(down))
    assert sorted(out["add"]) == ["a", "lb"] and out["update"] == ["n/b"]
    assert (down / "a").read_text() == "one\n" and os.access(down / "a", os.X_OK)
    assert os.readlink(down / "lb") == "n/b" and (down / "extra.txt").exists()
    assert c.sync(f"{box['id']}:/work/out", str(down))["moved"] == 0
    c.exec(box["id"], "echo three > /work/out/n/b")
    seen = calls(c, monkeypatch)
    one = c.sync(f"{box['id']}:/work/out", str(down), delete=True)
    assert one["update"] == ["n/b"] and one["delete"] == ["extra.txt"] and one["moved"] == 1
    assert seen.count("get") == 1 and (down / "n" / "b").read_text() == "three\n"
    other = c.create(provider="local", ttl_min=10)
    bb = c.sync(f"{box['id']}:/work/out", f"{other['id']}:/work/copy")
    assert bb["moved"] == 3
    assert boxed(c, other, "/work/copy") == {"a": "one", "n/b": "three"}
    assert c.exec(other["id"], "readlink /work/copy/lb")["stdout"] == "n/b\n"


def test_shell_lister_matches_python(c, box, tmp_path):
    c.exec(
        box["id"], "mkdir -p /work/l/d && printf 'x y' > '/work/l/d/sp ace' && echo q > /work/l/q && ln -s q /work/l/lq"
    )
    t = sync.BoxTree(c, sync.parse_endpoint(f"{box['id']}:/work/l"), [])
    py = t.entries()
    t2 = sync.BoxTree(c, sync.parse_endpoint(f"{box['id']}:/work/l"), [], env={sync.SHELL_ENV: "1"})
    assert t2.entries() == py
    assert set(py) == {"d/sp ace", "q", "lq"} and py["lq"] == sync.Entry("l", 0, 0, "q")


def test_big_listing_goes_by_get(c, box, tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "LIST_INLINE_MAX", 10)
    src = tree(tmp_path / "src", {f"f{i}.txt": str(i) for i in range(5)})
    c.sync(str(src), f"{box['id']}:/work/big")
    seen = calls(c, monkeypatch)
    assert c.sync(str(src), f"{box['id']}:/work/big")["counts"]["unchanged"] == 5
    assert seen.count("get") == 1


def test_file_to_folder_replace(c, box, tmp_path):
    src = tree(tmp_path / "src", {"x": "file"})
    dst = f"{box['id']}:/work/r"
    c.sync(str(src), dst)
    (src / "x").unlink()
    tree(src, {"x/inner": "now a folder"})
    out = c.sync(str(src), dst)
    assert out["replace"] == ["x"] and out["add"] == ["x/inner"]
    assert boxed(c, box, "/work/r") == {"x/inner": "now a folder"}


def test_ignore_matcher():
    ig = sync.Ignore()
    ig.load("", "*.o\n/only-top\ndocs/**/*.md\n!important.o\nlogs/\n# comment\n")
    ig.load("pkg", "gen/\n")
    assert ig.ignored("a/b.o") and not ig.ignored("important.o")
    assert ig.ignored("only-top") and not ig.ignored("sub/only-top")
    assert ig.ignored("docs/a/b/c.md") and ig.ignored("docs/c.md") and not ig.ignored("docs/c.txt")
    assert ig.ignored("logs/x") and not ig.ignored("logs")
    assert ig.ignored("pkg/gen/x.py") and not ig.ignored("gen/x.py")


def test_cli_dry_run_and_json(c, box, tmp_path):
    src = tree(tmp_path / "src", {"a": "1", "b": "2"})
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert cli.run(["sync", str(src), f"{box['id']}:/work/c", "--dry-run"], client=c) == 0
    text = buf.getvalue()
    assert "add a" in text and "2 add" in text and "dry run" in text
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert cli.run(["sync", str(src), f"{box['id']}:/work/c", "--json", "--skip", "b"], client=c) == 0
    out = json.loads(buf.getvalue())
    assert out["add"] == ["a"] and out["moved"] == 1


def test_watch_runs_on_change_only(c, box, tmp_path):
    src = tree(tmp_path / "src", {"a": "1"})
    s = sync.Syncer(c, str(src), f"{box['id']}:/work/w")
    stop = threading.Event()
    results: list[dict] = []
    ticks = {"n": 0}

    def tick(_s):
        ticks["n"] += 1
        if ticks["n"] == 2:
            (src / "a").write_text("22")
        if ticks["n"] == 4:
            stop.set()

    passes = sync.watch(s, results.append, poll_s=0, stop=stop, sleep=tick)
    assert passes == 2
    assert results[0]["moved"] == 1 and results[1]["update"] == ["a"]
    assert boxed(c, box, "/work/w") == {"a": "22"}


def test_mcp_sync_tool(box, tmp_path):
    t = Tools(Client(registry=Registry(cfg={"mcp": {"root": str(tmp_path)}}, scan_path=False)))
    tree(tmp_path / "src", {"a": "1"})
    out = t.sync("src", f"{box['id']}:/work/m")
    assert out["moved"] == 1
    with pytest.raises(ToolFailed, match="outside the MCP root"):
        t.sync("/etc", f"{box['id']}:/work/m")
    (tmp_path / "back").mkdir()
    with pytest.raises(ToolFailed, match="overwrite"):
        t.sync(f"{box['id']}:/work/m", "back")
    assert t.sync(f"{box['id']}:/work/m", "back", overwrite=True)["moved"] == 1
    with pytest.raises(ToolFailed, match="box on at least one side"):
        t.sync("src", "back", overwrite=True)
