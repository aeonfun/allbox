"""The `allbox` command line. Every command takes --json (one JSON object on stdout).

Exit codes: 0 ok; 1 provider or other error; 2 refused by a guard (foreign box, TTL, bad label);
4 refused by the cost cap; 64 usage error. `allbox exec` exits with the command's own exit code.
"""

from __future__ import annotations

import argparse
import json
import sys

from . import CLI, NAME, __version__, fallback, jobs_cli, keys
from .contract import ProviderError
from .core import Client
from .guard import Refused
from .router import Requirements


class Usage(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):  # usage errors exit 64, so 2 stays "refused"
        raise Usage(message)


def kv(items: list[str] | None, what: str) -> dict:
    out = {}
    for it in items or []:
        if "=" not in it:
            raise Usage(f"{what} {it!r}: want K=V")
        k, _, v = it.partition("=")
        out[k] = v
    return out


def emit(args, obj, text: str | None = None) -> None:
    if args.json:
        sys.stdout.write(json.dumps(obj, indent=None, default=str) + "\n")
    elif text is not None:
        sys.stdout.write(text + ("\n" if text and not text.endswith("\n") else ""))


def _state(b: dict) -> str:
    if b.get("unknown"):
        return "UNKNOWN (create never finished)"
    if b.get("pending"):
        return "pending"
    if b["expired"] and b.get("reap_error"):
        return "EXPIRED, DELETE FAILED"
    if b.get("orphan"):
        return "ORPHAN (create failed)"
    if b.get("paused") and not b["expired"]:
        return "paused"
    return "EXPIRED" if b["expired"] else "live"


