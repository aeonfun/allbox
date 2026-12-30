from __future__ import annotations

import io
import json
import os
import re
from contextlib import redirect_stdout
from pathlib import Path

from allbox import cli, skills

DASHES = {chr(0x2013), chr(0x2014)}
ROOT = Path(__file__).resolve().parents[1]
PROVIDERS = ["e2b", "daytona", "depot", "luxor", "nirvana", "dedalus", "quietrobot", "azure", "blacksmith"]
# personal or private details that must never ship in a public skill
# (extra private words for a maintainer's own check go in env ALLBOX_BANNED, "|"-separated)
_EXTRA = os.environ.get("ALLBOX_BANNED", "")
BANNED = re.compile(r"/Users/|pass show|pass:api|@gmail|@proton|slack" + ("|" + _EXTRA if _EXTRA else ""), re.I)


def run(argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.run(argv)
    return code, buf.getvalue()


def test_every_skill_has_frontmatter_and_is_clean():
    found = {s["dir"]: s for s in skills.available()}
    assert set(found) == {"allbox"} | {f"allbox-{p}" for p in PROVIDERS}
    for d, s in found.items():
        assert s["name"] == d
        assert s["description"] and len(s["description"]) <= 300
    for f in list((ROOT / "skills").rglob("*.md")):
        text = f.read_text()
        assert not DASHES & set(text), f
        assert not BANNED.search(text), (f, BANNED.search(text))


def test_skills_install_cli(tmp_path):
    dest = tmp_path / "agent-skills"
    code, out = run(["skills", "install", "--dir", str(dest), "--json"])
    res = json.loads(out)
    assert code == 0 and len(res["installed"]) == 10 and res["skipped"] == []
    assert (dest / "allbox" / "SKILL.md").is_file()
    assert not (dest / "README.md").exists()
    (dest / "allbox" / "SKILL.md").write_text("mine")
    code, out = run(["skills", "install", "--dir", str(dest), "--json"])
    assert len(json.loads(out)["skipped"]) == 10
    assert (dest / "allbox" / "SKILL.md").read_text() == "mine"
    run(["skills", "install", "--dir", str(dest), "--force"])
    assert (dest / "allbox" / "SKILL.md").read_text().startswith("---")
    code, out = run(["skills", "list", "--json"])
    assert {s["name"] for s in json.loads(out)["skills"]} >= {"allbox", "allbox-e2b"}
