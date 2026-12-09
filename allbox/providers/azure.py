"""Azure VMs (big boxes up to 64 vCPU / 512 GB, long SSH runs).

To build: the `az` CLI logged in (`az login`, auth "cli"; optional AZURE_SUBSCRIPTION_ID), `ssh`, `ssh-keygen`.
- Labels = resource tags (owner + ref) on the VM and every resource made with it (NIC, IP, disk, NSG).
- One resource group made by this tool; never touch other groups.
- network none = NSG outbound deny all made before the VM; open = default. package is not enforced.
- Auto-shutdown deallocates at a time of day; deletion at TTL is our reaper (native_ttl False).
- Pick the cheapest size and region that fits cpu/mem (and arch: arm64 sizes exist); cost guard on $/h.
- Inbound SSH only from this machine's IP.

STATUS: stub. Capabilities are filled in; every op raises ProviderError(kind="unsupported") until built.
"""

from __future__ import annotations

from ..contract import Capabilities, Price
from . import StubProvider


class AzureProvider(StubProvider):
    name = "azure"
    CAPS = Capabilities(
        name="azure",
        network=["none", "open"],
        arch=["x64", "arm64"],
        ops=["create", "exec", "put", "get", "destroy", "list"],
        labels=True,
        docker=True,
        native_ttl=False,
        max_cpu=64,
        max_mem_gib=512,
        max_disk_gib=1024,
        max_life_s=None,
        key_env=[],
        auth="cli",
        needs=["bin:az", "bin:ssh", "bin:ssh-keygen"],
        extra="azure",
        notes="Uses your az login; subscription core quota per region applies.",
        price=Price(vcpu_hour=0.035, gib_hour=0.0026),
    )
