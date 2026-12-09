"""Detached TTL reaper: `python -m open_sandbox.reaper <ledger key>`, key on stdin.

Spawned by create and extend (start_new_session, so it outlives the CLI). It sleeps until the
row's expires, then deletes the box through the same guarded path as `osb reap` (live labels
must still match). It exits early when the row is deleted, has no TTL, or a newer reaper took
over (row reaper_pid is not this process). If the machine sleeps or reboots, `osb reap` (and
the expired flag in `osb ls`) is the backstop.
"""

from __future__ import annotations

import os
import sys
import time

from . import keys
from .ledger import iso, now, parse_ts


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print("usage: python -m open_sandbox.reaper <key>", file=sys.stderr)
        return 64
    key = argv[0]
    secret = sys.stdin.readline().strip()
    sys.stdin.close()
    from .core import Client
    from .registry import Registry

    client = Client(registry=None)
    while True:
        r = client.ledger.get(key)
        if r is None or r.get("deleted"):
            return 0
        if r.get("reaper_pid") not in (None, os.getpid()):
            return 0  # a newer reaper took over (extend)
        exp = parse_ts(r.get("expires"))
        if exp is None:
            return 0
        left = (exp - now()).total_seconds()
        if left <= 0:
            break
        time.sleep(min(60.0, left))
    if secret:
        client.registry = Registry(client.cfg, secrets_override={r["provider"]: secret})
    res = client.reap(key=key)
    print(f"{iso()} reaper {key}: {keys.scrub(str(res))}", flush=True)
    return 1 if res["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