def _table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    w = [max(len(str(r[i])) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(str(c).ljust(w[i]) for i, c in enumerate(r)).rstrip() for r in rows)


def build() -> Parser:
    common = argparse.ArgumentParser(add_help=False)  # --json after the command too, never resetting one before it
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="one JSON object on stdout")
    p = Parser(prog=CLI, description=f"{NAME}: one safe CLI for many sandbox providers")
    p.add_argument("--json", action="store_true", help="one JSON object on stdout")
    p.add_argument("--version", action="version", version=f"{NAME} {__version__}")
    sub = p.add_subparsers(dest="cmd", parser_class=Parser)

    def add(name, help_):
        return sub.add_parser(name, help=help_, parents=[common])

    def size(sp):
        sp.add_argument("--cpu", type=float, default=1, help="vCPUs (default 1)")
        sp.add_argument("--mem", type=float, default=1, metavar="GIB", help="RAM GiB (default 1)")
        sp.add_argument("--disk", type=float, default=0, metavar="GIB", help="disk GiB (0 = provider default)")
        sp.add_argument(
            "--network",
            choices=["none", "package", "open"],
            default="open",
            help="none | package (registries only) | open (default); refused where not enforced",
        )
        sp.add_argument("--arch", choices=["x64", "arm64"], default="")
        sp.add_argument("--ttl", type=float, default=None, metavar="MIN", help="minutes until auto-delete (default 60)")
        sp.add_argument("--max-usd", type=float, default=None, help="cost cap for TTL x list price (default 5)")

    c = add("create", "create a box (labels it as yours, sets a TTL, checks the cost cap)")
    c.add_argument("--provider", "-p", help="provider name (default: `allbox route` pick)")
    size(c)
    c.add_argument("--image", default="", help="image or template (provider specific)")
    c.add_argument("--keep", action="store_true", help="no auto-delete (implies --ttl 0; bills until `allbox rm`)")
    c.add_argument("--name", default="")
    c.add_argument("--label", action="append", default=[], metavar="K=V")
    c.add_argument("--host", action="append", default=[], help="extra allowed host for --network package")
    c.add_argument("--dry-run", action="store_true", help="print the plan and price, create nothing")
    c.add_argument(
        "--fallback",
        default="",
        metavar="P2,P3",
        help="providers to try in this order when the first fails before making a box (with -p)",
    )
    c.add_argument("--no-fallback", action="store_true", help="never try another provider (retries still apply)")
    c.add_argument(
        "--from", dest="from_snapshot", default="", metavar="SNAPSHOT", help="start from a snapshot (yours, or with -p)"
    )
    c.add_argument(
        "--proxy", default="", metavar="URL", help="egress proxy URL (`allbox proxy serve`; config proxy.url)"
    )
    c.add_argument(
        "--cred", action="append", default=[], metavar="HOST[,HOST]", help="API host the box may call via the proxy"
    )

    e = add("exec", "run a command in a box; streams output, exits with its code")
    e.add_argument("target")
    e.add_argument("command", nargs="*", help="command; put it after -- when it has options")
    e.add_argument("--cwd", default="")
    e.add_argument("--env", action="append", default=[], metavar="K=V")
    e.add_argument("--timeout", type=float, default=600, help="seconds (default 600, 0 = none); exit 124 on timeout")

    pu = add("put", "copy a local file or directory into a box")
    pu.add_argument("target")
    pu.add_argument("local")
    pu.add_argument("remote")
    pu.add_argument("--skip", action="append", default=[], help="path inside a directory put to leave out")

    g = add("get", "copy a file or directory out of a box")
    g.add_argument("target")
    g.add_argument("remote")
    g.add_argument("local")

    ls = add("ls", "your boxes (expired ones flagged); --all also shows foreign boxes, read-only")
    ls.add_argument("--all", action="store_true")
    ls.add_argument("--provider", "-p")

    r = add("rm", "delete your boxes (a foreign target refuses the whole list)")
    r.add_argument("targets", nargs="*")
    r.add_argument("--mine", action="store_true", help="every live box of yours")
    r.add_argument("--provider", "-p", help="with --mine: only this provider")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument(
        "--forget", action="store_true", help="drop pending rows (by key) that no list can find; delete the box by hand"
    )

    x = add("extend", "new TTL from now (cost-checked again)")
    x.add_argument("target")
    x.add_argument("minutes", type=float, nargs="?", default=0)
    x.add_argument("--keep", action="store_true", help="drop the TTL (providers with no life cap only)")
    x.add_argument("--max-usd", type=float, default=None)

    co = add("cost", "spend so far per box (list price x run time) and total")
    co.add_argument("target", nargs="?")
    co.add_argument("--all", action="store_true", help="include deleted boxes")

    ro = add("route", "pick a provider for these requirements")
    size(ro)
    for f in ("gpu", "docker", "snapshots", "pause", "persistent", "image"):
        ro.add_argument(f"--{f}", action="store_true")
    ro.add_argument("--allow", action="append", default=[], help="allow a non-general provider (blacksmith, local)")

    add("providers", "every provider: capabilities, key present, implemented")
    rp = add("reap", "delete your boxes past their TTL (never foreign ones)")
    rp.add_argument("--dry-run", action="store_true")
    add("doctor", "check keys, CLIs and SDKs per provider")
    sn = add("snapshot", "save a snapshot of your box (recorded in the snapshot ledger)")
    sn.add_argument("target")
    sn.add_argument("--wait", action=argparse.BooleanOptionalAction, default=True, help="wait until saved (default)")
    sl = add("snapshots", "your snapshots (ledger + what the provider lists)")
    sl.add_argument("--provider", "-p")
    sr = add("snapshot-rm", "drop a snapshot this install made (never a foreign one)")
    sr.add_argument("snapshot")
    sr.add_argument("--provider", "-p", required=True)
    sr.add_argument("--dry-run", action="store_true")
    pa = add("pause", "pause your box (TTL keeps counting; the reaper still ends it)")
    pa.add_argument("target")
    rs = add("resume", "resume your paused box (ends at its TTL as before)")
    rs.add_argument("target")
    ur = add("url", "public URL of a port in your box (tokens hidden unless --show-token)")
    ur.add_argument("target")
    ur.add_argument("port", type=int)
    ur.add_argument("--show-token", action="store_true", help="print a URL that needs its token, token included")
    nt = add("net", "change your running box's network mode (read back by the provider)")
    nt.add_argument("target")
    nt.add_argument("mode", choices=["none", "package", "open"])
    nt.add_argument("--host", action="append", default=[], help="extra allowed host for package")
    jobs_cli.add_parsers(add)

    sy = add("sync", "one-way sync of changed files: local <-> BOX:/abs/path, or box to box")
    sy.add_argument("src", help="local folder or BOX:/abs/path")
    sy.add_argument("dst", help="local folder or BOX:/abs/path")
    sy.add_argument("--delete", action="store_true", help="remove destination files not in the source (never ignored)")
    sy.add_argument("--dry-run", action="store_true", help="print the plan, move nothing")
    sy.add_argument("--watch", action="store_true", help="sync again on change (polls every 2 s); Ctrl-C stops")
    sy.add_argument("--skip", action="append", default=[], metavar="PATH", help="relative path to leave out")
    sy.add_argument("--no-gitignore", action="store_true", help="also send files .gitignore leaves out")

    px = add("proxy", "egress proxy: boxes call keyed APIs, the key stays on this host")
    px.add_argument("action", choices=["serve"])
    px.add_argument("--listen", default="", metavar="HOST:PORT", help="default 127.0.0.1:8790 (config proxy.listen)")
    px.add_argument("--rules", default="", metavar="FILE", help="rules TOML (config proxy.rules)")
    px.add_argument("--tls-cert", default="", metavar="PEM", help="serve https with this cert chain")
    px.add_argument("--tls-key", default="", metavar="PEM")

    add("mcp", "serve the MCP tools on stdio (needs the mcp extra)")
    sk = add("skills", "agent skills (SKILL.md) shipped with allbox")
    sk.add_argument("action", choices=["install", "list"])
    sk.add_argument("--dir", default="", help="target skills dir (default ~/.claude/skills)")
    sk.add_argument("--force", action="store_true", help="replace skills already there")
    return p


