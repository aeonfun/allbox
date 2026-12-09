"""open-sandbox: one safe CLI and library for many sandbox providers.

The project name lives in NAME (and pyproject.toml, README title). Everything else
(state dir, labels, env vars, plug-in prefix) derives from NAME and CLI here.
"""

NAME = "open-sandbox"
CLI = "osb"
__version__ = "0.1.0"

# Derived names. Change NAME / CLI above, never these.
ENV = CLI.upper()  # env var prefix: OSB_STATE_DIR, OSB_MAX_USD, ...
LABEL = CLI  # label keys: osb=1, osb-owner=<id>, osb-ref=<token>
PLUGIN_PREFIX = f"{CLI}-provider-"  # external plug-ins on PATH: osb-provider-<name>

__all__ = ["NAME", "CLI", "ENV", "LABEL", "PLUGIN_PREFIX", "__version__"]
