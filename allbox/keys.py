"""Key resolution and scrubbing. A key is never printed, logged or put on argv.

Source order for a provider's key:
1. config `providers.<name>.key` when set: "env:NAME", "pass:ENTRY" (`pass show ENTRY`, first line),
   "cmd:SHELL COMMAND" (first line of its stdout), "file:PATH" (first line).
2. else the first env var in the provider's key_env that is set.

Every resolved value is remembered in-process; scrub() replaces each with <secret>, and also masks
common token shapes (Bearer headers, key=value pairs that look like keys).
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

_KNOWN: set[str] = set()

_PATTERNS = [
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password|authorization)[\"']?\s*[:=]\s*[\"']?)[^\s\"',;&]{8,}"),
    re.compile(r"\b(e2b_|dtn_|qr_live_|sk-|ghp_|gho_|ghs_|github_pat_|xox[bpas]-)[A-Za-z0-9_-]{8,}"),
]


class SecretError(Exception):
    pass


def remember(value: str) -> str:
    if value and len(value) >= 4:
        _KNOWN.add(value)
    return value


def scrub(text: str) -> str:
    if not text:
        return text
    for s in sorted(_KNOWN, key=len, reverse=True):
        text = text.replace(s, "<secret>")
    text = _PATTERNS[0].sub(lambda m: m.group(1) + "<secret>", text)
    text = _PATTERNS[1].sub(lambda m: m.group(1) + "<secret>", text)
    text = _PATTERNS[2].sub("<secret>", text)
    return text


def _first_line(s: str) -> str:
    return (s.splitlines() or [""])[0].strip()


def from_source(source: str) -> str:
    """Resolve one source string. Raises SecretError (with no value in it) on failure."""
    kind, _, arg = source.partition(":")
    if kind == "env":
        return remember(os.environ.get(arg, "").strip())
    if kind == "file":
        p = Path(arg).expanduser()
        return remember(_first_line(p.read_text())) if p.is_file() else ""
    if kind in ("pass", "cmd"):
        argv = ["pass", "show", arg] if kind == "pass" else ["sh", "-c", arg]
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise SecretError(f"key source {kind}: could not run ({type(e).__name__})") from None
        if p.returncode != 0:
            raise SecretError(f"key source {kind}: exited {p.returncode}")
        return remember(_first_line(p.stdout))
    raise SecretError(f"unknown key source kind {kind!r} (env:, pass:, cmd:, file:)")


def resolve(key_env: list[str], pconf: dict | None = None) -> str:
    """The provider key, or "" when none is set."""
    src = (pconf or {}).get("key")
    if src:
        return from_source(str(src))
    for name in key_env:
        v = os.environ.get(name, "").strip()
        if v:
            return remember(v)
    return ""


def present(key_env: list[str], pconf: dict | None = None) -> bool:
    """Is a key configured, without running a pass/cmd source (doctor and providers stay cheap)."""
    src = (pconf or {}).get("key")
    if src:
        kind, _, arg = str(src).partition(":")
        if kind == "env":
            return bool(os.environ.get(arg, "").strip())
        if kind == "file":
            return Path(arg).expanduser().is_file()
        return True  # pass:/cmd: configured; checked on use
    return any(os.environ.get(n, "").strip() for n in key_env)