def run(argv: list[str], client: Client | None = None) -> int:
    p = build()
    tail: list[str] | None = None
    if "--" in argv:  # everything after the first -- is the exec command, untouched
        i = argv.index("--")
        argv, tail = argv[:i], argv[i + 1 :]
    args = p.parse_args(argv)
    if tail is not None:
        if args.cmd not in ("exec", "start"):
            raise Usage("-- is only for `exec` and `start`")
        args.command = list(args.command) + tail
    if not args.cmd:
        p.print_help()
        return 64
    cmd = args.cmd

    if cmd == "mcp":
        from .mcp import main as mcp_main

        return mcp_main()

    if cmd == "skills":
        from . import skills

        if args.action == "list":
            out = {"skills": skills.available(), "source": str(skills.source_dir())}
            emit(args, out, "\n".join(s["name"] for s in out["skills"]))
            return 0
        out = skills.install(args.dir or None, force=args.force)
        lines = [f"installed {n}" for n in out["installed"]]
        lines += [f"skipped {n} (already there, --force replaces)" for n in out["skipped"]]
        emit(args, out, "\n".join(lines + [f"into {out['dir']}"]))
        return 0

    if cmd == "proxy":
        from . import config, proxy

        return proxy.serve(config.load(), args.listen, args.rules, args.tls_cert, args.tls_key)

    client = client or Client()

    if cmd == "create":
        out = client.create(
            provider=args.provider,
            cpu=args.cpu,
            mem_gib=args.mem,
            disk_gib=args.disk,
            network=args.network,
            image=args.image,
            arch=args.arch,
            ttl_min=args.ttl,
            keep=args.keep,
            max_usd=args.max_usd,
            name=args.name,
            labels=kv(args.label, "--label"),
            hosts=args.host,
            dry_run=args.dry_run,
            fallback=[x.strip() for x in args.fallback.split(",") if x.strip()],
            no_fallback=args.no_fallback,
            from_snapshot=args.from_snapshot,
            proxy=args.proxy,
            creds=args.cred,
        )
        if out.get("dry_run"):
            emit(args, out, json.dumps(out, indent=2))
        else:
            tries = out.get("attempts") or []
            emit(
                args,
                out,
                "\n".join(
                    (fallback.lines(tries) if len(tries) > 1 else [])
                    + [
                        f"{out['provider']} {out['id']} {out.get('name', '')} expires "
                        f"{out.get('expires') or 'never (--keep)'} ~${out.get('rate_usd_h', 0)}/h"
                    ]
                ),
            )
        return 0

    if cmd == "exec":
        command = args.command
        if not command:
            raise Usage("exec needs a command after --")
        line = command[0] if len(command) == 1 else " ".join(_quote(c) for c in command)

        def stream(name, data):
            (sys.stdout if name == "stdout" else sys.stderr).write(data)
            (sys.stdout if name == "stdout" else sys.stderr).flush()

        out = client.exec(
            args.target,
            line,
            cwd=args.cwd,
            env=kv(args.env, "--env"),
            timeout_s=args.timeout,
            on_output=None if args.json else stream,
        )
        emit(args, out)
        return int(out["exit"])

    if cmd == "put":
        out = client.put(args.target, args.local, args.remote, skip=args.skip)
        emit(args, out, f"put {out['local']} -> {out['id']}:{out['remote']}")
        return 0

    if cmd == "get":
        out = client.get(args.target, args.remote, args.local)
        emit(args, out, f"get {out['id']}:{out['remote']} -> {out['local']}")
        return 0

    if cmd == "ls":
        out = client.ls(all_boxes=args.all, provider=args.provider)
        rows = [["PROVIDER", "ID", "NAME", "EXPIRES", "USD", "STATE"]]
        for b in out["boxes"]:
            rows.append(
                [
                    b.get("provider", ""),
                    b.get("id") or "(pending)",
                    b.get("name", ""),
                    b.get("expires") or "never",
                    f"{b['usd']:.3f}",
                    _state(b),
                ]
            )
        for b in out.get("foreign", []):
            rows.append([b["provider"], b.get("id", ""), "", "", "", "foreign (read-only)"])
        text = _table(rows)
        if out["expired"]:
            text += f"\n{out['expired']} box(es) past TTL: `{CLI} reap` deletes them"
        if out.get("reap_failed"):
            text += f"\n{out['reap_failed']} box(es) past TTL whose auto-delete FAILED (still billing): `{CLI} reap`"
        if out.get("unknown"):
            text += (
                f"\n{out['unknown']} create(s) never finished: see the note with --json, then `{CLI} rm KEY --forget`"
            )
        emit(args, out, text)
        return 0

    if cmd == "rm":
        out = client.rm(args.targets, mine=args.mine, dry_run=args.dry_run, provider=args.provider, forget=args.forget)
        lines = [
            f"{x['provider']} {x['id']} {x.get('state') or x.get('would')} ${x['usd']:.3f}" for x in out["removed"]
        ]
        lines += [f"forgot {k}" for k in out.get("forgotten", [])]
        lines += [f"error {x.get('id')}: {x.get('refused') or x.get('error')}" for x in out["errors"]]
        emit(args, out, "\n".join(lines) or "nothing to remove")
        if out["errors"]:
            return 2 if all("refused" in x for x in out["errors"]) else 1
        return 0

    if cmd == "extend":
        if not args.minutes and not args.keep:
            raise Usage("extend needs minutes (or --ttl 0 style --keep)")
        out = client.extend(args.target, minutes=args.minutes, keep=args.keep, max_usd=args.max_usd)
        emit(args, out, f"{out['id']} expires {out.get('expires') or 'never'}")
        return 0

    if cmd == "cost":
        out = client.cost(args.target, include_deleted=args.all)
        rows = [["PROVIDER", "ID", "RUN_H", "USD", "TO_TTL"]]
        for b in out["boxes"]:
            rows.append(
                [
                    b.get("provider", ""),
                    b.get("id") or "",
                    f"{b['run_h']:.2f}",
                    f"{b['usd']:.3f}",
                    "" if b["projected_usd_to_ttl"] is None else f"{b['projected_usd_to_ttl']:.3f}",
                ]
            )
        emit(args, out, _table(rows) + f"\ntotal ${out['total_usd']:.3f} ({out['note']})")
        return 0

    if cmd == "route":
        req = Requirements(
            cpu=args.cpu,
            mem_gib=args.mem,
            disk_gib=args.disk,
            network=args.network,
            arch=args.arch,
            ttl_min=60 if args.ttl is None else args.ttl,
            gpu=args.gpu,
            docker=args.docker,
            snapshots=args.snapshots,
            pause=args.pause,
            persistent=args.persistent,
            image=args.image,
            max_usd=args.max_usd,
            allow=args.allow,
        )
        out = client.route(req)
        lines = [f"pick: {out['pick'] or 'none fits'}"]
        lines += [
            f"  {i + 1}. {r['name']}  ~${r['rate_usd_h']}/h  est ${r['est_usd']}" for i, r in enumerate(out["ranked"])
        ]
        lines += [f"  out {x['name']}: {'; '.join(x['why'])}" for x in out["excluded"]]
        fb = out["fallback"]
        if out["pick"]:
            lines.append(
                f"create tries: {', '.join(out['fallback']['order'])} "
                f"(up to {fb['max_providers']} providers, {fb['retries']} retries each on rate or outage)"
            )
        emit(args, out, "\n".join(lines))
        return 0 if out["pick"] else 1

    if cmd == "providers":
        out = client.providers()
        rows = [["NAME", "KEY", "BUILT", "NETWORK", "ARCH", "MAX CPU/GiB", "MAX LIFE", "SOURCE"]]
        for r in out:
            cp = r.get("capabilities") or {}
            life = cp.get("max_life_s")
            rows.append(
                [
                    r["name"],
                    "yes" if r.get("key_present") else "no",
                    "yes" if r.get("implemented") else "stub",
                    ",".join(cp.get("network", [])),
                    ",".join(cp.get("arch", [])),
                    f"{cp.get('max_cpu', 0):g}/{cp.get('max_mem_gib', 0):g}",
                    "none" if life is None else f"{life // 3600}h",
                    r.get("source", ""),
                ]
            )
        emit(args, {"providers": out}, _table(rows))
        return 0

    if cmd == "reap":
        out = client.reap(dry_run=args.dry_run)
        lines = [f"{x['provider']} {x['id']} {x.get('state') or x.get('would')}" for x in out["reaped"]]
        lines += [f"error {x.get('id')}: {x.get('refused') or x.get('error')}" for x in out["errors"]]
        emit(args, out, "\n".join(lines) or "nothing expired")
        return 1 if out["errors"] else 0

    if cmd == "doctor":
        out = client.doctor()
        lines = []
        for r in out:
            lines.append(
                f"{'ok ' if r['ok'] else 'NO '} {r['name']}" + ("" if r["ok"] else ": " + "; ".join(r["problems"]))
            )
        emit(args, {"providers": out}, "\n".join(lines))
        return 0
    rc = _ops(args, client)
    if rc is not None:
        return rc

    if cmd in jobs_cli.COMMANDS:
        return jobs_cli.run(args, client, emit, Usage, kv, _quote)
    if cmd == "sync":
        return _sync(args, client)
    raise Usage(f"unknown command {cmd}")


