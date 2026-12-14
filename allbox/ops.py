"""The optional ops on own boxes: snapshot, snapshots, snapshot-rm, pause, resume, url, net. See docs/SPEC.md "Ops".

Each function takes the Client, so the same guards hold as for exec or rm: only boxes this install created
(ledger row of our owner id, live labels checked where the provider keeps labels), a capability check first
(a provider without the op fails kind `unsupported` before any call), and the ledger kept current.

Snapshots made through allbox are written to their own ledger, STATE/snapshots.jsonl (same format as the box
ledger, keys `s:<16 hex>`), before the provider call, so a save made after a failed answer is still known by
its tail. `snapshots` shows own rows next to what the provider lists; `snapshot-rm` drops only a snapshot of
our own ledger, and refuses one the provider lists under another install's label.

Pause and the TTL: the TTL keeps counting while a box is paused (wall clock), so a paused box ends at the same
time it would have running. On a provider with a native TTL that may stop its clock while paused (e2b), pause
starts the detached reaper, so the box is still deleted at its TTL. Resume sends the life left by the ledger,
so the provider ends the box when the ledger says; a box past its TTL is not resumed (`allbox reap` deletes it).
Cost keeps counting at the running list price while paused: an upper bound (providers bill paused boxes less,
often storage only).
"""

from __future__ import annotations

import re
import secrets
from typing import TYPE_CHECKING

from . import CLI, guard, keys
from .contract import NETWORK_MODES, ProviderError
from .guard import Refused
from .ledger import Ledger, iso, now, parse_ts

if TYPE_CHECKING:  # pragma: no cover
    from .core import Client

SNAP_FOLDER = "allbox"  # the folder label allbox's own snapshots carry (8 characters ride in a name)


def snap_ledger(client: Client) -> Ledger:
    """The snapshot ledger, next to the box ledger."""
    return Ledger(client.ledger.path.parent / "snapshots.jsonl")


def _id8(v) -> str:
    return (re.sub(r"[^a-z0-9]", "", str(v or "").lower()) + "00000000")[:8]


def _install_ok(labels: dict, owner: str) -> bool:
    got = str((labels or {}).get("install") or "")
    return got in (owner, _id8(owner))


def need_op(client: Client, provider: str, op: str, what: str | None = None):
    """The provider's capabilities, or kind unsupported when it does not answer op."""
    caps = client.registry.capabilities(provider)
    if op not in caps.ops:
        raise ProviderError(f"provider {provider} cannot {what or op}", "unsupported")
    return caps


def _live_box(client: Client, target: str, op: str, what: str | None = None):
    """(row, provider, caps) for one of our boxes that answers op; live labels checked."""
    r = client.resolve(target)
    caps = need_op(client, r["provider"], op, what)
    p = client.registry.provider(r["provider"])
    if guard.verify_live(p, caps, r, client.owner) == "gone":
        raise ProviderError(f"{r['id']}: not in {r['provider']}'s list (gone?); `{CLI} ls` to check", "gone")
    return r, p, caps


# ------------------------------------------------------------ snapshots


def snapshot(client: Client, target: str, wait: bool = True) -> dict:
    r, p, caps = _live_box(client, target, "snapshot", "snapshot")
    led = snap_ledger(client)
    key, tail = "s:" + secrets.token_hex(8), secrets.token_hex(4)
    labels = {"install": client.owner, "folder": SNAP_FOLDER}
    led.append(
        {
            "key": key,
            "provider": r["provider"],
            "owner": client.owner,
            "box": r["id"],
            "box_name": r.get("name"),
            "tail": tail,
            "created": iso(),
            "pending": True,
        }
    )
    req = {"id": r["id"], "labels": labels, "tail": tail}
    if not wait:
        req["start"] = True
    try:
        out = p.call("snapshot", req)
    except Exception as e:
        # a save may still have been made: the row stays (pending) so `snapshots` finds it by its tail
        led.append({"key": key, "note": "snapshot error (may exist): " + keys.scrub(str(e))[:300]})
        raise
    sid = str(out.get("snapshot") or "")
    if not sid:
        led.mark_deleted(key, note="snapshot answered no id")
        raise ProviderError(f"{r['provider']} snapshot answered no id", "other")
    ready = out.get("ready", True) is not False
    led.append({"key": key, "snapshot": sid, "pending": False, "ready": ready})
    return {
        "key": key,
        "provider": r["provider"],
        "snapshot": sid,
        "box": r["id"],
        "ready": ready,
        "hint": "" if ready else f"still saving: `{CLI} snapshots -p {r['provider']}` shows when it is active",
    }


