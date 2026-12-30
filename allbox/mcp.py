"""MCP server: the Client ops as tools for agents, over stdio (`allbox mcp`).

Needs the optional extra: pip install 'allbox[mcp]' (the official `mcp` Python SDK, 1.7 or later).

Every tool goes through the same Client as the CLI, so the guards are the same: only boxes this
install created, a TTL on every box, the cost cap. There are no bypass switches: no `keep` (no-end
boxes are CLI only), no `--all` delete. On top of the CLI rules:

- put/get local paths must sit under one root folder (config `mcp.root`, default the data dir's `work`
  folder); symlinks are resolved and refused when they lead out; get never overwrites unless overwrite=true.
- the `local` provider (no isolation) is refused unless config `mcp.allow_local = true`.
- a higher cost cap (`max_usd`) needs config `mcp.allow_cap_override = true` and a written
  `max_usd_reason` (stored on the box's ledger row); `mcp.max_usd_limit` bounds it when set.

Errors come back as tool errors whose text is the CLI's JSON error: {"error", "kind", "exit"}.
"""

from __future__ import annotations

import json
import os
from typing import Any

from . import CLI, NAME, __version__, config, keys
from .contract import ProviderError
from .core import Client
from .guard import Refused
from .router import Requirements

MAX_OUTPUT_CHARS = 20_000  # default tail kept per stream in exec answers
MAX_WAIT_S = 600  # longest wait_job call

INSTRUCTIONS = f"""{NAME}: create, use and delete cloud sandboxes (e2b, daytona, depot, luxor, nirvana, dedalus,
quietrobot, azure, blacksmith, local) with one set of safety rules.
Flow: route (optional) -> create (always a short ttl_min) -> put / exec / get -> rm when done.
Long or interactive commands: start_job, then job_logs (offset paging) / wait_job / kill_job / write_job_stdin.
Only boxes this install created can be used or removed. The cost cap (default $5 per box over its TTL) is
raised only when the user's config allows it (max_usd plus max_usd_reason). put/get local paths are relative
to (or inside) the MCP root folder. Prices are list-price estimates, never a bill."""


try:  # the SDK shows a ToolError's text to the agent; other exceptions are hidden
    from mcp.server.mcpserver.exceptions import ToolError as _ToolError
except ImportError:
    try:
        from mcp.server.fastmcp.exceptions import ToolError as _ToolError
    except ImportError:
        _ToolError = Exception


class ToolFailed(_ToolError):
    """A guard or provider said no. The message is the JSON error, like `allbox --json`."""


def _fail(msg: str, kind: str, code: int, attempts: list | None = None) -> ToolFailed:
    out = {"error": keys.scrub(msg), "kind": kind, "exit": code}
    if attempts:  # a create with fallback: every provider tried (messages already scrubbed)
        out["attempts"] = attempts
    return ToolFailed(json.dumps(out))


def _guarded(fn):
    """Run a Client call; map guard and provider errors to one JSON error text."""
    try:
        return fn()
    except Refused as e:
        raise _fail(str(e), e.kind, e.exit_code, getattr(e, "attempts", None)) from None
    except ProviderError as e:
        raise _fail(str(e), e.kind, 1, getattr(e, "attempts", None)) from None
    except (KeyError, ValueError, TypeError) as e:
        raise _fail(f"{type(e).__name__}: {e}", "bad_request", 1) from None
    except ToolFailed:
        raise
    except Exception as e:  # noqa: BLE001
        raise _fail(f"{type(e).__name__}: {e}", "other", 1) from None


def _tail(text: str, limit: int) -> tuple[str, bool]:
    if limit and len(text) > limit:
        return text[-limit:], True
    return text, False


