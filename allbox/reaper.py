"""Detached TTL reaper: `python -m allbox.reaper <ledger key>`, key and token on stdin.

Spawned by create and extend (start_new_session, so it outlives the CLI). It sleeps until the
row's expires, then deletes the box through the same guarded path as `allbox reap` (live labels
must still match). It exits early when the row is deleted, has no TTL, or a newer reaper took
over (the row's reaper_token is not this reaper's).

A failed delete (provider down, rate limit, laptop offline) is retried with backoff until the box
is gone or the deadline (config reaper_deadline_h past the TTL) passes. Each failure is written to
the row (reap_error, reap_failed_at), so `allbox ls` flags a box past its TTL whose delete failed.
A refusal (live labels no longer match) is never retried. If the machine sleeps or reboots,
`allbox reap` (and the expired flag in `allbox ls`) is the backstop.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from datetime import timedelta

from . import config, keys
from .ledger import iso, now, parse_ts

BACKOFF_S = (60, 120, 300, 600, 900)  # waits between delete tries; the last repeats


def _log(key: str, msg: str) -> None:
    print(f"{iso()} reaper {key}: {keys.scrub(msg)}", flush=True)


def _mine(r: dict | None, token: str) -> bool:
    return bool(r) and not r.get("deleted") and r.get("reaper_token", token) == token


def run(client, key: str, token: str, sleep: Callable[[float], None] = time.sleep) -> int:
    """Wait for the TTL, then delete, retrying failures. Returns the exit code."""
    tries = 0
    while True:
        r = client.ledger.get(key)
        if not _mine(r, token):
            return 0  # deleted, or a newer reaper took over (extend)
        exp = parse_ts(r.get("expires"))
        if exp is None:
            return 0
        left = (exp - now()).total_seconds()
        if left > 0:
            sleep(min(60.0, left))
            continue
        res = client.reap(key=key)
        errs = res.get("errors") or []
        if not errs:
            _log(key, f"deleted {res.get('reaped')}")
            return 0
        err = errs[0]
        if err.get("refused"):
            _log(key, f"refused, not retried: {err['refused']}")
            return 1
        tries += 1
        msg = str(err.get("error") or err)[:300]
        deadline = exp + timedelta(hours=config.reaper_deadline_h(client.cfg))
        if now() >= deadline:
            _log(key, f"giving up after {tries} tries (deadline passed): {msg}; run `allbox reap`")
            return 1
        wait = BACKOFF_S[min(tries - 1, len(BACKOFF_S) - 1)]
        _log(key, f"delete failed (try {tries}), again in {wait}s: {msg}")
        sleep(float(wait))


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print("usage: python -m allbox.reaper <key>", file=sys.stderr)
        return 64
    key = argv[0]
    secret = sys.stdin.readline().strip()
    token = sys.stdin.readline().strip()
    sys.stdin.close()
    from .core import Client
    from .registry import Registry

    client = Client(registry=None)
    r = client.ledger.get(key)
    if secret and r:
        client.registry = Registry(client.cfg, secrets_override={r["provider"]: secret})
    return run(client, key, token)


if __name__ == "__main__":
    sys.exit(main())
