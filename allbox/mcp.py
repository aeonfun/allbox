"""MCP server: the Client ops as tools for agents, over stdio (`allbox mcp`).

Needs the optional extra: pip install 'allbox[mcp]' (the official `mcp` Python SDK, 1.x or 2.x).

Every tool goes through the same Client as the CLI, so the guards are the same: only boxes this
install created, a TTL on every box, the cost cap. There are no bypass switches: no `keep` (no-end
boxes are CLI only), no `--all` delete. The one override is a higher cost cap (`max_usd`), which needs
a written `max_usd_reason`; the reason is stored on the box's ledger row.

Errors come back as tool errors whose text is the CLI's JSON error: {"error", "kind", "exit"}.
"""

from __future__ import annotations

import json
from typing import Any

from . import CLI, NAME, __version__, config, keys
from .contract import ProviderError
from .core import Client
from .guard import Refused
from .router import Requirements

MAX_OUTPUT_CHARS = 20_000  # default tail kept per stream in exec answers

INSTRUCTIONS = f"""{NAME}: create, use and delete cloud sandboxes (e2b, daytona, depot, luxor, nirvana, dedalus,
azure, blacksmith, local) with one set of safety rules.
Flow: route (optional) -> create (always a short ttl_min) -> put / exec / get -> rm when done.
Only boxes this install created can be used or removed. The cost cap (default $5 per box over its TTL) is
raised only with max_usd plus max_usd_reason. Prices are list-price estimates, never a bill."""


try:  # the SDK shows a ToolError's text to the agent; other exceptions are hidden
    from mcp.server.mcpserver.exceptions import ToolError as _ToolError
except ImportError:
    try:
        from mcp.server.fastmcp.exceptions import ToolError as _ToolError
    except ImportError:
        _ToolError = Exception


class ToolFailed(_ToolError):
    """A guard or provider said no. The message is the JSON error, like `allbox --json`."""


def _fail(msg: str, kind: str, code: int) -> ToolFailed:
    return ToolFailed(json.dumps({"error": keys.scrub(msg), "kind": kind, "exit": code}))


def _guarded(fn):
    """Run a Client call; map guard and provider errors to one JSON error text."""
    try:
        return fn()
    except Refused as e:
        raise _fail(str(e), e.kind, e.exit_code) from None
    except ProviderError as e:
        raise _fail(str(e), e.kind, 1) from None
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

    def _cap(self, max_usd: float | None, reason: str) -> float | None:
        """None = the configured cap. A cap above it needs a reason; a lower one never does."""
        if max_usd is None:
            return None
        default = config.max_usd(self.client.cfg)
        if float(max_usd) > default and not (reason or "").strip():
            raise _fail(
                f"max_usd {max_usd:g} is over the configured cap ${default:g}: "
                "set max_usd_reason to say why this box may cost more",
                "refused",
                2,
            )
        return float(max_usd)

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
    ) -> dict:
        if not ttl_min or float(ttl_min) <= 0:
            raise _fail("ttl_min must be over 0: every box gets an end (no-end boxes are CLI only)", "refused", 2)
        if network not in ("none", "package", "open"):
            raise _fail(f"network {network!r}: none, package or open", "bad_request", 64)
        cap = self._cap(max_usd, max_usd_reason)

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
        return _guarded(lambda: self.client.put(box, local, remote, skip=skip))

    def get(self, box: str, remote: str, local: str) -> dict:
        return _guarded(lambda: self.client.get(box, remote, local))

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


def _sdk():
    """(server class, ToolAnnotations) from the installed mcp SDK: 2.x MCPServer, else 1.x FastMCP."""
    try:
        from mcp.server.mcpserver import MCPServer as Server
    except ImportError:
        try:
            from mcp.server.fastmcp import FastMCP as Server
        except ImportError as e:
            raise ImportError(f"the MCP server needs the mcp SDK: pip install '{NAME}[mcp]'") from e
    from mcp.types import ToolAnnotations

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
        description="Create a box you own. ttl_min is required (auto-delete after it; keep it short). "
        "No provider = routed. network: none | package | open (refused where not enforced). "
        "Over the cost cap = refused; raise it only with max_usd + max_usd_reason. dry_run shows plan and price.",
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
        description="Copy a local file or directory into your box (a directory's contents merge into remote).",
        annotations=ann(idempotent=True),
    )
    def put(box: str, local: str, remote: str, skip: list[str] | None = None) -> dict:
        return t.put(box, local, remote, skip=skip)

    @srv.tool(description="Copy a file or directory out of your box to a local path.", annotations=ann(idempotent=True))
    def get(box: str, remote: str, local: str) -> dict:
        return t.get(box, remote, local)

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