class Tools:
    """The tool bodies, plain methods on one Client (tested directly and through MCP)."""

    def __init__(self, client: Client | None = None):
        self._client = client

    @property
    def client(self) -> Client:
        if self._client is None:
            self._client = Client()
        return self._client

    @property
    def mcp_cfg(self) -> dict:
        return config.mcp_config(self.client.cfg)

    def _cap(self, max_usd: float | None, reason: str) -> float | None:
        """None = the configured cap. A cap above it needs the config switch and a reason; a lower one never does."""
        if max_usd is None:
            return None
        default = config.max_usd(self.client.cfg)
        if float(max_usd) <= default:
            return float(max_usd)
        if not self.mcp_cfg.get("allow_cap_override"):
            raise _fail(
                f"max_usd {max_usd:g} is over the configured cap ${default:g}, and raising it over MCP is off: "
                "ask the user (CLI --max-usd, or config mcp.allow_cap_override = true)",
                "refused",
                2,
            )
        if not (reason or "").strip():
            raise _fail(
                f"max_usd {max_usd:g} is over the configured cap ${default:g}: "
                "set max_usd_reason to say why this box may cost more",
                "refused",
                2,
            )
        limit = self.mcp_cfg.get("max_usd_limit")
        if limit is not None and float(max_usd) > float(limit):
            raise _fail(f"max_usd {max_usd:g} is over config mcp.max_usd_limit ${float(limit):g}", "refused", 2)
        return float(max_usd)

    def _local_path(self, path: str, writing: bool = False, overwrite: bool = False) -> str:
        """path inside the MCP root (relative = under it). Symlinks resolved; a path that leads out is refused."""
        root = config.mcp_root(self.client.cfg)
        raw = os.path.expanduser(str(path or ""))
        if not raw:
            raise _fail("local path is empty", "bad_request", 64)
        full = os.path.realpath(raw if os.path.isabs(raw) else os.path.join(root, raw))
        if full != str(root) and not full.startswith(str(root) + os.sep):
            raise _fail(
                f"local path {path!r} is outside the MCP root {root} (config mcp.root); symlinks count where they lead",
                "refused",
                2,
            )
        if writing and os.path.lexists(full) and not overwrite:
            raise _fail(f"local path {full} exists: pass overwrite=true to replace or merge into it", "refused", 2)
        return full

    def providers(self) -> dict:
        return _guarded(lambda: {"providers": self.client.providers()})

    def route(self, **req: Any) -> dict:
        return _guarded(lambda: self.client.route(Requirements.from_json(req)))

    def create(
        self,
        ttl_min: float,
        provider: str = "",
        cpu: float = 1,
        mem_gib: float = 1,
        disk_gib: float = 0,
        network: str = "open",
        arch: str = "",
        image: str = "",
        name: str = "",
        labels: dict[str, str] | None = None,
        hosts: list[str] | None = None,
        max_usd: float | None = None,
        max_usd_reason: str = "",
        dry_run: bool = False,
        fallback: list[str] | None = None,
        from_snapshot: str = "",
        creds: list[str] | None = None,
    ) -> dict:
        if not ttl_min or float(ttl_min) <= 0:
            raise _fail("ttl_min must be over 0: every box gets an end (no-end boxes are CLI only)", "refused", 2)
        if network not in ("none", "package", "open"):
            raise _fail(f"network {network!r}: none, package or open", "bad_request", 64)
        cap = self._cap(max_usd, max_usd_reason)
        if creds:  # a box with API access through the egress proxy: only hosts the user listed for MCP
            from .proxy import parse_hosts

            allowed = set(parse_hosts(list(self.mcp_cfg.get("proxy_hosts") or [])))
            extra = [h for h in parse_hosts(list(creds)) if h not in allowed]
            if extra:
                raise _fail(
                    f"creds {', '.join(extra)} not allowed over MCP (the user lists them in config mcp.proxy_hosts)",
                    "refused",
                    2,
                )
        if (provider == "local" or "local" in (fallback or [])) and not self.mcp_cfg.get("allow_local"):
            raise _fail(
                "provider local runs commands on this machine with no isolation: refused over MCP "
                "(the user can set config mcp.allow_local = true)",
                "refused",
                2,
            )

        def go():
            out = self.client.create(
                provider=provider or None,
                cpu=cpu,
                mem_gib=mem_gib,
                disk_gib=disk_gib,
                network=network,
                image=image,
                arch=arch,
                ttl_min=float(ttl_min),
                keep=False,
                max_usd=cap,
                name=name,
                labels=labels,
                hosts=hosts,
                dry_run=dry_run,
                fallback=fallback,
                from_snapshot=from_snapshot,
                creds=list(creds or []),
            )
            if cap is not None and max_usd_reason and not dry_run and out.get("key"):
                self.client.ledger.append({"key": out["key"], "cap_reason": max_usd_reason.strip()[:300]})
                out["cap_reason"] = max_usd_reason.strip()[:300]
            return out

        return _guarded(go)

    def exec(
        self,
        box: str,
        command: str,
        cwd: str = "",
        env: dict[str, str] | None = None,
        timeout_s: float = 600,
        max_output_chars: int = MAX_OUTPUT_CHARS,
    ) -> dict:
        out = _guarded(lambda: self.client.exec(box, command, cwd=cwd, env=env, timeout_s=timeout_s))
        for k in ("stdout", "stderr"):
            out[k], cut = _tail(out.get(k) or "", int(max_output_chars))
            if cut:
                out[f"{k}_truncated"] = True
        if out["exit"] == 124:
            out["timed_out"] = True
        return out

    def put(self, box: str, local: str, remote: str, skip: list[str] | None = None) -> dict:
        src = self._local_path(local)
        return _guarded(lambda: self.client.put(box, src, remote, skip=skip))

    def get(self, box: str, remote: str, local: str, overwrite: bool = False) -> dict:
        dst = self._local_path(local, writing=True, overwrite=overwrite)
        return _guarded(lambda: self.client.get(box, remote, dst))

    def sync(
        self,
        src: str,
        dst: str,
        delete: bool = False,
        dry_run: bool = False,
        skip: list[str] | None = None,
        gitignore: bool = True,
        overwrite: bool = False,
    ) -> dict:
        """One sync pass (no watch over MCP). Local endpoints stay inside the MCP root; a local destination that
        exists needs overwrite=true, like get."""
        from . import sync as _sync

        def side(raw: str, writing: bool) -> str:
            box, sep, path = str(raw or "").partition(":")
            if sep and box and "/" not in box:
                return raw
            return self._local_path(raw, writing=writing, overwrite=overwrite)

        def go():
            a, b = side(src, False), side(dst, True)
            _sync.parse_endpoint(a), _sync.parse_endpoint(b)
            return self.client.sync(a, b, delete=delete, dry_run=dry_run, skip=skip, gitignore=gitignore)

        return _guarded(go)

    def ls(self, all: bool = False, provider: str = "") -> dict:  # noqa: A002 - mirrors `ls --all`
        return _guarded(lambda: self.client.ls(all_boxes=all, provider=provider or None))

    def rm(self, boxes: list[str] | None = None, mine: bool = False, provider: str = "", dry_run: bool = False) -> dict:
        if not boxes and not mine:
            raise _fail("name the boxes to remove, or set mine=true for every live box of yours", "bad_request", 64)
        return _guarded(lambda: self.client.rm(boxes or [], mine=mine, dry_run=dry_run, provider=provider or None))

    def extend(self, box: str, minutes: float, max_usd: float | None = None, max_usd_reason: str = "") -> dict:
        if not minutes or float(minutes) <= 0:
            raise _fail("minutes must be over 0 (dropping the TTL is CLI only)", "refused", 2)
        cap = self._cap(max_usd, max_usd_reason)
        return _guarded(lambda: self.client.extend(box, minutes=float(minutes), keep=False, max_usd=cap))

    def cost(self, box: str = "", include_deleted: bool = False) -> dict:
        return _guarded(lambda: self.client.cost(box or None, include_deleted=include_deleted))

    def reap(self, dry_run: bool = False) -> dict:
        return _guarded(lambda: self.client.reap(dry_run=dry_run))

    def doctor(self) -> dict:
        return _guarded(lambda: {"providers": self.client.doctor()})

    def snapshot(self, box: str, wait: bool = True) -> dict:
        return _guarded(lambda: self.client.snapshot(box, wait=wait))

    def snapshots(self, provider: str = "") -> dict:
        return _guarded(lambda: self.client.snapshots(provider or None))

    def snapshot_rm(self, provider: str, snapshot: str, dry_run: bool = False) -> dict:
        return _guarded(lambda: self.client.snapshot_rm(provider, snapshot, dry_run=dry_run))

    def pause(self, box: str) -> dict:
        return _guarded(lambda: self.client.pause(box))

    def resume(self, box: str) -> dict:
        return _guarded(lambda: self.client.resume(box))

    def url(self, box: str, port: int, show_token: bool = False) -> dict:
        return _guarded(lambda: self.client.url(box, port, show_token=show_token))

    def net(self, box: str, network: str, hosts: list[str] | None = None) -> dict:
        return _guarded(lambda: self.client.net(box, network, hosts=hosts))

    # background jobs (allbox/jobs.py)

    def start_job(
        self, box: str, command: str, cwd: str = "", env: dict[str, str] | None = None, name: str = ""
    ) -> dict:
        return _guarded(lambda: self.client.start_job(box, command, cwd=cwd, env=env, name=name))

    def job_status(self, box: str, job: str = "") -> dict:
        if not job:
            return _guarded(lambda: self.client.jobs(box))
        return _guarded(lambda: self.client.job_status(box, job))

    def job_logs(
        self, box: str, job: str, offset: int = 0, tail_lines: int = 0, stderr: bool = False,
        max_bytes: int = MAX_OUTPUT_CHARS,
    ) -> dict:  # fmt: skip
        return _guarded(
            lambda: self.client.job_logs(
                box, job, offset=int(offset), tail=int(tail_lines), stderr=stderr, max_bytes=int(max_bytes)
            )
        )

    def wait_job(self, box: str, job: str, timeout_s: float = 60) -> dict:
        t = float(timeout_s)
        if t <= 0 or t > MAX_WAIT_S:
            raise _fail(f"timeout_s must be over 0 and at most {MAX_WAIT_S}", "bad_request", 64)
        return _guarded(lambda: self.client.wait_job(box, job, timeout_s=t))

    def kill_job(self, box: str, job: str, signal: str = "TERM") -> dict:
        return _guarded(lambda: self.client.kill_job(box, job, signal=signal))

    def write_job_stdin(self, box: str, job: str, data: str = "", close: bool = False) -> dict:
        def go():
            out = self.client.write_job_stdin(box, job, data) if data else {"job": job, "bytes": 0}
            if close:
                out = {**out, **self.client.close_job_stdin(box, job)}
            return out

        return _guarded(go)


