"""Nirvana Labs VMs (cheapest big CPU boxes, SSH, own public IP).

To build: plain REST (no Python SDK), key NIRVANA_API_KEY, `ssh`, `scp`, `ssh-keygen` on PATH.
- Labels = VM tags (owner + ref tags); name prefix too. list = VMs with our tag.
- No max lifetime on the provider side: our reaper deletes at TTL (native_ttl False), `allbox reap` is the backstop.
- network: outbound always open (no egress control). Inbound: SSH only from this machine's IP, per-VM firewall rule.
- One shared VPC made on first use; per-VM SSH key generated locally; exec/put/get over SSH.
- Price: about $0.016 per vCPU hour + $0.004 per GB hour, plus a public IP and the boot disk.

STATUS: stub. Capabilities are filled in; every op raises ProviderError(kind="unsupported") until built.
"""

from __future__ import annotations

from ..contract import Capabilities, Price
from . import StubProvider


class NirvanaProvider(StubProvider):
    name = "nirvana"
    CAPS = Capabilities(
        name="nirvana",
        network=["open"],
        arch=["x64"],
        ops=["create", "exec", "put", "get", "destroy", "list"],
        labels=True,
        native_ttl=False,
        max_cpu=32,
        max_mem_gib=128,
        max_disk_gib=512,
        max_life_s=None,
        key_env=["NIRVANA_API_KEY"],
        needs=["bin:ssh", "bin:scp", "bin:ssh-keygen"],
        extra="nirvana",
        notes="No provider-side lifetime: the reaper ends boxes. Org quota is shared with your other VMs.",
        price=Price(vcpu_hour=0.016, gib_hour=0.004, flat_hour=0.004),
    )
