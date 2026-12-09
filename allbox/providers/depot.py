"""Depot Sandboxes (Linux microVMs, amd64 or arm64, Docker built in).

To build: stdlib only (Connect/REST API), key DEPOT_TOKEN (+ optional DEPOT_ORG_ID for a multi-org token).
- No server-side labels: keep owner + ref in the box name and the ledger; list = the org's boxes matched by name prefix.
- life_s = timeoutMinutes (max 24 h). Needs 2+ vCPU and at most 4 GiB RAM per vCPU; disk floor 150 GiB live.
- network: no egress control, only "open" is honest.
- snapshots: snapshot keeps the home dir and /workspace only; restore = new box from the snapshot.
- Billed per vCPU second only (memory and disk free). Most expensive per vCPU: route only arm64 or Docker builds here first.

STATUS: stub. Capabilities are filled in; every op raises ProviderError(kind="unsupported") until built.
"""

from __future__ import annotations

from ..contract import Capabilities, Price
from . import StubProvider


class DepotProvider(StubProvider):
    name = "depot"
    CAPS = Capabilities(
        name="depot",
        network=["open"],
        arch=["x64", "arm64"],
        ops=["create", "exec", "put", "get", "destroy", "list", "snapshot", "drop_snapshot"],
        snapshots=True,
        docker=True,
        labels=False,
        native_ttl=True,
        max_cpu=64,
        max_mem_gib=256,
        max_disk_gib=500,
        max_life_s=86400,
        key_env=["DEPOT_TOKEN"],
        needs=[],
        extra="depot",
        notes="2 to 64 vCPU, at most 4 GiB per vCPU, 24 h max.",
        price=Price(vcpu_hour=0.18),
    )
