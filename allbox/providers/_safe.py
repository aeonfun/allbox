"""Small safety helpers shared by the SDK and HTTP providers.

- Env for exec without a native env field: the values go into a file in a fresh 0700 dir in the box (written
  through the provider's file channel), and the command string only sources and removes it. Secrets passed
  with --env never land in a command line, an exec request's command text or the guest's process list.
- A create that fails after the box was made: when the cleanup fails too, the error carries `box_id` so the
  host keeps the ledger row live and `ls`/`reap` can delete the box later.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable

from ..contract import ProviderError

ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Prints a fresh 0700 dir for the env file (mktemp -d makes it 0700 whatever the umask).
MKENVDIR = "mktemp -d /tmp/allbox-env.XXXXXXXX"


def check_env(env: dict | None) -> dict[str, str]:
    """env as str to str, every name a shell name (else bad_request)."""
    out = {}
    for k, v in (env or {}).items():
        if not ENV_NAME.match(str(k)):
            raise ProviderError(f"bad env name {k!r}", "bad_request")
        out[str(k)] = str(v)
    return out


def env_file(env: dict[str, str]) -> bytes:
    """The env file body: one `export NAME='value'` line per variable."""
    return "".join(f"export {k}={shlex.quote(v)}\n" for k, v in check_env(env).items()).encode()


def sourced(cmd: str, cwd: str | None, env_dir: str | None) -> str:
    """cmd with the env file in env_dir sourced and removed first, then cwd applied. No value is in it."""
    pre = ""
    if env_dir:
        d = shlex.quote(env_dir.rstrip("/"))
        pre = f". {d}/env || exit 125; rm -rf {d}; "
    if cwd:
        pre += f"cd {shlex.quote(cwd)} && "
    return pre + cmd


def env_dir_of(out: str) -> str:
    """The dir MKENVDIR printed (checked, so a stray line can never become a path)."""
    for line in reversed((out or "").strip().splitlines()):
        line = line.strip()
        if re.match(r"^/tmp/allbox-env\.[A-Za-z0-9]+$", line):
            return line
    raise ProviderError("could not make the env dir in the box", "other")


def pack_cmd(pack_remote_cmd: Callable[[str, str], str], remote: str, tgz: str) -> str:
    """The get tar command with the missing path check (exit 3) first, before its `set -e`: in a login bash on
    e2b and depot boxes, `set -e; test -e X || exit 3` exits 1, not 3, so a missing path read as a tar failure."""
    q = shlex.quote(remote.rstrip("/") or "/")
    return f"test -e {q} || exit 3; " + pack_remote_cmd(remote, tgz)


def orphan(err: BaseException, box_id: str, cleanup_err: BaseException, scrub: Callable[[str], str] = str):
    """The create error when cleaning up the half made box failed too: kind of the first error, box_id set."""
    kind = err.kind if isinstance(err, ProviderError) else "other"
    e = ProviderError(
        scrub(f"{err}; cleanup of box {box_id} failed too ({type(cleanup_err).__name__}: {cleanup_err})"), kind
    )
    e.box_id = box_id
    return e


def cleanup_or_raise(err: BaseException, box_id: str, destroy: Callable[[], object]) -> None:
    """destroy() the half made box; when that fails, raise the orphan error (with box_id) instead of err."""
    try:
        destroy()
    except Exception as ce:  # noqa: BLE001
        from .. import keys

        raise orphan(err, box_id, ce, keys.scrub) from None
