"""Create fallback: when a create fails before any box exists, try again or try the next provider.

- Routed creates (no provider named) try the route's ranked providers in order, up to
  `[fallback] max_providers` of them. A named provider (-p) gets no fallback unless the caller passes an
  explicit list (`--fallback P2,P3`); `--no-fallback` turns it off for routed creates too.
- Within one provider, a transient error (rate, or a clear outage) is tried again up to
  `[fallback] retries` times, waiting `backoff_s`, then 2x, 4x ... between tries.
- Only errors that mean no box was made move on (see no_box). When the outcome is unknown (a timeout, a
  5xx after the request went out, a box id handed back) it stops at once: the pending or orphan row stays
  so `ls` / reap find the box, exactly as without fallback.
- Every attempt is a full create: guards, cost cap, its own ledger row. Each one is listed in `attempts`
  (provider, try, kind, scrubbed message), on the result and on the error.
"""

from __future__ import annotations

import re
import time

from . import keys
from .contract import ProviderError, classify
from .guard import Refused

DEFAULT_MAX_PROVIDERS = 3
DEFAULT_RETRIES = 2
DEFAULT_BACKOFF_S = 2.0

# Error kinds that mean the provider made no box, and whether each one moves on to the next provider.
# All of them do: what one provider refuses (a key, a balance, a size, an image name, a request shape,
# an option) says nothing about the next one.
#   auth, credit, quota, size, unsupported: this account or provider cannot do it, the next may.
#   image: image and template names are provider specific.
#   bad_request: request shapes are provider specific (a malformed ask of ours is caught by guards first).
#   rate: tried again here first (TRANSIENT), then the next provider.
FALLBACK_KINDS = ("auth", "credit", "quota", "size", "image", "bad_request", "unsupported", "rate")
TRANSIENT = ("rate", "outage")

# An outage that clearly happened before the provider took the request: nothing can exist. A timeout, a
# reset connection or a 500/502/504 is not here: the request may have gone through (outcome unknown).
_CLEAR_OUTAGE = re.compile(
    r"(?i)connection refused|connectionrefused|name or service not known|nodename nor servname|"
    r"temporary failure in name resolution|getaddrinfo failed|could not resolve host|"
    r"\b503\b|service unavailable|serviceunavailable|capacityunavailable|no capacity|out of capacity"
)


def settings(cfg: dict) -> dict:
    """The `[fallback]` config table with defaults."""
    t = dict(cfg.get("fallback") or {})
    return {
        "max_providers": max(1, int(t.get("max_providers", DEFAULT_MAX_PROVIDERS))),
        "retries": max(0, int(t.get("retries", DEFAULT_RETRIES))),
        "backoff_s": max(0.0, float(t.get("backoff_s", DEFAULT_BACKOFF_S))),
    }


def clear_outage(e: BaseException) -> bool:
    """An outage-kind error that proves no box was made (connection refused, DNS, 503, no capacity)."""
    if getattr(e, "box_id", None):
        return False
    if getattr(e, "no_box", False):
        return True
    kind = e.kind if isinstance(e, ProviderError) else classify(e)
    if kind != "outage":
        return False
    if isinstance(e, ConnectionRefusedError):
        return True
    return bool(_CLEAR_OUTAGE.search(type(e).__name__ + " " + str(e)))


def no_box(e: BaseException) -> bool:
    """The provider made no box (or cleaned up the one it made): safe to try again or elsewhere."""
    if getattr(e, "box_id", None):
        return False
    if isinstance(e, Refused):
        return False  # a guard refusal after the call (cost of the size given) is handled by the caller
    kind = e.kind if isinstance(e, ProviderError) else classify(e)
    return kind in FALLBACK_KINDS or clear_outage(e)


def transient(e: BaseException) -> bool:
    kind = e.kind if isinstance(e, ProviderError) else classify(e)
    return kind == "rate" or (kind == "outage" and clear_outage(e))


def _kind(e: BaseException) -> str:
    if isinstance(e, (Refused, ProviderError)):
        return e.kind
    return classify(e)


def _record(provider: str, n: int, e: BaseException | None = None) -> dict:
    row = {"provider": provider, "try": n}
    if e is None:
        row["ok"] = True
    else:
        row["kind"] = _kind(e)
        row["error"] = keys.scrub(str(e))[:300]
    return row


def order(routed: dict, cfg: dict) -> list[str]:
    """The providers a routed create tries, in order."""
    return [r["name"] for r in routed.get("ranked") or []][: settings(cfg)["max_providers"]]


sleep = time.sleep  # tests swap this


def run(client, provider: str | None, extra: list[str] | None, off: bool, req, kw: dict) -> dict:
    """Create with fallback. kw: the create() keyword args (no provider). req: the routing Requirements."""
    s = settings(client.cfg)
    routed = None
    if provider:
        names = [provider] + [p for p in (extra or []) if p and p != provider]
    else:
        routed = client.route(req)
        if not routed["pick"]:
            return client.create(provider=None, _attempt={}, **kw)  # raises "no provider fits"
        names = order(routed, client.cfg)
        names += [p for p in (extra or []) if p and p not in names]
    if off:
        names = names[:1]
    if kw.get("dry_run"):
        out = client.create(provider=names[0], _attempt={}, **kw)
        if routed:
            out["route"] = routed
        out["fallback"] = {"order": names, "retries": s["retries"]}
        return out
    attempts: list[dict] = []
    last: BaseException | None = None
    for name in names:
        for t in range(s["retries"] + 1):
            att: dict = {}
            try:
                out = client.create(provider=name, _attempt=att, **kw)
            except Exception as e:  # noqa: BLE001 - recorded, then raised or moved past
                last = e
                attempts.append(_record(name, t + 1, e))
                if not att.get("called"):
                    # refused before any call (off, size, TTL, cost cap for this provider): next provider
                    if isinstance(e, (Refused, ProviderError)) and not _global_refusal(e):
                        break
                    _attach(e, attempts)
                    raise
                if not no_box(e):
                    _attach(e, attempts)  # a box may exist: never try elsewhere, the row stays for ls / reap
                    raise
                if transient(e) and t < s["retries"]:
                    sleep(s["backoff_s"] * (2**t))
                    continue
                break
            attempts.append(_record(name, t + 1))
            out["attempts"] = attempts
            return out
    assert last is not None
    _attach(last, attempts)
    raise last


def _global_refusal(e: BaseException) -> bool:
    """A refusal that would hit every provider the same (a name already used): no point moving on."""
    return isinstance(e, Refused) and "already a live box" in str(e)


def _attach(e: BaseException, attempts: list[dict]) -> None:
    try:
        e.attempts = list(attempts)  # type: ignore[attr-defined]
    except AttributeError:
        pass


def lines(attempts: list[dict] | None) -> list[str]:
    """Text lines for the CLI: one per attempt."""
    out = []
    for a in attempts or []:
        head = f"  try {a['provider']} #{a['try']}: "
        out.append(head + ("ok" if a.get("ok") else f"{a.get('kind')}: {a.get('error', '')}"))
    return out
