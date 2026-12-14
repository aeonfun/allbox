"""Client: the one entry point the CLI, the MCP server and library users share.

Every method returns plain JSON-able dicts. Safety lives here: owner labels on every box,
refuse foreign boxes, TTL + reaper, cost cap. See docs/SPEC.md.
"""

from __future__ import annotations

import os
import secrets as pysecrets
import shutil
import subprocess
import sys
from datetime import timedelta
from urllib.parse import urlsplit, urlunsplit

from . import CLI, ENV, config, guard, keys
from . import fallback as _fallback
from . import proxy as egress
from .contract import OutputFn, ProviderError, classify
from .guard import CostRefused, Refused
from .ledger import Ledger, iso, new_key, now, parse_ts
from .registry import Registry
from .router import Candidate, Requirements, route

NO_REAPER_ENV = f"{ENV}_NO_REAPER"

# create error kinds that mean the provider made no box (the row can close); any other kind keeps it pending
# provider SDKs whose extra installs nothing below this Python (pyproject markers): doctor names the real fix
_PY_MIN = {"e2b": (3, 11)}
PRE_CREATE_KINDS = ("auth", "credit", "quota", "size", "image", "bad_request", "unsupported", "rate")


def _clean_access(field: str, value: str) -> str:
    """url/ssh/host from a create answer, minus anything that grants access (tokens in query or user part)."""
    value = keys.scrub(value)
    if field == "url":
        u = urlsplit(value)
        if u.scheme and u.netloc:
            return urlunsplit((u.scheme, u.netloc.rpartition("@")[2], u.path, "", ""))
        return value
    if field == "ssh":
        parts = []
        for w in value.split():
            user, at, host = w.rpartition("@")
            if at and (len(user) > 16 or "<secret>" in user):  # a token used as the ssh user
                w = "<token>@" + host
            parts.append(w)
        return " ".join(parts)
    return value


def _hours(a, b) -> float:
    return max(0.0, (b - a).total_seconds() / 3600)


def cost_fields(row: dict, until=None) -> dict:
    """Run time and estimated spend so far (list price x time up to deleted or now)."""
    start = parse_ts(row.get("created"))
    if not start:
        return {"run_h": 0.0, "usd": 0.0}
    end = parse_ts(row.get("deleted")) or until or now()
    h = _hours(start, end)
    return {"run_h": round(h, 4), "usd": round(h * float(row.get("rate_usd_h") or 0), 4)}


def expired(row: dict) -> bool:
    exp = parse_ts(row.get("expires"))
    return bool(exp and exp <= now() and not row.get("deleted"))


def public_row(row: dict) -> dict:
    out = {
        k: row.get(k)
        for k in (
            "key",
            "provider",
            "id",
            "name",
            "created",
            "expires",
            "network",
            "cpu",
            "mem_gib",
            "disk_gib",
            "rate_usd_h",
            "max_usd",
            "labels",
            "deleted",
            "note",
            "pending",
            "reaper_pid",
            "orphan",
            "unknown",
            "reap_error",
            "reap_failed_at",
            "paused",
            "from",
            "proxy",
        )
    }
    out = {k: v for k, v in out.items() if v not in (None, "", {})}
    out["expired"] = expired(row)
    out.update(cost_fields(row))
    return out