def _own_rows(client: Client, provider: str | None = None) -> list[dict]:
    return [
        x
        for x in snap_ledger(client).rows()
        if x.get("owner") == client.owner and (not provider or x.get("provider") == provider)
    ]


def snapshots(client: Client, provider: str | None = None) -> dict:
    """Own snapshots: ledger rows, matched with what each provider lists under our install label."""
    rows = _own_rows(client, provider)
    names = sorted({x["provider"] for x in rows} | ({provider} if provider else set()))
    if provider:
        need_op(client, provider, "snapshot", "snapshot")
    live: dict[str, list[dict] | None] = {}
    errors = []
    for n in names:
        try:
            caps = client.registry.capabilities(n)
            if "snapshot" not in caps.ops:
                continue
            got = client.registry.provider(n).call("list", {"snapshots": True, "labels": {"install": client.owner}})
            live[n] = got.get("snapshots") if "snapshots" in got else None  # None: the provider cannot list them
        except Exception as e:  # noqa: BLE001
            errors.append({"provider": n, "error": keys.scrub(str(e))})
    led = snap_ledger(client)
    out, seen = [], set()
    for x in rows:
        listed = live.get(x["provider"])
        hit = None
        if listed is not None:
            for s in listed:
                if (x.get("snapshot") and s.get("name") == x["snapshot"]) or (
                    not x.get("snapshot") and (s.get("labels") or {}).get("tail") == x.get("tail")
                ):
                    hit = s
                    break
        if hit and not x.get("snapshot"):  # a save whose answer was lost: its tail found it
            led.append({"key": x["key"], "snapshot": hit["name"], "pending": False})
            x = {**x, "snapshot": hit["name"], "pending": False}
        if hit:
            state = hit.get("state") or "active"
        elif not x.get("snapshot"):
            state = "pending"  # the save never answered an id and no list shows its tail (yet)
        elif listed is not None:
            state = "not listed"
        else:  # the provider cannot list snapshots: the ledger's word
            state = "saving" if x.get("ready") is False else "active"
        if hit and state == "active" and x.get("ready") is False:
            led.append({"key": x["key"], "ready": True})
        if x.get("snapshot"):
            seen.add((x["provider"], x["snapshot"]))
        out.append(
            {
                "key": x["key"],
                "provider": x["provider"],
                "snapshot": x.get("snapshot"),
                "box": x.get("box"),
                "box_name": x.get("box_name"),
                "created": x.get("created"),
                "state": state,
                "mine": True,
            }
        )
    # listed under our install label but not in this ledger (another state dir of the same owner id, or lost)
    for n, listed in live.items():
        for s in listed or []:
            if (n, s.get("name")) in seen or not _install_ok(s.get("labels") or {}, client.owner):
                continue
            if (s.get("labels") or {}).get("folder") not in (SNAP_FOLDER, _id8(SNAP_FOLDER)):
                continue
            out.append(
                {
                    "provider": n,
                    "snapshot": s.get("name"),
                    "created": s.get("created"),
                    "state": s.get("state") or "",
                    "mine": False,
                    "note": "labelled as this install's but not in its snapshot ledger: read-only",
                }
            )
    res: dict = {"snapshots": out}
    if errors:
        res["errors"] = errors
    return res


def snapshot_rm(client: Client, provider: str, snapshot_id: str, dry_run: bool = False) -> dict:
    if not provider:
        raise Refused("snapshot-rm needs -p NAME (the provider the snapshot lives on)")
    caps = need_op(client, provider, "drop_snapshot", "drop a snapshot")
    hits = [x for x in _own_rows(client, provider) if snapshot_id in (x.get("snapshot"), x.get("key"))]
    if not hits:
        raise Refused(
            f"{snapshot_id}: not a snapshot made by this install on {provider} "
            f"(not in {snap_ledger(client).path}); foreign snapshots are never dropped"
        )
    x = hits[0]
    sid = str(x.get("snapshot") or "")
    if not sid:
        raise Refused(f"{snapshot_id}: the save never answered an id; run `{CLI} snapshots` to resolve it")
    p = client.registry.provider(provider)
    if caps.labels:  # the provider names its snapshots with our install label: a mismatch is foreign
        got = p.call("list", {"snapshots": True, "labels": {}})
        for s in got.get("snapshots") or []:
            if s.get("name") == sid and not _install_ok(s.get("labels") or {}, client.owner):
                raise Refused(f"{sid}: live labels say another install made it (not touched)")
    item = {"key": x["key"], "provider": provider, "snapshot": sid}
    if dry_run:
        return {**item, "would": "drop", "dry_run": True}
    try:
        p.call("drop_snapshot", {"snapshot": sid})
    except ProviderError as e:
        if e.kind != "gone":
            raise
    snap_ledger(client).mark_deleted(x["key"], note="dropped")
    return {**item, "state": "dropped", "dry_run": False}