def _sdk():
    """(server class, ToolAnnotations) from the installed mcp SDK: 2.x MCPServer, else 1.x FastMCP."""
    try:
        from mcp.server.mcpserver import MCPServer as Server
    except ImportError:
        try:
            from mcp.server.fastmcp import FastMCP as Server
        except ImportError as e:
            raise ImportError(f"the MCP server needs the mcp SDK >= 1.7 ({e}): pip install '{NAME}[mcp]'") from e
    try:
        from mcp.types import ToolAnnotations
    except ImportError as e:  # mcp < 1.7
        raise ImportError(f"the MCP server needs the mcp SDK >= 1.7 ({e}): pip install -U '{NAME}[mcp]'") from e

    return Server, ToolAnnotations


def build_server(client: Client | None = None):
    """The MCP server with every tool registered. `client` is for tests and library users."""
    Server, Ann = _sdk()
    t = Tools(client)
    srv = Server(name=NAME, instructions=INSTRUCTIONS)

    def ann(read_only: bool = False, destructive: bool = False, idempotent: bool = False):
        return Ann.model_validate(
            {"readOnlyHint": read_only, "destructiveHint": destructive, "idempotentHint": idempotent}
        )

    ro = ann(read_only=True, idempotent=True)

    @srv.tool(description="Every provider: capabilities, limits, list price, key present, implemented.", annotations=ro)
    def providers() -> dict:
        return t.providers()

    @srv.tool(
        description="Pick a provider for these needs. Returns pick, ranked list with price, and why each other "
        "provider is out. Creates nothing.",
        annotations=ro,
    )
    def route(
        cpu: float = 1,
        mem_gib: float = 1,
        disk_gib: float = 0,
        network: str = "open",
        arch: str = "",
        ttl_min: float = 60,
        gpu: bool = False,
        docker: bool = False,
        snapshots: bool = False,
        pause: bool = False,
        persistent: bool = False,
        image: bool = False,
        allow: list[str] | None = None,
    ) -> dict:
        return t.route(
            cpu=cpu,
            mem_gib=mem_gib,
            disk_gib=disk_gib,
            network=network,
            arch=arch,
            ttl_min=ttl_min,
            gpu=gpu,
            docker=docker,
            snapshots=snapshots,
            pause=pause,
            persistent=persistent,
            image=image,
            allow=list(allow or []),
        )

    @srv.tool(
        description="Create a box you own. ttl_min is required (auto-delete after it). "
        "No provider = routed (no box made: next one). network: none | package | open (if enforced). "
        "Over the cost cap = refused; raise it with max_usd + max_usd_reason. dry_run = plan and price. "
        "creds: API hosts via the egress proxy.",
        annotations=ann(),
    )
    def create(
        ttl_min: float,
        provider: str = "",
        cpu: float = 1,
        mem_gib: float = 1,
        disk_gib: float = 0,
        network: str = "open",
        arch: str = "",
        image: str = "",
        name: str = "",
        labels: dict[str, str] | None = None,
        hosts: list[str] | None = None,
        max_usd: float | None = None,
        max_usd_reason: str = "",
        dry_run: bool = False,
        fallback: list[str] | None = None,
        from_snapshot: str = "",
        creds: list[str] | None = None,
    ) -> dict:
        return t.create(
            ttl_min=ttl_min,
            provider=provider,
            cpu=cpu,
            mem_gib=mem_gib,
            disk_gib=disk_gib,
            network=network,
            arch=arch,
            image=image,
            name=name,
            labels=labels,
            hosts=hosts,
            max_usd=max_usd,
            max_usd_reason=max_usd_reason,
            dry_run=dry_run,
            fallback=fallback,
            from_snapshot=from_snapshot,
            creds=creds,
        )

    @srv.tool(
        description="Run a shell command in your box (box = name, id or key). Returns exit, stdout, stderr "
        "(tail kept). exit 124 = timed out. Work in /work.",
        annotations=ann(),
    )
    def exec(
        box: str,
        command: str,
        cwd: str = "",
        env: dict[str, str] | None = None,
        timeout_s: float = 600,
        max_output_chars: int = MAX_OUTPUT_CHARS,
    ) -> dict:
        return t.exec(box, command, cwd=cwd, env=env, timeout_s=timeout_s, max_output_chars=max_output_chars)

    @srv.tool(
        description="Copy a local file or directory into your box (a directory's contents merge into remote). "
        "local is relative to the MCP root folder (or an absolute path inside it).",
        annotations=ann(idempotent=True),
    )
    def put(box: str, local: str, remote: str, skip: list[str] | None = None) -> dict:
        return t.put(box, local, remote, skip=skip)

    @srv.tool(
        description="Copy a file or directory out of your box to a local path under the MCP root folder. "
        "An existing local path is refused unless overwrite=true.",
        annotations=ann(destructive=True),
    )
    def get(box: str, remote: str, local: str, overwrite: bool = False) -> dict:
        return t.get(box, remote, local, overwrite=overwrite)

    @srv.tool(
        description="One-way sync of changed files only (sha256 + mode). src, dst: a local folder under the MCP "
        "root or BOX:/abs/path, one a box. Honors .gitignore; delete drops destination-only files; dry_run = plan; "
        "an existing local dst needs overwrite=true.",
        annotations=ann(destructive=True),
    )
    def sync(
        src: str,
        dst: str,
        delete: bool = False,
        dry_run: bool = False,
        skip: list[str] | None = None,
        gitignore: bool = True,
        overwrite: bool = False,
    ) -> dict:
        return t.sync(src, dst, delete=delete, dry_run=dry_run, skip=skip, gitignore=gitignore, overwrite=overwrite)

    @srv.tool(
        description="Your boxes with expiry, spend so far and an expired flag. all=true also lists other boxes "
        "the key can see, read-only.",
        annotations=ro,
    )
    def ls(all: bool = False, provider: str = "") -> dict:  # noqa: A002
        return t.ls(all=all, provider=provider)

    @srv.tool(
        description="Delete your boxes by name, id or key (one foreign box refuses the whole list), or mine=true "
        "for every live box of yours. dry_run shows what would go.",
        annotations=ann(destructive=True, idempotent=True),
    )
    def rm(boxes: list[str] | None = None, mine: bool = False, provider: str = "", dry_run: bool = False) -> dict:
        return t.rm(boxes, mine=mine, provider=provider, dry_run=dry_run)

    @srv.tool(
        description="Set a new TTL of `minutes` from now on your box (cost cap checked again; provider max life counts).",
        annotations=ann(),
    )
    def extend(box: str, minutes: float, max_usd: float | None = None, max_usd_reason: str = "") -> dict:
        return t.extend(box, minutes, max_usd=max_usd, max_usd_reason=max_usd_reason)

    @srv.tool(
        description="Spend per box (list price x run time) and projection to TTL; box empty = all yours. "
        "An estimate, not a bill.",
        annotations=ro,
    )
    def cost(box: str = "", include_deleted: bool = False) -> dict:
        return t.cost(box, include_deleted=include_deleted)

    @srv.tool(description="Delete your boxes past their TTL (never foreign ones).", annotations=ann(destructive=True))
    def reap(dry_run: bool = False) -> dict:
        return t.reap(dry_run=dry_run)

    @srv.tool(description="Check keys, CLIs and SDKs per provider, with install hints.", annotations=ro)
    def doctor() -> dict:
        return t.doctor()

    @srv.tool(
        description="Save a snapshot of your box (recorded as yours). wait=false answers at once while it saves. "
        "Start a box from it with create from_snapshot. Snapshots have no TTL: drop them with snapshot_rm.",
        annotations=ann(),
    )
    def snapshot(box: str, wait: bool = True) -> dict:
        return t.snapshot(box, wait=wait)

    @srv.tool(description="Your snapshots with their state, per provider.", annotations=ro)
    def snapshots(provider: str = "") -> dict:
        return t.snapshots(provider)

    @srv.tool(
        description="Drop a snapshot this install made (never a foreign one). dry_run shows what would go.",
        annotations=ann(destructive=True, idempotent=True),
    )
    def snapshot_rm(provider: str, snapshot: str, dry_run: bool = False) -> dict:
        return t.snapshot_rm(provider, snapshot, dry_run=dry_run)

    @srv.tool(
        description="Pause your box (exec fails until resume). The TTL keeps counting and the box is still "
        "deleted at it.",
        annotations=ann(idempotent=True),
    )
    def pause(box: str) -> dict:
        return t.pause(box)

    @srv.tool(description="Resume your paused box; it still ends at its TTL.", annotations=ann(idempotent=True))
    def resume(box: str) -> dict:
        return t.resume(box)

    @srv.tool(
        description="Public URL for a port in your box. A URL that needs a token comes back without it "
        "(token_needed=true) unless show_token=true; anyone with that URL gets in.",
        annotations=ann(),
    )
    def url(box: str, port: int, show_token: bool = False) -> dict:
        return t.url(box, port, show_token=show_token)

    @srv.tool(
        description="Change your running box's network: none | package (registries + hosts) | open. Refused "
        "where the provider cannot enforce it; the provider reads the new mode back.",
        annotations=ann(idempotent=True),
    )
    def net(box: str, network: str, hosts: list[str] | None = None) -> dict:
        return t.net(box, network, hosts=hosts)

    @srv.tool(
        description="Start a detached background job in your box (survives this call; own process group). "
        "Returns its job id and state. Then job_logs / wait_job / kill_job / write_job_stdin.",
        annotations=ann(),
    )
    def start_job(box: str, command: str, cwd: str = "", env: dict[str, str] | None = None, name: str = "") -> dict:
        return t.start_job(box, command, cwd=cwd, env=env, name=name)

    @srv.tool(
        description="State of one job (job = id or name): running, exited (with exit), killed or lost. "
        "job empty = every job in the box.",
        annotations=ro,
    )
    def job_status(box: str, job: str = "") -> dict:
        return t.job_status(box, job)

    @srv.tool(
        description="Read a job's stdout (or stderr=true) from byte offset; returns data and the next offset. "
        "Call again with that offset to follow. state != running and offset == size = complete. "
        "tail_lines = only the last N lines.",
        annotations=ro,
    )
    def job_logs(
        box: str, job: str, offset: int = 0, tail_lines: int = 0, stderr: bool = False,
        max_bytes: int = MAX_OUTPUT_CHARS,
    ) -> dict:  # fmt: skip
        return t.job_logs(box, job, offset=offset, tail_lines=tail_lines, stderr=stderr, max_bytes=max_bytes)

    @srv.tool(
        description=f"Wait up to timeout_s (max {MAX_WAIT_S}) for a job to end. Returns its state and exit; "
        "timed_out=true means it still runs.",
        annotations=ro,
    )
    def wait_job(box: str, job: str, timeout_s: float = 60) -> dict:
        return t.wait_job(box, job, timeout_s=timeout_s)

    @srv.tool(
        description="Signal a job's whole process group (default TERM; KILL when it ignores TERM).",
        annotations=ann(destructive=True, idempotent=True),
    )
    def kill_job(box: str, job: str, signal: str = "TERM") -> dict:
        return t.kill_job(box, job, signal=signal)

    @srv.tool(
        description="Write text to a job's stdin; close=true then closes it (the job reads EOF).",
        annotations=ann(),
    )
    def write_job_stdin(box: str, job: str, data: str = "", close: bool = False) -> dict:
        return t.write_job_stdin(box, job, data=data, close=close)

    return srv


def main() -> int:
    """`allbox mcp`: serve on stdio until the client closes."""
    try:
        srv = build_server()
    except ImportError as e:
        import sys

        sys.stderr.write(f"{CLI}: {e}\n")
        return 1
    srv.run("stdio")
    return 0


__all__ = ["Tools", "ToolFailed", "build_server", "main", "__version__"]