def _ops(args, client: Client) -> int | None:
    """snapshot, snapshots, snapshot-rm, pause, resume, url, net (ops.py); None = not one of them."""
    cmd = args.cmd
    if cmd == "snapshot":
        out = client.snapshot(args.target, wait=args.wait)
        emit(args, out, f"{out['provider']} {out['snapshot']} {'ready' if out['ready'] else 'saving'}")
        return 0
    if cmd == "snapshots":
        out = client.snapshots(args.provider)
        rows = [["PROVIDER", "SNAPSHOT", "BOX", "CREATED", "STATE"]]
        for x in out["snapshots"]:
            rows.append(
                [
                    x.get("provider", ""),
                    x.get("snapshot") or "(pending)",
                    x.get("box_name") or x.get("box") or "",
                    x.get("created") or "",
                    x.get("state", "") + ("" if x.get("mine") else " (not in ledger, read-only)"),
                ]
            )
        text = _table(rows) if out["snapshots"] else "no snapshots"
        text += "".join(f"\nerror {e['provider']}: {e['error']}" for e in out.get("errors", []))
        emit(args, out, text)
        return 1 if out.get("errors") else 0
    if cmd == "snapshot-rm":
        out = client.snapshot_rm(args.provider, args.snapshot, dry_run=args.dry_run)
        emit(args, out, f"{out['provider']} {out['snapshot']} {out.get('state') or out.get('would')}")
        return 0
    if cmd in ("pause", "resume"):
        out = getattr(client, cmd)(args.target)
        emit(args, out, f"{out['id']} {out['state']} (expires {out.get('expires') or 'never'})")
        return 0
    if cmd == "url":
        out = client.url(args.target, args.port, show_token=args.show_token)
        emit(args, out, out["url"] + (f"\n{out['hint']}" if out.get("hint") else ""))
        return 0
    if cmd == "net":
        out = client.net(args.target, args.mode, hosts=args.host)
        emit(args, out, f"{out['id']} network {out['network']}")
        return 0
    return None


