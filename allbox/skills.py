"""`allbox skills`: copy the bundled agent skills (skills/<name>/SKILL.md) into an agent's skills dir.

Source: the wheel ships them as allbox/_skills; a checkout or editable install reads the repo's skills/.
Target: --dir, else $ALLBOX_SKILLS_DIR, else ~/.claude/skills. Skills already there are kept unless force.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from . import ENV

HERE = Path(__file__).resolve().parent


def source_dir() -> Path:
    for d in (HERE / "_skills", HERE.parent / "skills"):
        if d.is_dir() and any(d.glob("*/SKILL.md")):
            return d
    raise FileNotFoundError("no bundled skills found (reinstall allbox)")


def _front(text: str) -> dict:
    out: dict = {}
    if not text.startswith("---"):
        return out
    for line in text.split("\n")[1:]:
        if line.strip() == "---":
            break
        k, sep, v = line.partition(":")
        if sep:
            out[k.strip()] = v.strip().strip('"')
    return out


def available() -> list[dict]:
    out = []
    for f in sorted(source_dir().glob("*/SKILL.md")):
        fm = _front(f.read_text())
        out.append(
            {"name": fm.get("name") or f.parent.name, "dir": f.parent.name, "description": fm.get("description")}
        )
    return out


def default_dir() -> Path:
    return Path(os.environ.get(f"{ENV}_SKILLS_DIR") or Path.home() / ".claude" / "skills")


def install(target: str | os.PathLike | None = None, force: bool = False) -> dict:
    dest = Path(target).expanduser() if target else default_dir()
    dest.mkdir(parents=True, exist_ok=True)
    src = source_dir()
    installed, skipped = [], []
    for f in sorted(src.glob("*/SKILL.md")):
        name = f.parent.name
        to = dest / name
        if to.exists():
            if not force:
                skipped.append(name)
                continue
            if to.is_dir() and not to.is_symlink():
                shutil.rmtree(to)
            else:
                to.unlink()
        shutil.copytree(f.parent, to)
        installed.append(name)
    return {"dir": str(dest), "installed": installed, "skipped": skipped}
