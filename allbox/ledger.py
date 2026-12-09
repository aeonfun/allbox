"""The owner ledger: one JSONL file of events under the state dir, merged by key.

Each line is one event {"key": ..., field: value, ...}. Reading merges all events of a key in
order (later fields win), so a row is never rewritten in place and a crash mid-write loses at most
one line. Writers take an exclusive flock on the file. See docs/SPEC.md "Ledger".
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path

from . import config


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(t: datetime | None = None) -> str:
    return (t or now()).isoformat(timespec="seconds")


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def new_key() -> str:
    return "b:" + secrets.token_hex(8)


class Ledger:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else config.state_dir() / "ledger.jsonl"

    def append(self, ev: dict) -> None:
        if not ev.get("key"):
            raise ValueError("ledger event needs a key")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(ev, sort_keys=True) + "\n"
        fd = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                line = "\n" + line  # a torn last line from a crash: end it, so this event is not glued onto it
            os.write(fd, line.encode())
            os.fsync(fd)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def rows(self, include_deleted: bool = False) -> list[dict]:
        if not self.path.exists():
            return []
        merged: dict[str, dict] = {}
        with open(self.path) as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                lines = f.read().splitlines()
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue  # a torn last line from a crash
            k = ev.get("key")
            if k:
                merged.setdefault(k, {}).update(ev)
        out = list(merged.values())
        return out if include_deleted else [r for r in out if not r.get("deleted")]

    def get(self, key: str) -> dict | None:
        return next((r for r in self.rows(include_deleted=True) if r.get("key") == key), None)

    def find(self, target: str, provider: str | None = None) -> list[dict]:
        """Live rows whose key, id or name is target (optionally on one provider)."""
        hits = []
        for r in self.rows():
            if provider and r.get("provider") != provider:
                continue
            if target in (r.get("key"), r.get("id"), r.get("name")):
                hits.append(r)
        return hits

    def mark_deleted(self, key: str, note: str = "", **extra) -> None:
        self.append({"key": key, "deleted": iso(), **({"note": note} if note else {}), **extra})
