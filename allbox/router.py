"""`allbox route`: pick a provider from requirements.

A provider is out when it is off, has no key, is not a general box (CI runners) and was not
named, cannot enforce the network mode, lacks the arch / gpu / docker / snapshots / pause /
persistent disk / image support asked, is too small, cannot live as long as the TTL, or would
cost more than the cap for that TTL. The rest keep ROUTE_ORDER (see docs/SPEC.md "Routing"):

1. e2b: small throwaway box (up to 8 vCPU / 8 GiB, under 24 h).
2. daytona: Docker in Docker, GPUs, bench boxes.
3. depot: native arm64 or fast Docker builds, under 24 h (this slot only for arm64 or docker).
4. luxor: 8 to 32 vCPU, many boxes at once, memory-keeping pause.
5. big CPU or RAM box, cheapest first: nirvana, then azure, then depot.
6. dedalus: persistent disk that survives sleep, no 24 h cap.
7. quietrobot: up to 8 vCPU / 16 GiB, network mode enforced and changed live, no 24 h cap.
8. blacksmith: CI runner (Testbox) only, never picked unless named in allow.
Providers not in the list (external plug-ins) come after, by name; local only when allowed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .contract import Capabilities

# "depot?" = depot's early slot, taken only for arm64 or docker asks.
ROUTE_ORDER = ["e2b", "daytona", "depot?", "luxor", "nirvana", "azure", "depot", "dedalus", "quietrobot", "blacksmith"]


@dataclass
class Requirements:
    cpu: float = 1
    mem_gib: float = 1
    disk_gib: float = 0
    network: str = "open"
    arch: str = ""  # "" = any
    ttl_min: float = 60  # 0 = keep (judged as 24 h for cost, needs no provider life cap)
    gpu: bool = False
    docker: bool = False
    snapshots: bool = False
    pause: bool = False
    persistent: bool = False
    image: bool = False  # a registry image is asked
    max_usd: float | None = None
    allow: list[str] = field(default_factory=list)  # non-general providers (blacksmith, local) allowed

    @classmethod
    def from_json(cls, d: dict) -> Requirements:
        known = cls.__dataclass_fields__
        return cls(**{k: v for k, v in d.items() if k in known and v is not None})


@dataclass
class Candidate:
    name: str
    caps: Capabilities
    key_present: bool = True
    off: bool = False
    implemented: bool = True


def est_usd(caps: Capabilities, req: Requirements) -> float:
    hours = (req.ttl_min or 24 * 60) / 60
    return caps.price.rate(req.cpu, req.mem_gib, req.disk_gib) * hours


def why_out(c: Candidate, req: Requirements) -> list[str]:
    caps, why = c.caps, []
    if c.off:
        why.append("off in config")
    if not c.implemented:
        why.append("not implemented yet")
    if not c.key_present:
        why.append("no key set (" + (", ".join(caps.key_env) or "login") + ")")
    if not caps.general and c.name not in req.allow:
        why.append("not a general box (name it to use it)")
    if req.network not in caps.network:
        why.append(f"cannot enforce network {req.network!r} (has {', '.join(caps.network)})")
    if req.arch and req.arch not in caps.arch:
        why.append(f"no {req.arch} (has {', '.join(caps.arch)})")
    for flag, have, label in (
        (req.gpu, caps.gpu, "gpu"),
        (req.docker, caps.docker, "docker"),
        (req.snapshots, caps.snapshots, "snapshots"),
        (req.pause, caps.pause, "pause"),
        (req.persistent, caps.persistent_disk, "persistent disk"),
        (req.image, caps.images, "registry images"),
    ):
        if flag and not have:
            why.append(f"no {label}")
    for asked, mx, label in (
        (req.cpu, caps.max_cpu, "vCPU"),
        (req.mem_gib, caps.max_mem_gib, "GiB RAM"),
        (req.disk_gib, caps.max_disk_gib, "GiB disk"),
    ):
        if mx and asked > mx:
            why.append(f"{asked:g} {label} over its max {mx:g}")
    if caps.max_life_s is not None:
        if not req.ttl_min:
            why.append("cannot keep a box with no end (max life " + f"{caps.max_life_s // 3600}h)")
        elif req.ttl_min * 60 > caps.max_life_s:
            why.append(f"TTL {req.ttl_min:g} min over its max life {caps.max_life_s // 60} min")
    if req.max_usd is not None:
        usd = est_usd(caps, req)
        if usd > req.max_usd:
            why.append(f"est ${usd:.2f} for the TTL over the cap ${req.max_usd:g}")
    return why


def rank_key(name: str, order: list[str], req: Requirements) -> int:
    for i, slot in enumerate(order):
        if slot.endswith("?"):
            if slot[:-1] == name and (req.arch == "arm64" or req.docker):
                return i
        elif slot == name:
            return i
    return len(order)


def route(cands: list[Candidate], req: Requirements, order: list[str] | None = None) -> dict:
    order = ROUTE_ORDER if order is None else order
    ok, out = [], []
    for c in cands:
        if c.name == "local" and "local" not in req.allow:
            out.append({"name": c.name, "why": ["local is for tests (name it to use it)"]})
            continue
        why = why_out(c, req)
        if why:
            out.append({"name": c.name, "why": why})
        else:
            ok.append(c)
    ok.sort(key=lambda c: (rank_key(c.name, order, req), c.name))
    ranked = [
        {
            "name": c.name,
            "est_usd": round(est_usd(c.caps, req), 4),
            "rate_usd_h": round(c.caps.price.rate(req.cpu, req.mem_gib, req.disk_gib), 5),
        }
        for c in ok
    ]
    return {"pick": ranked[0]["name"] if ranked else None, "ranked": ranked, "excluded": out}
