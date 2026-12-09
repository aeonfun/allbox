"""Blacksmith Testboxes (a warm GitHub Actions runner). CI only, not a general box.

To build: the `blacksmith` CLI on PATH, logged in (auth "cli"). Options: repo, workflow (a workflow_dispatch
testbox workflow that must exist on the ref), ref, job.
- create = `blacksmith testbox warmup <workflow> --ref R --idle-timeout MIN` (prints tbx_ id);
  exec = `testbox run --id ID "<cmd>"` (it rsyncs the local tree first; exit code passes through);
  get = `testbox download --id ID <remote> <local>`; destroy = `testbox stop --id ID`; list = `testbox list`.
- No labels: ledger only. Life = the workflow's timeout-minutes (default 2 h); life_s maps to the idle timeout.
- network open only (an Actions runner). Billed as runner minutes (2 vCPU about $0.004 a minute).
- general False: route never picks it unless named.

STATUS: stub. Capabilities are filled in; every op raises ProviderError(kind="unsupported") until built.
"""

from __future__ import annotations

from ..contract import Capabilities, Price
from . import StubProvider


class BlacksmithProvider(StubProvider):
    name = "blacksmith"
    CAPS = Capabilities(
        name="blacksmith",
        network=["open"],
        arch=["x64", "arm64"],
        ops=["create", "exec", "put", "get", "destroy", "list"],
        labels=False,
        docker=True,
        native_ttl=True,
        general=False,
        max_cpu=2,
        max_mem_gib=7,
        max_disk_gib=74,
        max_life_s=7200,
        key_env=[],
        auth="cli",
        needs=["bin:blacksmith"],
        extra="blacksmith",
        notes="Runner size follows the testbox workflow's runner label; set config max to match.",
        price=Price(vcpu_hour=0.12),
    )
