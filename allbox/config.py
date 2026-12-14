"""Paths (XDG) and the optional config file.

State (ledger, owner id, reaper log, local boxes): $ALLBOX_STATE_DIR, else $XDG_STATE_HOME/<NAME>, else ~/.local/state/<NAME>.
Config: $ALLBOX_CONFIG, else $XDG_CONFIG_HOME/<NAME>/config.toml, else ~/.config/<NAME>/config.toml.

Config file (all optional):

    max_usd = 5.0            # per-create cost cap (TTL x list price)
    max_total_usd = 20.0     # per-box total across extends (default 4 x the box's create cap)
    default_ttl_min = 60
    reaper_deadline_h = 24   # the reaper retries a failed delete until this long past the TTL
    [fallback]               # create fallback when no box was made (allbox/fallback.py)
    max_providers = 3        # providers a routed create tries, the pick included
    retries = 2              # extra tries on one provider after a rate limit or clear outage
    backoff_s = 2.0          # first wait between those tries, doubled each time
    [mcp]
    root = "~/agent-files"   # put/get local paths must sit under it (default: the data dir's work folder)
    allow_local = false      # let MCP create boxes on the local provider (no isolation)
    allow_cap_override = false   # let MCP raise the cost cap (max_usd + max_usd_reason)
    [providers.e2b]
    key = "env:E2B_API_KEY"  # or "pass:ENTRY", "cmd:SHELL COMMAND", "file:PATH"
    off = false
    max = { cpu = 8, mem_gib = 8, disk_gib = 20 }   # lower the provider's caps to your plan
    options = { template = "base" }                 # passed to the provider only
"""

from __future__ import annotations

import os
import secrets
import time
from pathlib import Path

from . import ENV, NAME

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

DEFAULT_MAX_USD = 5.0
DEFAULT_TTL_MIN = 60
TOTAL_CAP_FACTOR = 4  # a box's total spend across extends: this many times its create cap, unless max_total_usd
DEFAULT_REAPER_DEADLINE_H = 24


def state_dir() -> Path:
    p = os.environ.get(f"{ENV}_STATE_DIR")
    if not p:
        base = os.environ.get("XDG_STATE_HOME") or os.path.join(Path.home(), ".local", "state")
        p = os.path.join(base, NAME)
    d = Path(p).expanduser()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def data_dir() -> Path:
    """$XDG_DATA_HOME/<NAME>, else ~/.local/share/<NAME> (not created here)."""
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(Path.home(), ".local", "share")
    return Path(base).expanduser() / NAME


def mcp_config(cfg: dict) -> dict:
    return dict(cfg.get("mcp") or {})


def mcp_root(cfg: dict) -> Path:
    """The one folder MCP put/get may read from or write to (made 0700 on first use)."""
    p = mcp_config(cfg).get("root")
    d = Path(str(p)).expanduser() if p else data_dir() / "work"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return Path(os.path.realpath(d))


def max_total_usd(cfg: dict, create_cap: float) -> float:
    """Total spend one box may reach across extends."""
    v = cfg.get("max_total_usd")
    return float(v) if v is not None else TOTAL_CAP_FACTOR * float(create_cap)


def reaper_deadline_h(cfg: dict) -> float:
    return float(cfg.get("reaper_deadline_h", DEFAULT_REAPER_DEADLINE_H))


def config_path() -> Path:
    p = os.environ.get(f"{ENV}_CONFIG")
    if p:
        return Path(p).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(Path.home(), ".config")
    return Path(base) / NAME / "config.toml"


def load() -> dict:
    p = config_path()
    if not p.is_file():
        return {}
    with open(p, "rb") as f:
        return tomllib.load(f)


def provider_config(cfg: dict, name: str) -> dict:
    return dict((cfg.get("providers") or {}).get(name) or {})


def max_usd(cfg: dict) -> float:
    env = os.environ.get(f"{ENV}_MAX_USD")
    if env:
        return float(env)
    return float(cfg.get("max_usd", DEFAULT_MAX_USD))


def default_ttl_min(cfg: dict) -> int:
    return int(cfg.get("default_ttl_min", DEFAULT_TTL_MIN))


def owner_id() -> str:
    """This install's random owner id (state_dir/owner-id). Every box gets it as a label."""
    p = state_dir() / "owner-id"
    if p.is_file():
        v = p.read_text().strip()
        if v:
            return v
    v = secrets.token_hex(8)
    try:  # O_EXCL: two first runs at once agree on one id (the loser reads the winner's)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        for _ in range(50):
            got = p.read_text().strip()
            if got:
                return got
            time.sleep(0.02)  # the winner has the file open but not written yet
        raise RuntimeError(f"{p} exists but is empty: delete it to make a new owner id") from None
    with os.fdopen(fd, "w") as f:
        f.write(v + "\n")
        f.flush()
        os.fsync(f.fileno())
    return v
