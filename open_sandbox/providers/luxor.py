"""Luxor Agent Cloud sandboxes (Ubuntu VMs, 1 to 32 vCPU, memory-keeping pause).

To build: Python SDK `luxor-ai` (extra `open-sandbox[luxor]`), key LUXOR_API_KEY.
- Labels = session metadata (keys that look like secrets, e.g. "token", are rejected: use the ref label, never "token").
- life_s = max duration; at the end Luxor PAUSES the box, then drops it.
- network none = allow_outbound False; package = per-box allow_domains, only when the workspace has egress allow lists
  enabled (option egress_allowlist = true adds "package" to the declared modes); open = default.
- Only Luxor registry images (base, template, snapshot, workspace/name[:tag]); no Docker Hub refs.
- snapshots, pause/resume with memory, expose port = public URL, sticky boxes (no time limit) only with --keep.

STATUS: stub. Capabilities are filled in; every op raises ProviderError(kind="unsupported") until built.
"""

from __future__ import annotations

from ..contract import Capabilities, Price
from . import StubProvider


class LuxorProvider(StubProvider):
    name = "luxor"
    CAPS = Capabilities(
        name="luxor",
        network=["none", "open"],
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
        max_cpu=32,
        max_mem_gib=128,
        max_disk_gib=100,
        max_life_s=86400,
        key_env=["LUXOR_API_KEY"],
        needs=["py:luxor"],
        extra="luxor",
        notes="package mode only once the workspace has egress allow lists (options.egress_allowlist).",
        price=Price(vcpu_hour=0.0504, gib_hour=0.0162),
    )