def snapshot_provider(client: Client, snapshot_id: str, provider: str | None) -> str:
    """The provider a create --from goes to: -p as given, else the one our snapshot ledger names."""
    hits = [x for x in _own_rows(client) if snapshot_id in (x.get("snapshot"), x.get("key"))]
    if provider:
        if hits and all(x["provider"] != provider for x in hits):
            raise Refused(f"snapshot {snapshot_id} was made on {hits[0]['provider']}, not {provider}")
        return provider
    if not hits:
        raise Refused(f"--from {snapshot_id}: not a snapshot of this install's ledger; name the provider with -p")
    if len({x["provider"] for x in hits}) > 1:
        raise Refused(f"--from {snapshot_id}: on more than one provider, name one with -p")
    return hits[0]["provider"]


def snapshot_id(client: Client, snapshot_ref: str) -> str:
    """A snapshot key of ours (s:...) as the provider's id; anything else as given."""
    for x in _own_rows(client):
        if snapshot_ref == x.get("key") and x.get("snapshot"):
            return str(x["snapshot"])
    return snapshot_ref


# ------------------------------------------------------------ pause, resume


def pause(client: Client, target: str) -> dict:
    r, p, caps = _live_box(client, target, "pause", "pause a box")
    if r.get("paused"):
        return {**_box(client, r), "state": "paused", "note": "already paused"}
    p.call("pause", {"id": r["id"]})
    client.ledger.append({"key": r["key"], "paused": iso()})
    if r.get("expires") and caps.native_ttl:  # the provider's clock may stop while paused: the reaper still ends it
        client.spawn_reaper(r["key"], r["provider"])
    return {**_box(client, r), "state": "paused"}


def resume(client: Client, target: str) -> dict:
    r, p, _caps = _live_box(client, target, "resume", "resume a box")
    exp = parse_ts(r.get("expires"))
    left = 0
    if exp:
        left = int((exp - now()).total_seconds())
        if left <= 0:
            raise Refused(f"{r['id']}: past its TTL, not resumed (`{CLI} reap` deletes it)")
    req = {"id": r["id"]}
    if left:
        req["life_s"] = max(60, left)  # the provider ends the box when the ledger says
    p.call("resume", req)
    client.ledger.append({"key": r["key"], "paused": None})
    return {**_box(client, r), "state": "running"}


def _box(client: Client, r: dict) -> dict:
    from .core import public_row

    return public_row(client.ledger.get(r["key"]) or r)


# ------------------------------------------------------------ url, network


def url(client: Client, target: str, port: int, show_token: bool = False) -> dict:
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise Refused(f"port {port!r}: want a number 1..65535") from None
    if not 0 < port < 65536:
        raise Refused(f"port {port}: want 1..65535")
    r, p, _caps = _live_box(client, target, "url", "give a public URL")
    from .core import _clean_access

    raw = str(p.call("url", {"id": r["id"], "port": port}).get("url") or "")
    if not raw:
        raise ProviderError(f"{r['provider']} url answered no url", "other")
    for k in sorted(keys._KNOWN, key=len, reverse=True):  # an account key never shows, even with --show-token
        raw = raw.replace(k, "<secret>")
    clean = _clean_access("url", raw)  # minus tokens in the query or user part, token shapes masked
    out = {"id": r["id"], "provider": r["provider"], "port": port, "url": clean}
    if clean != raw:  # the provider's URL carries a token (query or user part) it needs to work
        out["token_needed"] = True
        if show_token:
            out["url"] = raw
        else:
            out["hint"] = "this URL needs its token to work: --show-token prints it (anyone with it gets in)"
    return out


def net(client: Client, target: str, mode: str, hosts: list[str] | None = None) -> dict:
    if mode not in NETWORK_MODES:
        raise ProviderError(f"network {mode!r}: none, package or open", "bad_request")
    if hosts and mode != "package":
        raise Refused("--host only goes with network package")
    r, p, caps = _live_box(client, target, "network", "change a running box's network")
    if mode not in caps.network:
        raise ProviderError(
            f"provider {r['provider']} cannot enforce network {mode!r} (enforced: {', '.join(caps.network)})",
            "unsupported",
        )
    p.call("network", {"id": r["id"], "network": mode, "hosts": list(hosts or [])})
    client.ledger.append({"key": r["key"], "network": mode, "hosts": list(hosts or [])})
    return {**_box(client, r), "network": mode}
