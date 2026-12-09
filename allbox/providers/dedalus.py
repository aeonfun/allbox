"""Dedalus Machines (persistent-disk Linux microVMs, root, Docker).

To build: plain REST (stdlib), key DEDALUS_API_KEY.
- No server-side labels: keep owner + ref in the machine name and the ledger.
- No provider lifetime: the reaper deletes at TTL; machines sleep on idle (autosleep) and keep their disk.
- network: no egress control, only "open".
- pause = sleep, resume = wake; live vCPU resize in 0.25 steps (extra op later).
- Disk past the plan allowance bills while asleep too.

STATUS: stub. Capabilities are filled in; every op raises ProviderError(kind="unsupported") until built.
"""

from __future__ import annotations

from ..contract import Capabilities, Price
from . import StubProvider


class DedalusProvider(StubProvider):
    name = "dedalus"
    CAPS = Capabilities(
        name="dedalus",
        network=["open"],
        arch=["x64"],
        ops=["create", "exec", "put", "get", "destroy", "list", "pause", "resume"],
        pause=True,
        docker=True,
        persistent_disk=True,
        labels=False,
        native_ttl=False,
        max_cpu=16,
        max_mem_gib=64,
        max_disk_gib=20,
        max_life_s=None,
        key_env=["DEDALUS_API_KEY"],
        needs=[],
        extra="dedalus",
        notes="Disk survives sleep, no 24 h cap. Plan caps the machine count (asleep ones too).",
        price=Price(vcpu_hour=0.04536, gib_hour=0.01458),
    )
