"""Daytona sandboxes. Docker in Docker, GPUs, any registry image.

To build: Python SDK `daytona` (extra `open-sandbox[daytona]`), key DAYTONA_API_KEY (+ optional DAYTONA_API_URL).
- Labels = sandbox labels; list filters server side.
- life: auto_delete / auto_stop intervals from life_s (wall clock TTL), max 24 h per box.
- network none = network_block_all; package = network_allow_list (CIDR list, resolve hosts) or domain allow list; open = default.
- set_network: update the running box's network settings, then read them back before answering.
- images: any OCI image (Image.base / from registry); snapshots = Daytona snapshots.
- GPU boxes and Docker inside: yes. Per-box caps depend on the org tier (raise config max to your org's).

STATUS: stub. Capabilities are filled in; every op raises ProviderError(kind="unsupported") until built.
"""

from __future__ import annotations

from ..contract import Capabilities, Price
from . import StubProvider


class DaytonaProvider(StubProvider):
    name = "daytona"
    CAPS = Capabilities(
        name="daytona",
        network=["none", "package", "open"],
        arch=["x64"],
        ops=[
            "create",
            "exec",
            "put",
            "get",
            "destroy",
            "list",
            "snapshot",
            "drop_snapshot",
            "network",
            "pause",
            "resume",
            "url",
        ],
        snapshots=True,
        pause=True,
        set_network=True,
        gpu=True,
        docker=True,
        public_url=True,
        images=True,
        labels=True,
        native_ttl=True,
        max_cpu=4,
        max_mem_gib=8,
        max_disk_gib=10,
        max_life_s=86400,
        key_env=["DAYTONA_API_KEY"],
        needs=["py:daytona"],
        extra="daytona",
        notes="Default org tier caps 4 vCPU / 8 GiB / 10 GiB; higher tiers allow more (set config max).",
        price=Price(vcpu_hour=0.0504, gib_hour=0.0162),
    )