def _sync_text(out: dict) -> str:
    c = out["counts"]
    if out["dry_run"]:
        lines = [f"{k} {p}" for k in ("replace", "delete", "add", "update") for p in out[k]]
        lines.append(
            f"plan {out['src']} -> {out['dst']}: {c['add']} add, {c['update']} update, {c['delete']} delete, "
            f"{c['replace']} replace, {c['unchanged']} unchanged (dry run, nothing moved)"
        )
        return "\n".join(lines)
    return (
        f"synced {out['src']} -> {out['dst']}: {c['add']} added, {c['update']} updated, {c['delete']} deleted, "
        f"{c['unchanged']} unchanged; {out['moved']} file(s) moved ({out['bytes']} bytes) in {out['seconds']}s"
    )


def _sync(args, client: Client) -> int:
    from . import sync

    if args.watch and args.dry_run:
        raise Usage("--watch and --dry-run do not go together")
    if not args.watch:
        out = client.sync(
            args.src,
            args.dst,
            delete=args.delete,
            dry_run=args.dry_run,
            skip=args.skip,
            gitignore=not args.no_gitignore,
        )
        emit(args, out, _sync_text(out))
        return 0
    s = sync.Syncer(client, args.src, args.dst, delete=args.delete, skip=args.skip, gitignore=not args.no_gitignore)
    if not args.json:
        sys.stderr.write(f"watching {s.src} -> {s.dst} every {sync.POLL_S:g} s (Ctrl-C stops after the pass)\n")

    def on_pass(out: dict) -> None:
        emit(args, out, _sync_text(out))
        sys.stdout.flush()

    def on_error(e: BaseException) -> None:
        sys.stderr.write(f"{CLI}: sync pass failed, retrying: {keys.scrub(str(e))}\n")

    sync.watch(s, on_pass, on_error)
    return 0


def _quote(s: str) -> str:
    import shlex

    return shlex.quote(s)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    want_json = "--json" in (argv[: argv.index("--")] if "--" in argv else argv)
    try:
        return run(argv)
    except Usage as e:
        return _err(want_json, str(e), "usage", 64)
    except Refused as e:
        return _err(want_json, str(e), e.kind, e.exit_code, getattr(e, "attempts", None))
    except ProviderError as e:
        return _err(want_json, str(e), e.kind, 1, getattr(e, "attempts", None))
    except KeyError as e:
        return _err(want_json, str(e.args[0]) if e.args else str(e), "bad_request", 1)
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # noqa: BLE001
        return _err(want_json, f"{type(e).__name__}: {e}", "other", 1)


def _err(want_json: bool, msg: str, kind: str, code: int, attempts: list | None = None) -> int:
    msg = keys.scrub(msg)
    if want_json:
        out = {"error": msg, "kind": kind, "exit": code}
        if attempts:
            out["attempts"] = attempts
        sys.stdout.write(json.dumps(out) + "\n")
    else:
        if attempts and len(attempts) > 1:
            sys.stderr.write("\n".join(fallback.lines(attempts)) + "\n")
        sys.stderr.write(f"{CLI}: {msg}\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
