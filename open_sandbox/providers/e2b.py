"""E2B (Firecracker microVMs). Default small throwaway box.

To build: Python SDK `e2b` (extra `open-sandbox[e2b]`), key E2B_API_KEY.
- E2B sizes a box by its TEMPLATE, not per create: pick the smallest template that fits cpu/mem
  (options.templates = [{name, cpu, mem_gib, disk_gib}]), or build a sized copy once (`e2b template`).
- Labels = sandbox metadata; list filters on it server side (SandboxQuery).
- life_s = sandbox timeout, lifecycle on_timeout "kill" (or "pause" with a paused retention).
- network none = allow_internet_access False; package = network.allow_out host names + deny_out 0.0.0.0/0; open = default.
- snapshot = create_snapshot (box keeps running); create with "from" = start from the snapshot id.
- pause/resume (beta), public URL per port (get_host), extend = set_timeout.
- create makes /work owned by the exec user (base template user "user", passwordless sudo).

STATUS: stub. Capabilities are filled in; every op raises ProviderError(kind="unsupported") until built.
"""

from __future__ import annotations

from ..contract import Capabilities, Price
from . import StubProvider


class E2BProvider(StubProvider):
    name = "e2b"
    CAPS = Capabilities(
        name="e2b",
        network=["none", "package", "open"],
        arch=["x64"],
        ops=[
            "create",
            "exec",
            "put",
            "get",
            "destroy",
            "list",
            "extend",
            "snapshot",
            "drop_snapshot",
            "pause",
            "resume",
            "url",
        ],
        snapshots=True,
        pause=True,
        public_url=True,
        labels=True,
        native_ttl=True,
        max_cpu=8,
        max_mem_gib=8,
        max_disk_gib=20,
        max_life_s=86400,
        key_env=["E2B_API_KEY"],
        needs=["py:e2b"],
        extra="e2b",
        notes="Pro plan limits: 8 vCPU / 8 GiB / 20 GiB per box, 24 h max run (Hobby: 1 h). Lower with config max.",
        price=Price(vcpu_hour=0.0504, gib_hour=0.0162),
    )
