"""Safety rules: owner labels, refuse foreign boxes, TTL limits, cost cap.

Refused errors carry an exit code: 2 = not ours / not allowed, 4 = over the cost cap.
"""

from __future__ import annotations

from . import LABEL
from .contract import Capabilities, Provider, ProviderError

OWNER_LABEL = f"{LABEL}-owner"
REF_LABEL = f"{LABEL}-ref"
MARK_LABEL = LABEL


class Refused(Exception):
    exit_code = 2
    kind = "refused"


class CostRefused(Refused):
    exit_code = 4
    kind = "cost"


def owner_labels(owner: str, ref: str) -> dict[str, str]:
    return {MARK_LABEL: "1", OWNER_LABEL: owner, REF_LABEL: ref}


def check_labels(user_labels: dict[str, str]) -> None:
    for k in user_labels:
        if k == MARK_LABEL or k.startswith(LABEL + "-"):
            raise Refused(f"label {k!r} is reserved for {LABEL} itself")


def is_ours(labels: dict, owner: str, ref: str | None = None) -> bool:
    labels = labels or {}
    if labels.get(OWNER_LABEL) != owner or labels.get(MARK_LABEL) != "1":
        return False
    return ref is None or labels.get(REF_LABEL) == ref


def rate(caps: Capabilities, cpu: float, mem_gib: float, disk_gib: float) -> float:
    return caps.price.rate(cpu, mem_gib, disk_gib)


def check_cost(rate_h: float, ttl_min: float, cap_usd: float) -> float:
    """Refuse when rate x TTL is over the cap. ttl_min 0 (keep) is judged as one day. Returns the estimate."""
    window_min = ttl_min or 24 * 60
    est = rate_h * window_min / 60
    if est > cap_usd:
        raise CostRefused(
            f"cost cap: ${rate_h:.4f}/h x {window_min:g} min = ${est:.2f} > ${cap_usd:g} "
            f"(pass --max-usd {est:.2f} or more to allow it)"
        )
    return est


def check_ttl(caps: Capabilities, ttl_min: float, keep: bool) -> int | None:
    """life_s to ask the provider for; None = no end. Refuses what the provider cannot honor."""
    if ttl_min < 0:
        raise Refused("TTL cannot be negative")
    if ttl_min == 0:
        if not keep:
            raise Refused("--ttl 0 (no auto-delete) needs --keep: the box bills until `allbox rm`")
        if caps.max_life_s is not None:
            raise Refused(f"{caps.name} ends every box after {caps.max_life_s // 60} min: --keep is not possible")
        return None
    life = int(ttl_min * 60)
    if caps.max_life_s is not None and life > caps.max_life_s:
        raise Refused(f"TTL {ttl_min:g} min is over {caps.name}'s max life {caps.max_life_s // 60} min")
    return life


def check_size(caps: Capabilities, cpu: float, mem_gib: float, disk_gib: float) -> None:
    for asked, mx, label in (
        (cpu, caps.max_cpu, "vCPU"),
        (mem_gib, caps.max_mem_gib, "GiB RAM"),
        (disk_gib, caps.max_disk_gib, "GiB disk"),
    ):
        if mx and asked > mx:
            raise ProviderError(f"{asked:g} {label} is over {caps.name}'s max {mx:g}", "size")


def verify_live(provider: Provider, caps: Capabilities, row: dict, owner: str) -> str:
    """Check the live box still carries our labels. Returns "ok" or "gone"; raises Refused when it does not match.

    Providers without labels (caps.labels False) are trusted on the ledger row alone. "gone" only means the
    box is not in the provider's list (which may skip stopped boxes or paginate): callers still send destroy,
    which is success for a box that really is gone.
    """
    if row.get("owner") != owner:
        raise Refused(f"{row.get('id')}: ledger row belongs to another owner id")
    if not caps.labels:
        return "ok"
    boxes = provider.call("list", {"labels": {REF_LABEL: row.get("ref", "")}}).get("boxes") or []
    for b in boxes:
        if str(b.get("id")) == str(row.get("id")):
            if is_ours(b.get("labels") or {}, owner, row.get("ref")):
                return "ok"
            raise Refused(f"{row.get('id')}: live labels do not match the ledger")
    every = provider.call("list", {}).get("boxes") or []
    for b in every:
        if str(b.get("id")) == str(row.get("id")):
            raise Refused(f"{row.get('id')}: live labels do not match the ledger (not touched)")
    return "gone"
