"""Paths (XDG) and the optional config file.

State (ledger, owner id, reaper log, local boxes): $ALLBOX_STATE_DIR, else $XDG_STATE_HOME/<NAME>, else ~/.local/state/<NAME>.
Config: $ALLBOX_CONFIG, else $XDG_CONFIG_HOME/<NAME>/config.toml, else ~/.config/<NAME>/config.toml.

Config file (all optional):

    max_usd = 5.0            # per-create cost cap (TTL x list price)
    default_ttl_min = 60
    [providers.e2b]
    key = "env:E2B_API_KEY"  # or "pass:ENTRY", "cmd:SHELL COMMAND", "file:PATH"
    off = false
    max = { cpu = 8, mem_gib = 8, disk_gib = 20 }   # lower the provider's caps to your plan
    options = { template = "base" }                 # passed to the provider only
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from . import ENV, NAME

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

DEFAULT_MAX_USD = 5.0
DEFAULT_TTL_MIN = 60


def state_dir() -> Path:
    p = os.environ.get(f"{ENV}_STATE_DIR")
    if not p:
        base = os.environ.get("XDG_STATE_HOME") or os.path.join(Path.home(), ".local", "state")
        p = os.path.join(base, NAME)
    d = Path(p).expanduser()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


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
    tmp = p.with_suffix(".tmp")
    tmp.write_text(v + "\n")
    os.replace(tmp, p)
    return v
