"""Provider registry: built-ins (in-process) plus external plug-ins (executables).

Lookup order for a name:
1. config `providers.<name>.plugin = "/path/to/exe"`: that executable.
2. a built-in in BUILTINS.
3. an executable named osb-provider-<name> on PATH.
"""

from __future__ import annotations

import importlib
import os
from dataclasses import replace
from pathlib import Path

from . import PLUGIN_PREFIX, config, keys
from .contract import Capabilities, Provider
from .plugin import ExternalProvider

BUILTINS = {
    "local": "open_sandbox.providers.local:LocalProvider",
    "e2b": "open_sandbox.providers.e2b:E2BProvider",
    "daytona": "open_sandbox.providers.daytona:DaytonaProvider",
    "depot": "open_sandbox.providers.depot:DepotProvider",
    "luxor": "open_sandbox.providers.luxor:LuxorProvider",
    "nirvana": "open_sandbox.providers.nirvana:NirvanaProvider",
    "dedalus": "open_sandbox.providers.dedalus:DedalusProvider",
    "azure": "open_sandbox.providers.azure:AzureProvider",
    "blacksmith": "open_sandbox.providers.blacksmith:BlacksmithProvider",
}


def builtin_class(name: str) -> type[Provider] | None:
    ref = BUILTINS.get(name)
    if not ref:
        return None
    mod, _, cls = ref.partition(":")
    return getattr(importlib.import_module(mod), cls)


def external_plugins() -> dict[str, str]:
    """name -> path of every osb-provider-<name> executable on PATH (first on PATH wins)."""
    found: dict[str, str] = {}
    for d in os.environ.get("PATH", "").split(os.pathsep):
        try:
            entries = sorted(Path(d).iterdir())
        except OSError:
            continue
        for p in entries:
            if p.name.startswith(PLUGIN_PREFIX) and os.access(p, os.X_OK) and p.is_file():
                found.setdefault(p.name[len(PLUGIN_PREFIX) :], str(p))
    return found


class Registry:
    """Builds providers with their key and config. extra = {name: Provider subclass} (tests, embedders)."""

    def __init__(
        self,
        cfg: dict | None = None,
        extra: dict[str, type[Provider]] | None = None,
        secrets_override: dict[str, str] | None = None,
        scan_path: bool = True,
    ):
        self.cfg = config.load() if cfg is None else cfg
        self.extra = dict(extra or {})
        self.secrets_override = dict(secrets_override or {})
        self.scan_path = scan_path
        self._ext: dict[str, str] | None = None

    def _externals(self) -> dict[str, str]:
        if self._ext is None:
            self._ext = external_plugins() if self.scan_path else {}
        return self._ext

    def names(self) -> list[str]:
        out = list(self.extra)
        out += [n for n in BUILTINS if n not in out]
        for n in sorted(self._externals()):
            if n not in out:
                out.append(n)
        for n, pc in (self.cfg.get("providers") or {}).items():
            if isinstance(pc, dict) and pc.get("plugin") and n not in out:
                out.append(n)
        return out

    def pconf(self, name: str) -> dict:
        return config.provider_config(self.cfg, name)

    def source(self, name: str) -> str:
        pc = self.pconf(name)
        if pc.get("plugin"):
            return "plugin:" + str(pc["plugin"])
        if name in self.extra:
            return "extra"
        if name in BUILTINS:
            return "builtin"
        if name in self._externals():
            return "plugin:" + self._externals()[name]
        return ""

    def off(self, name: str) -> bool:
        return bool(self.pconf(name).get("off"))

    def _make(self, name: str, secret: str) -> Provider:
        pc = self.pconf(name)
        options = dict(pc.get("options") or {})
        if pc.get("plugin"):
            return ExternalProvider(name, str(pc["plugin"]), secret, options)
        if name in self.extra:
            return self.extra[name](secret=secret, config=options)
        cls = builtin_class(name)
        if cls is not None:
            return cls(secret=secret, config=options)
        exe = self._externals().get(name)
        if exe:
            return ExternalProvider(name, exe, secret, options)
        raise KeyError(f"no provider named {name!r} (see `osb providers`)")

    def capabilities(self, name: str) -> Capabilities:
        """Capabilities with config `max` lowering the caps (never raising past the provider's)."""
        caps = self._make(name, "").capabilities()
        mx = self.pconf(name).get("max") or {}
        upd = {}
        for k, field in (("cpu", "max_cpu"), ("mem_gib", "max_mem_gib"), ("disk_gib", "max_disk_gib")):
            if k in mx:
                cur = getattr(caps, field)
                v = float(mx[k])
                upd[field] = v if not cur else min(cur, v)
        if "network" in self.pconf(name):
            upd["network"] = [m for m in caps.network if m in self.pconf(name)["network"]]
        return replace(caps, **upd) if upd else caps

    def key(self, name: str) -> str:
        if name in self.secrets_override:
            return keys.remember(self.secrets_override[name])
        caps = self._make(name, "").capabilities()
        return keys.resolve(caps.key_env, self.pconf(name))

    def key_present(self, name: str) -> bool:
        if name in self.secrets_override:
            return True
        caps = self._make(name, "").capabilities()
        if caps.auth != "key":
            return True  # cli login or no key: doctor checks the CLI
        return keys.present(caps.key_env, self.pconf(name))

    def provider(self, name: str) -> Provider:
        """The provider with its key resolved (raises KeyError for an unknown name)."""
        return self._make(name, self.key(name))