class Client:
    def __init__(self, registry: Registry | None = None, ledger: Ledger | None = None, cfg: dict | None = None):
        self.registry = registry or Registry(cfg)
        self.cfg = self.registry.cfg
        self.ledger = ledger or Ledger()
        self.owner = config.owner_id()

    # ------------------------------------------------------------ lookups

    def resolve(self, target: str) -> dict:
        """The one live ledger row of ours for target (key, id or name). Refuses anything else."""
        hits = [r for r in self.ledger.find(target) if r.get("owner") == self.owner]
        if not hits:
            raise Refused(f"{target}: not created by this install (not in the ledger {self.ledger.path})")
        if len(hits) > 1:
            raise Refused(f"{target}: matches {len(hits)} ledger rows, use the key or id")
        r = hits[0]
        if not r.get("id"):
            raise Refused(f"{target}: create never finished (pending); run `allbox ls` to resolve it")
        return r

    def candidates(self) -> list[Candidate]:
        out = []
        for n in self.registry.names():
            try:
                caps = self.registry.capabilities(n)
            except Exception:  # noqa: BLE001 - a broken plug-in is left out of routing
                continue
            stub = bool(getattr(self.registry.bare(n), "stub", False))
            out.append(Candidate(n, caps, self.registry.key_present(n), self.registry.off(n), not stub))
        return out

    # ------------------------------------------------------------ providers, route, doctor

    def providers(self) -> list[dict]:
        out = []
        for n in self.registry.names():
            row = {"name": n, "source": self.registry.source(n), "off": self.registry.off(n)}
            try:
                caps = self.registry.capabilities(n)
                row["key_present"] = self.registry.key_present(n)
                row["capabilities"] = caps.to_json()
                row["implemented"] = not getattr(self.registry.bare(n), "stub", False)
            except Exception as e:  # noqa: BLE001
                row["error"] = keys.scrub(str(e))
            out.append(row)
        return out

    def route(self, req: Requirements) -> dict:
        if req.max_usd is None:
            req.max_usd = config.max_usd(self.cfg)
        out = route(self.candidates(), req)
        out["fallback"] = {"order": _fallback.order(out, self.cfg), **_fallback.settings(self.cfg)}
        return out

    def doctor(self) -> list[dict]:
        out = []
        for n in self.registry.names():
            row: dict = {"name": n, "source": self.registry.source(n)}
            try:
                caps = self.registry.capabilities(n)
            except Exception as e:  # noqa: BLE001
                out.append({**row, "ok": False, "problems": [keys.scrub(str(e))]})
                continue
            problems, checks = [], []
            if caps.auth == "key":
                present = self.registry.key_present(n)
                checks.append({"check": "key " + ("/".join(caps.key_env) or "config"), "ok": present})
                if not present:
                    problems.append("no key: set " + (" or ".join(caps.key_env) or "providers." + n + ".key"))
            for need in caps.needs:
                kind, _, what = need.partition(":")
                if kind == "bin":
                    ok = shutil.which(what) is not None
                elif kind == "py":
                    import importlib.util

                    ok = importlib.util.find_spec(what) is not None
                else:
                    ok = True
                checks.append({"check": need, "ok": ok})
                if not ok:
                    hint = (
                        f"pip install '{_dist()}[{caps.extra}]'" if kind == "py" and caps.extra else f"install {what}"
                    )
                    low = _PY_MIN.get(what) if kind == "py" else None
                    if low and sys.version_info < low:  # the extra installs nothing on this Python: say why
                        hint = f"the {what} SDK needs Python {low[0]}.{low[1]}+; reinstall allbox under a newer Python"
                    problems.append(f"missing {need} ({hint})")
            stub = getattr(self.registry.bare(n), "stub", False)
            if stub:
                problems.append("provider not implemented yet (stub)")
            out.append({**row, "ok": not problems, "checks": checks, "problems": problems})
        return out

    # ------------------------------------------------------------ create

    def create(
        self,
        provider: str | None = None,
        cpu: float = 1,
        mem_gib: float = 1,
        disk_gib: float = 0,
        network: str = "open",
        image: str = "",
        arch: str = "",
        ttl_min: float | None = None,
        keep: bool = False,
        max_usd: float | None = None,
        name: str = "",
        labels: dict | None = None,
        hosts: list[str] | None = None,
        dry_run: bool = False,
        spawn_reaper: bool = True,
        fallback: list[str] | None = None,
        no_fallback: bool = False,
        _attempt: dict | None = None,
        from_snapshot: str = "",
        proxy: str = "",
        creds: list[str] | None = None,
    ) -> dict:
        if from_snapshot and _attempt is None:  # a snapshot of ours goes to the provider that made it; else -p
            from . import ops

            if fallback:
                raise Refused("--from pins the provider that holds the snapshot: drop --fallback")
            no_fallback = True  # the snapshot lives on one provider: never try another

            provider = ops.snapshot_provider(self, from_snapshot, provider)
            ops.need_op(self, provider, "snapshot", "start a box from a snapshot")
            from_snapshot = ops.snapshot_id(self, from_snapshot)
        if keep and ttl_min not in (None, 0):
            raise Refused("--keep means no auto-delete: drop --ttl (or pass --ttl 0) to keep a box")
        if keep:
            ttl = 0.0
        else:
            ttl = config.default_ttl_min(self.cfg) if ttl_min is None else float(ttl_min)
        cap = config.max_usd(self.cfg) if max_usd is None else float(max_usd)
        user_labels = {str(k): str(v) for k, v in (labels or {}).items()}
        guard.check_labels(user_labels)
        px = egress.prepare(self.cfg, proxy, creds, network, keep)  # egress proxy ask: refused before any box
        if _attempt is None:  # the outer call: one create per attempt, with fallback (allbox/fallback.py)
            kw = {
                "cpu": cpu,
                "mem_gib": mem_gib,
                "disk_gib": disk_gib,
                "network": network,
                "image": image,
                "arch": arch,
                "ttl_min": ttl_min,
                "keep": keep,
                "max_usd": max_usd,
                "name": name,
                "labels": labels,
                "hosts": hosts,
                "dry_run": dry_run,
                "spawn_reaper": spawn_reaper,
                "proxy": proxy,
                "creds": creds,
                "from_snapshot": from_snapshot,
            }
            req = Requirements(
                cpu=cpu,
                mem_gib=mem_gib,
                disk_gib=disk_gib,
                network=network,
                arch=arch,
                ttl_min=ttl,
                image=bool(image),
                max_usd=cap,
            )
            return _fallback.run(self, provider, fallback, no_fallback, req, kw)
        if px and px["allow_host"]:
            hosts = [*(hosts or []), px["allow_host"]]
        routed = None
        if not provider:
            routed = self.route(
                Requirements(
                    cpu=cpu,
                    mem_gib=mem_gib,
                    disk_gib=disk_gib,
                    network=network,
                    arch=arch,
                    ttl_min=ttl,
                    image=bool(image),
                    max_usd=cap,
                )
            )
            provider = routed["pick"]
            if not provider:
                raise Refused(
                    "no provider fits: " + "; ".join(f"{x['name']}: {', '.join(x['why'])}" for x in routed["excluded"])
                )
        if self.registry.off(provider):
            raise Refused(f"{provider} is off in config")
        caps = self.registry.capabilities(provider)
        if network not in caps.network:
            raise ProviderError(
                f"{provider} cannot enforce network {network!r} (enforced: {', '.join(caps.network)})", "unsupported"
            )
        if arch and arch not in caps.arch:
            raise ProviderError(f"{provider} has no {arch} boxes (has {', '.join(caps.arch)})", "unsupported")
        guard.check_size(caps, cpu, mem_gib, disk_gib)
        life_s = guard.check_ttl(caps, ttl, keep)
        rate_h = guard.rate(caps, cpu, mem_gib, disk_gib)
        est = guard.check_cost(rate_h, ttl, cap)
        name = name or f"{guard.MARK_LABEL}-{pysecrets.token_hex(4)}"
        if any(r.get("name") == name for r in self.ledger.rows()):
            raise Refused(f"name {name!r} is already a live box of this install: pick another")
        ref = pysecrets.token_hex(8)
        all_labels = {**user_labels, **guard.owner_labels(self.owner, ref)}
        req = {
            "name": name,
            "cpu": cpu,
            "mem_gib": mem_gib,
            "disk_gib": disk_gib,
            "network": network,
            "image": image,
            "arch": arch,
            "life_s": life_s or caps.max_life_s or 0,
            "labels": all_labels,
            "hosts": list(hosts or []),
        }
        if from_snapshot:
            req["from"] = from_snapshot
        plan = {
            "provider": provider,
            "request": {**req, "labels": {**all_labels, guard.REF_LABEL: "<random>"}},
            "ttl_min": ttl or None,
            "keep": keep,
            "rate_usd_h": round(rate_h, 5),
            "est_usd": round(est, 4),
            "max_usd": cap,
        }
        if routed:
            plan["route"] = routed
        if px:
            plan["proxy"] = {"url": px["url"], "hosts": px["hosts"], "env": egress.env_names(px["hosts"])}
        if dry_run:
            return {"dry_run": True, **plan}
        p = self.registry.provider(provider)
        key = new_key()
        created = now()
        expires = None if ttl == 0 else iso(created + timedelta(minutes=ttl))
        self.ledger.append(
            {
                "key": key,
                "provider": provider,
                "id": None,
                "name": name,
                "owner": self.owner,
                "ref": ref,
                "labels": user_labels,
                "created": iso(created),
                "expires": expires,
                "network": network,
                "cpu": cpu,
                "mem_gib": mem_gib,
                "disk_gib": disk_gib,
                "rate_usd_h": round(rate_h, 6),
                "max_usd": cap,
                "max_total_usd": config.max_total_usd(self.cfg, cap),
                "pending": True,
                **({"from": from_snapshot} if from_snapshot else {}),
            }
        )
        _attempt["called"] = True
        try:
            out = p.call("create", req)
        except Exception as e:
            self._create_failed(key, e)
            raise
        if not out.get("id"):
            self.ledger.mark_deleted(key, note="create answered no id")
            raise ProviderError(f"{provider} create answered no id", "other")
        upd = {"key": key, "id": str(out["id"]), "pending": False}
        for k in ("cpu", "mem_gib", "disk_gib"):
            if out.get(k):
                upd[k] = out[k]
        if any(k in out for k in ("cpu", "mem_gib", "disk_gib")):
            upd["rate_usd_h"] = round(
                guard.rate(
                    caps,
                    float(out.get("cpu") or cpu),
                    float(out.get("mem_gib") or mem_gib),
                    float(out.get("disk_gib") or disk_gib),
                ),
                6,
            )
        for k in ("url", "ssh", "host"):
            if out.get(k):
                upd[k] = _clean_access(k, str(out[k]))
        if px:  # the box token: its hosts only, ends with the TTL
            upd["proxy"] = {"url": px["url"], "hosts": px["hosts"]}
            upd["proxy_token"] = egress.mint(
                px["secret"], key, upd["id"], px["hosts"], parse_ts(expires).timestamp()
            )  # fmt: skip
        self.ledger.append(upd)
        if upd.get("rate_usd_h", rate_h) > rate_h:
            # the provider gave a bigger (dearer) box than asked: the cap must still hold
            try:
                guard.check_cost(upd["rate_usd_h"], ttl, cap)
            except CostRefused as e:
                row = self.ledger.get(key) or {}
                try:
                    self._remove(row, note="over the cost cap at the size given")
                except Exception as de:  # noqa: BLE001 - keep the row live so reap retries
                    raise CostRefused(
                        f"{e}; the box could not be deleted ({keys.scrub(str(de))}): run `allbox reap`"
                    ) from None
                raise CostRefused(f"{provider} gave a bigger box than asked and it was deleted: {e}") from None
        row = self.ledger.get(key) or {}
        if spawn_reaper and expires and not caps.native_ttl:
            pid = self.spawn_reaper(key, provider)
            if pid:
                row = self.ledger.get(key) or row
        return public_row(row)

    def _create_failed(self, key: str, e: BaseException) -> None:
        """A failed create: close the row only when no box can exist; else keep it so ls/reap find the box."""
        note = keys.scrub(str(e))[:300]
        box_id = getattr(e, "box_id", None)
        if box_id:  # the provider made a box and could not clean it up: a live orphan row, reap deletes it
            self.ledger.append(
                {
                    "key": key,
                    "id": str(box_id),
                    "pending": False,
                    "orphan": True,
                    "expires": iso(now()),
                    "note": "create failed, box left: " + note,
                }
            )
            return
        kind = e.kind if isinstance(e, ProviderError) else classify(e)
        if kind in PRE_CREATE_KINDS or _fallback.clear_outage(e):
            self.ledger.mark_deleted(key, note="create failed: " + note)
        else:  # outage, transfer, other: a box may exist; the pending row lets ls find it by its ref label
            self.ledger.append({"key": key, "note": "create error (box may exist): " + note})

    # ------------------------------------------------------------ use

    def exec(
        self,
        target: str,
        cmd: str,
        cwd: str = "",
        env: dict | None = None,
        timeout_s: float = 600,
        on_output: OutputFn | None = None,
    ) -> dict:
        r = self.resolve(target)
        p = self.registry.provider(r["provider"])
        req = {
            "id": r["id"],
            "cmd": cmd,
            "cwd": cwd or "",
            "env": {
                **(egress.box_env(r["proxy"]["url"], r["proxy_token"], r["proxy"]["hosts"]) if r.get("proxy") else {}),
                **{str(k): str(v) for k, v in (env or {}).items()},
            },
            "timeout_s": timeout_s,
        }
        out = p.call("exec", req, on_output=on_output)
        return {"exit": int(out.get("exit", 1)), "stdout": out.get("stdout", ""), "stderr": out.get("stderr", "")}

    def put(self, target: str, local: str, remote: str, skip: list[str] | None = None) -> dict:
        r = self.resolve(target)
        req = {"id": r["id"], "local": os.path.abspath(local), "remote": remote}
        if skip:
            req["skip"] = list(skip)
        self.registry.provider(r["provider"]).call("put", req)
        return {"ok": True, "id": r["id"], "local": req["local"], "remote": remote}

    def get(self, target: str, remote: str, local: str) -> dict:
        r = self.resolve(target)
        req = {"id": r["id"], "remote": remote, "local": os.path.abspath(local)}
        self.registry.provider(r["provider"]).call("get", req)
        return {"ok": True, "id": r["id"], "remote": remote, "local": req["local"]}

    def sync(
        self,
        src: str,
        dst: str,
        delete: bool = False,
        dry_run: bool = False,
        skip: list[str] | None = None,
        gitignore: bool = True,
    ) -> dict:
        """One-way sync of changed files between a local folder and a box folder (or two boxes): exec + put + get.
        An endpoint is a local path or BOX:/abs/path. See allbox/sync.py."""
        from . import sync as _sync

        return _sync.sync(self, src, dst, delete=delete, dry_run=dry_run, skip=skip, gitignore=gitignore)

    # ------------------------------------------------------------ list, remove, extend, cost

    def _resolve_pending(self) -> None:
        """Rows whose create never wrote an id: find the box by its ref label, else give up after an hour."""
        for r in self.ledger.rows():
            if r.get("id") or r.get("owner") != self.owner:
                continue
            try:
                caps = self.registry.capabilities(r["provider"])
                if caps.labels and self.registry.key_present(r["provider"]):
                    p = self.registry.provider(r["provider"])
                    boxes = p.call("list", {"labels": {guard.REF_LABEL: r.get("ref", "")}}).get("boxes") or []
                    if boxes:
                        self.ledger.append({"key": r["key"], "id": str(boxes[0]["id"]), "pending": False})
                        continue
                    created = parse_ts(r.get("created"))
                    if created and _hours(created, now()) > 1:  # the list proved no box carries the ref
                        self.ledger.mark_deleted(r["key"], note="pending create never made a box")
                    continue
            except Exception:  # noqa: BLE001 - list failed: try again next time
                continue
            # no labels (or no key): nothing proves the box is absent, so the row stays visible as unknown
            created = parse_ts(r.get("created"))
            if created and _hours(created, now()) > 1 and not r.get("unknown"):
                self.ledger.append(
                    {
                        "key": r["key"],
                        "unknown": True,
                        "note": f"create never finished; check the {r.get('provider')} console for a box named "
                        f"{r.get('name')!r}, delete it there, then `{CLI} rm {r['key']} --forget`",
                    }
                )

    def ls(self, all_boxes: bool = False, provider: str | None = None) -> dict:
        self._resolve_pending()
        mine = [
            r
            for r in self.ledger.rows()
            if r.get("owner") == self.owner and (not provider or r.get("provider") == provider)
        ]
        out: dict = {"boxes": [public_row(r) for r in mine]}
        out["expired"] = sum(1 for b in out["boxes"] if b["expired"])
        out["reap_failed"] = sum(1 for b in out["boxes"] if b["expired"] and b.get("reap_error"))
        out["unknown"] = sum(1 for b in out["boxes"] if b.get("unknown"))
        if all_boxes:
            ids = {(r.get("provider"), r.get("id")) for r in mine}
            others, errors = [], []
            for n in self.registry.names():
                if provider and n != provider:
                    continue
                if self.registry.off(n) or not self.registry.key_present(n):
                    continue
                try:
                    boxes = self.registry.provider(n).call("list", {}).get("boxes") or []
                except Exception as e:  # noqa: BLE001
                    errors.append({"provider": n, "error": keys.scrub(str(e))})
                    continue
                for b in boxes:
                    if (n, str(b.get("id"))) in ids:
                        continue
                    others.append(
                        {
                            "provider": n,
                            "id": b.get("id"),
                            "labels": b.get("labels") or {},
                            "created": b.get("created"),
                            "mine": False,
                            "read_only": True,
                        }
                    )
            out["foreign"] = others
            if errors:
                out["errors"] = errors
        return out

    def rm(
        self,
        targets: list[str] | str | None = None,
        mine: bool = False,
        dry_run: bool = False,
        provider: str | None = None,
        forget: bool = False,
    ) -> dict:
        if isinstance(targets, str):  # rm("demo") is one box, never the letters of its name
            targets = [targets]
        if forget:
            return self._forget(targets or [], dry_run=dry_run)
        if mine:
            rows = [
                r
                for r in self.ledger.rows()
                if r.get("owner") == self.owner and r.get("id") and (not provider or r.get("provider") == provider)
            ]
        else:
            if not targets:
                raise Refused("name boxes to remove, or pass --mine")
            rows = [self.resolve(t) for t in targets]  # one foreign target refuses the whole list, before any delete
        done, errors = [], []
        for r in rows:  # one failure does not stop the rest
            try:
                done.append(self._remove(r, dry_run=dry_run))
            except Refused as e:
                errors.append({"key": r["key"], "id": r.get("id"), "refused": str(e)})
            except Exception as e:  # noqa: BLE001
                errors.append({"key": r["key"], "id": r.get("id"), "error": keys.scrub(str(e))})
        if errors and not done and all("refused" in x for x in errors):
            raise Refused("; ".join(x["refused"] for x in errors))  # nothing touched: a plain refusal (exit 2)
        return {"removed": done, "errors": errors, "dry_run": dry_run}

    def _forget(self, targets: list[str], dry_run: bool = False) -> dict:
        """Close rows whose create never finished and that no list can find (unknown), by key only."""
        rows = []
        for t in targets:
            hits = [
                r for r in self.ledger.rows() if r.get("key") == t and r.get("owner") == self.owner and not r.get("id")
            ]
            if not hits:
                raise Refused(f"{t}: --forget takes the key of one of your pending rows (see `{CLI} ls`)")
            rows.append(hits[0])
        if not dry_run:
            for r in rows:
                self.ledger.mark_deleted(r["key"], note="pending row forgotten by the user")
        return {"forgotten": [r["key"] for r in rows], "removed": [], "errors": [], "dry_run": dry_run}

    def _remove(self, r: dict, dry_run: bool = False, note: str = "removed") -> dict:
        p = self.registry.provider(r["provider"])
        caps = self.registry.capabilities(r["provider"])
        state = guard.verify_live(p, caps, r, self.owner)
        item = {"key": r["key"], "provider": r["provider"], "id": r["id"], "name": r.get("name"), **cost_fields(r)}
        if dry_run:
            return {**item, "would": "delete" if state == "ok" else "delete (not in the provider's list)"}
        # not in the list is not proof it is gone (stopped boxes, pages): destroy anyway, gone = success
        try:
            p.call("destroy", {"id": r["id"]})
        except ProviderError as e:
            if e.kind != "gone":
                raise
        self.ledger.mark_deleted(r["key"], note=note if state == "ok" else "gone")
        return {**item, "state": "deleted" if state == "ok" else "gone"}

    def extend(self, target: str, minutes: float = 0, keep: bool = False, max_usd: float | None = None) -> dict:
        r = self.resolve(target)
        caps = self.registry.capabilities(r["provider"])
        cap = config.max_usd(self.cfg) if max_usd is None else float(max_usd)
        if keep and r.get("proxy"):
            raise Refused("this box has a proxy token, which ends with the box: --keep is refused")
        px_secret = (
            egress.secret_from(str((self.cfg.get("proxy") or {}).get("secret") or "")) if r.get("proxy") else b""
        )
        life_s = guard.check_ttl(caps, 0 if keep else float(minutes), keep)
        # the new window counts from now; the box's age counts against a provider's max life
        if life_s is not None and caps.max_life_s is not None:
            age = (now() - parse_ts(r["created"])).total_seconds()
            if age + life_s > caps.max_life_s:
                raise Refused(
                    f"{caps.name} ends a box {caps.max_life_s // 60} min after create; "
                    f"this box is {age / 60:.0f} min old"
                )
        rate_h = float(r.get("rate_usd_h") or 0)
        est = guard.check_cost(rate_h, 0 if keep else float(minutes), cap)
        # the total across extends: spend so far + this window stays under the box's total cap
        total_cap = float(r.get("max_total_usd") or config.max_total_usd(self.cfg, r.get("max_usd") or cap))
        if max_usd is not None:
            total_cap = max(total_cap, config.max_total_usd(self.cfg, cap))
        spent = cost_fields(r)["usd"]
        if spent + est > total_cap:
            raise CostRefused(
                f"total cap: this box has spent ~${spent:.2f}; + ${est:.2f} for this window is over its total "
                f"${total_cap:g} (config max_total_usd, default {config.TOTAL_CAP_FACTOR} x the create cap)"
            )
        p = self.registry.provider(r["provider"])
        guard.verify_live(p, caps, r, self.owner)
        if "extend" in caps.ops:
            p.call("extend", {"id": r["id"], "life_s": life_s or 0})
        elif caps.native_ttl:
            raise ProviderError(f"{caps.name} sets the box's life at create and cannot extend it", "unsupported")
        expires = None if life_s is None else iso(now() + timedelta(seconds=life_s))
        upd = {"key": r["key"], "expires": expires, "max_usd": cap, "max_total_usd": total_cap}
        if px_secret and expires:  # a new box token for the new window
            upd["proxy_token"] = egress.mint(
                px_secret, r["key"], r["id"], r["proxy"]["hosts"], parse_ts(expires).timestamp()
            )  # fmt: skip
        self.ledger.append(upd)
        if expires and not caps.native_ttl:
            self.spawn_reaper(r["key"], r["provider"])
        row = self.ledger.get(r["key"]) or r
        return {**public_row(row), "est_usd_window": round(est, 4)}

    def cost(self, target: str | None = None, include_deleted: bool = False) -> dict:
        if target:
            rows = [self.resolve(target)]
        else:
            rows = [r for r in self.ledger.rows(include_deleted=include_deleted) if r.get("owner") == self.owner]
        items = []
        for r in rows:
            exp = parse_ts(r.get("expires"))
            c = cost_fields(r)
            proj = None
            if exp and not r.get("deleted"):
                proj = round(_hours(parse_ts(r["created"]), exp) * float(r.get("rate_usd_h") or 0), 4)
            items.append(
                {
                    "key": r["key"],
                    "provider": r.get("provider"),
                    "id": r.get("id"),
                    "name": r.get("name"),
                    "rate_usd_h": r.get("rate_usd_h"),
                    **c,
                    "projected_usd_to_ttl": proj,
                    "deleted": r.get("deleted"),
                }
            )
        return {
            "boxes": items,
            "total_usd": round(sum(i["usd"] for i in items), 4),
            "note": "list-price estimate from the ledger, not a bill",
        }

    # ------------------------------------------------------------ optional ops (ops.py)

    def snapshot(self, target: str, wait: bool = True) -> dict:
        from . import ops

        return ops.snapshot(self, target, wait=wait)

    def snapshots(self, provider: str | None = None) -> dict:
        from . import ops

        return ops.snapshots(self, provider)

    def snapshot_rm(self, provider: str, snapshot: str, dry_run: bool = False) -> dict:
        from . import ops

        return ops.snapshot_rm(self, provider, snapshot, dry_run=dry_run)

    def pause(self, target: str) -> dict:
        from . import ops

        return ops.pause(self, target)

    def resume(self, target: str) -> dict:
        from . import ops

        return ops.resume(self, target)

    def url(self, target: str, port: int, show_token: bool = False) -> dict:
        from . import ops

        return ops.url(self, target, port, show_token=show_token)

    def net(self, target: str, mode: str, hosts: list[str] | None = None) -> dict:
        from . import ops

        return ops.net(self, target, mode, hosts=hosts)

    # ------------------------------------------------------------ reaper

    def reap(self, dry_run: bool = False, key: str | None = None) -> dict:
        """Delete our own boxes past their TTL. Foreign boxes are never touched."""
        self._resolve_pending()
        out, errors = [], []
        for r in self.ledger.rows():
            if r.get("owner") != self.owner or not r.get("id") or not expired(r):
                continue
            if key and r["key"] != key:
                continue
            try:
                out.append(self._remove(r, dry_run=dry_run, note="TTL reached"))
            except Refused as e:
                errors.append({"key": r["key"], "id": r.get("id"), "refused": str(e)})
            except Exception as e:  # noqa: BLE001
                errors.append({"key": r["key"], "id": r.get("id"), "error": keys.scrub(str(e))})
            else:
                continue
            if not dry_run:  # ls flags a box past its TTL whose delete failed
                msg = errors[-1].get("error") or "refused: " + errors[-1]["refused"]
                self.ledger.append({"key": r["key"], "reap_error": msg[:300], "reap_failed_at": iso()})
        return {"reaped": out, "errors": errors, "dry_run": dry_run}

    def spawn_reaper(self, key: str, provider: str) -> int | None:
        """Detached process that deletes the box at its TTL. Its key goes over stdin, never argv or a file.

        A fresh token is written to the row before the process starts and handed to it over stdin; a reaper
        quits as soon as the row's token is not its own, so the newest one always wins (no pid race).
        """
        if os.environ.get(NO_REAPER_ENV):
            return None
        caps = self.registry.capabilities(provider)
        secret = self.registry.key(provider) if caps.auth == "key" else ""
        token = pysecrets.token_hex(8)
        self.ledger.append({"key": key, "reaper_token": token})
        sd = config.state_dir()
        log = open(sd / "reaper.log", "a")  # noqa: SIM115 - handed to the child
        env = {k: v for k, v in os.environ.items() if k not in caps.key_env}
        env["PYTHONSAFEPATH"] = "1"  # 3.11+: never import from the cwd
        p = subprocess.Popen(
            [sys.executable, "-m", "allbox.reaper", key],
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=log,
            start_new_session=True,
            env=env,
            cwd=sd,  # our own 0700 dir: a planted allbox/ in the caller's cwd is never imported
        )
        p.stdin.write((secret + "\n" + token + "\n").encode())
        p.stdin.close()
        log.close()
        self.ledger.append({"key": key, "reaper_pid": p.pid})
        return p.pid

    # ------------------------------------------------------------ background jobs (allbox/jobs.py, over exec)

    def start_job(self, target: str, cmd: str, cwd: str = "", env: dict | None = None, name: str = "") -> dict:
        from . import jobs

        return jobs.start(self, target, cmd, cwd=cwd, env=env, name=name)

    def jobs(self, target: str) -> dict:
        from . import jobs

        return {"jobs": jobs.jobs(self, target)}

    def job_status(self, target: str, job: str) -> dict:
        from . import jobs

        return jobs.status(self, target, job)

    def job_logs(
        self, target: str, job: str, offset: int = 0, tail: int = 0, stderr: bool = False, max_bytes: int = 0
    ) -> dict:
        from . import jobs

        return jobs.logs(self, target, job, offset=offset, tail=tail, stderr=stderr, max_bytes=max_bytes or jobs.CHUNK)

    def wait_job(self, target: str, job: str, timeout_s: float = 0) -> dict:
        from . import jobs

        return jobs.wait(self, target, job, timeout_s=timeout_s)

    def kill_job(self, target: str, job: str, signal: str = "TERM") -> dict:
        from . import jobs

        return jobs.kill(self, target, job, signal=signal)

    def write_job_stdin(self, target: str, job: str, data: str) -> dict:
        from . import jobs

        return jobs.write(self, target, job, data)

    def close_job_stdin(self, target: str, job: str) -> dict:
        from . import jobs

        return jobs.close_stdin(self, target, job)


def _dist() -> str:
    from . import NAME

    return NAME


__all__ = ["Client", "Refused", "CostRefused", "Requirements", "cost_fields", "public_row"]
