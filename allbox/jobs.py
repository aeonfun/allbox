"""Background jobs in a box, on every provider, built only on the `exec` op.

`start` writes a small job folder in the box and launches the command detached (its own session via
`setsid`, else `set -m` for its own process group), so it outlives the exec call. Everything is plain
POSIX sh (busybox and alpine too); every value that reaches the shell is quoted with shlex.

Job folder: `${HOME:-/tmp}/.allbox-jobs/<id>/` holding
  cmd    the command (run with `sh cmd`)       out, err   its stdout and stderr
  pid    the job's process group leader         exit       its exit code, written when it ends
  in     a FIFO for stdin, held open until `close-stdin` (inpid = the holder)
  name, start, end, killed (the signal sent by `kill`)

States: running, exited (exit code known), killed (signalled and its wrapper died before writing an
exit code, e.g. KILL), lost (gone with no exit code and no kill, e.g. the box restarted).
The box's own folder ($HOME) keeps jobs apart per box, also for the local provider.
"""

from __future__ import annotations

import re
import secrets
import shlex
import time
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from .contract import ProviderError

if TYPE_CHECKING:  # pragma: no cover
    from .core import Client

ROOT = '"${HOME:-/tmp}/.allbox-jobs"'
JOB_ID = re.compile(r"^j[0-9a-f]{10}$")
JOB_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SIGNAL = re.compile(r"^(?:SIG)?([A-Z][A-Z0-9+]{0,11}|[0-9]{1,2})$")
SIGNUM = {"HUP": 1, "INT": 2, "QUIT": 3, "KILL": 9, "USR1": 10, "USR2": 12, "TERM": 15}
CHUNK = 512 * 1024  # log bytes per exec call (exec output is capped at 1 MiB per stream)
STDIN_CHUNK = 32 * 1024  # stdin bytes per exec call (a pipe holds 64 KiB; argv strings up to 128 KiB)
CALL_S = 60  # timeout for one bookkeeping exec

# The wrapper, run as `sh run.sh DIR` in its own session. It traps TERM/INT/HUP so it lives to write the
# exit code after a group kill; the command itself runs with default signal handling.
RUN_SH = r"""D=$1
echo $$ > "$D/pid.tmp" && mv "$D/pid.tmp" "$D/pid"
sleep 2147483647 > "$D/in" 2>/dev/null < /dev/null &
echo $! > "$D/inpid"
trap 'got=1' TERM INT HUP
sh "$D/cmd" < "$D/in" > "$D/out" 2> "$D/err" &
c=$!
while :; do
  wait "$c"; code=$?
  kill -0 "$c" 2>/dev/null || break
done
if [ -s "$D/inpid" ]; then kill "$(cat "$D/inpid")" 2>/dev/null; fi
rm -f "$D/inpid"
date -u +%Y-%m-%dT%H:%M:%SZ > "$D/end"
echo "$code" > "$D/exit.tmp" && mv "$D/exit.tmp" "$D/exit"
"""

# One status line per job: @job id name pid start end exit alive killed cmd (tabs; cmd last, may hold tabs)
_STATUS_FN = r"""st() {
  D=$1; id=${D##*/}
  pid=$(cat "$D/pid" 2>/dev/null); name=$(cat "$D/name" 2>/dev/null)
  start=$(cat "$D/start" 2>/dev/null); end=$(cat "$D/end" 2>/dev/null)
  ex=$(cat "$D/exit" 2>/dev/null); kd=$(cat "$D/killed" 2>/dev/null)
  alive=0
  if [ -z "$ex" ] && [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then alive=1; fi
  c=$(head -n 1 "$D/cmd" 2>/dev/null | cut -c1-200)
  printf '@job\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$id" "$name" "$pid" "$start" "$end" "$ex" "$alive" "$kd" "$c"
}
"""


def _q(s: str) -> str:
    return shlex.quote(str(s))


def _dir(job_id: str) -> str:
    return f"D={ROOT}/{_q(job_id)}\n"


def _check_id(job_id: str) -> str:
    if not JOB_ID.match(job_id or ""):
        raise ProviderError(f"bad job id {job_id!r}", "bad_request")
    return job_id


def _parse(stdout: str) -> list[dict]:
    jobs = []
    for line in stdout.splitlines():
        if not line.startswith("@job\t"):
            continue
        f = line.split("\t", 9)
        f += [""] * (10 - len(f))
        _, jid, name, pid, start, end, ex, alive, killed, cmd = f
        if ex.strip().lstrip("-").isdigit():
            state, code = "exited", int(ex.strip())
        elif alive == "1":
            state, code = "running", None
        elif killed:
            state, code = "killed", None
        elif not pid:
            state, code = "starting", None
        else:
            state, code = "lost", None
        jobs.append(
            {
                "job": jid,
                "name": name,
                "state": state,
                "exit": code,
                "pid": int(pid) if pid.isdigit() else None,
                "started": start or None,
                "ended": end or None,
                "signal": killed or None,
                "cmd": cmd,
            }
        )
    jobs.sort(key=lambda j: (j["started"] or "", j["job"]))
    return jobs


def _run(client: Client, target: str, script: str, timeout_s: float = CALL_S, **kw) -> dict:
    return client.exec(target, script, timeout_s=timeout_s, **kw)


# ------------------------------------------------------------ ops


def start(client: Client, target: str, cmd: str, cwd: str = "", env: dict | None = None, name: str = "") -> dict:
    """Launch cmd detached; returns the job row. cwd and env reach the job through the exec call."""
    if not str(cmd or "").strip():
        raise ProviderError("start needs a command", "bad_request")
    if name and not JOB_NAME.match(name):
        raise ProviderError(f"job name {name!r}: letters, digits, . _ - (up to 64)", "bad_request")
    job_id = "j" + secrets.token_hex(5)
    script = (
        _dir(job_id)
        + 'mkdir -p "$D" || exit 70\n'
        + f'chmod 700 {ROOT} "$D" 2>/dev/null\n'
        + 'mkfifo "$D/in" || { echo "@err mkfifo failed" >&2; exit 70; }\n'
        + f'printf "%s\\n" {_q(cmd)} > "$D/cmd"\n'
        + f'printf "%s\\n" {_q(name)} > "$D/name"\n'
        + f'printf "%s" {_q(RUN_SH)} > "$D/run.sh"\n'
        + 'date -u +%Y-%m-%dT%H:%M:%SZ > "$D/start"\n'
        + "if command -v setsid >/dev/null 2>&1; then\n"
        + '  setsid sh "$D/run.sh" "$D" < /dev/null > /dev/null 2>&1 &\n'
        + "else\n"
        + '  set -m; sh "$D/run.sh" "$D" < /dev/null > /dev/null 2>&1 &\n'
        + "fi\n"
        + "i=0\n"
        + 'while [ ! -s "$D/pid" ] && [ "$i" -lt 200 ]; do sleep 0.05 2>/dev/null || sleep 1; i=$((i+1)); done\n'
        + _STATUS_FN
        + 'st "$D"\n'
    )
    out = _run(client, target, script, cwd=cwd, env=env)
    rows = _parse(out["stdout"])
    if out["exit"] != 0 or not rows:
        raise ProviderError(f"job start failed (exit {out['exit']}): {out['stderr'].strip()[-300:]}", "other")
    return rows[0]


def jobs(client: Client, target: str) -> list[dict]:
    script = (
        f"R={ROOT}\n"
        + '[ -d "$R" ] || exit 0\n'
        + _STATUS_FN
        + 'for D in "$R"/j*; do [ -d "$D" ] && st "$D"; done\n'
        + "exit 0\n"
    )
    out = _run(client, target, script)
    if out["exit"] != 0:
        raise ProviderError(f"job list failed: {out['stderr'].strip()[-300:]}", "other")
    return _parse(out["stdout"])


def resolve(client: Client, target: str, job: str) -> str:
    """A job id as given, or the newest job with that name."""
    job = str(job or "").strip()
    if JOB_ID.match(job):
        return job
    if not JOB_NAME.match(job):
        raise ProviderError(f"bad job id or name {job!r}", "bad_request")
    hits = [j for j in jobs(client, target) if j["name"] == job]
    if not hits:
        raise ProviderError(f"no job named {job!r} in this box (`allbox jobs BOX` lists them)", "bad_request")
    return hits[-1]["job"]


def status(client: Client, target: str, job: str) -> dict:
    jid = resolve(client, target, job)
    script = _dir(jid) + '[ -d "$D" ] || { echo "@nojob"; exit 0; }\n' + _STATUS_FN + 'st "$D"\n'
    out = _run(client, target, script)
    rows = _parse(out["stdout"])
    if not rows:
        raise ProviderError(f"no job {jid} in this box", "bad_request")
    return rows[0]


def logs(
    client: Client,
    target: str,
    job: str,
    offset: int = 0,
    tail: int = 0,
    stderr: bool = False,
    max_bytes: int = CHUNK,
) -> dict:
    """One read of the job's log. tail = last N lines (then offset is ignored); else bytes from offset.

    Returns data, offset (where the next read starts), size, state and exit. The state is read before the
    size, so state != running and offset == size means the log is complete.
    """
    jid = resolve(client, target, job)
    return _chunk(client, target, jid, int(offset), int(tail), stderr, int(max_bytes))


def _chunk(client: Client, target: str, jid: str, offset: int, tail: int, stderr: bool, max_bytes: int) -> dict:
    stream = "err" if stderr else "out"
    max_bytes = max(1, min(int(max_bytes), CHUNK))
    script = (
        _dir(jid)
        + '[ -d "$D" ] || { echo "@nojob"; exit 0; }\n'
        + _STATUS_FN
        + 'st "$D"\n'
        + f'F="$D/{stream}"; [ -f "$F" ] || : > "$F"\n'
        + 'S=$(wc -c < "$F" | tr -d " "); S=$((S+0))\n'
        + f"O={max(0, offset)}; T={max(0, tail)}; M={max_bytes}\n"
        + 'if [ "$O" -gt "$S" ]; then O=$S; fi\n'
        + 'if [ "$T" -gt 0 ]; then\n'
        + '  echo "@log $S $S"; head -c "$S" "$F" | tail -n "$T" | tail -c "$M"\n'
        + "else\n"
        + '  E=$((O+M)); if [ "$E" -gt "$S" ]; then E=$S; fi\n'
        + '  echo "@log $E $S"\n'
        + '  if [ "$E" -gt "$O" ]; then tail -c +$((O+1)) "$F" | head -c $((E-O)); fi\n'
        + "fi\n"
    )
    out = _run(client, target, script)
    text = out["stdout"]
    if text.startswith("@nojob"):
        raise ProviderError(f"no job {jid} in this box", "bad_request")
    head, sep, rest = text.partition("\n@log ")
    rows = _parse(head)
    if not sep or not rows:
        raise ProviderError(f"job logs failed (exit {out['exit']}): {out['stderr'].strip()[-300:]}", "other")
    nums, _, data = rest.partition("\n")
    end, size = (int(x) for x in nums.split()[:2])
    row = rows[0]
    return {
        "job": jid,
        "stream": "stderr" if stderr else "stdout",
        "data": data,
        "offset": end,
        "size": size,
        "state": row["state"],
        "exit": row["exit"],
    }


def follow(
    client: Client,
    target: str,
    job: str,
    tail: int = 0,
    stderr: bool = False,
    interval_s: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[dict]:
    """Chunks until the job is done and its log fully read. Ctrl-C just stops reading (the job runs on)."""
    jid = resolve(client, target, job)
    c = _chunk(client, target, jid, 0, tail, stderr, CHUNK)
    while True:
        yield c
        done = c["state"] != "running" and c["state"] != "starting"
        if done and c["offset"] >= c["size"]:
            return
        if c["offset"] >= c["size"]:
            sleep(interval_s)
        c = _chunk(client, target, jid, c["offset"], 0, stderr, CHUNK)


def wait(
    client: Client,
    target: str,
    job: str,
    timeout_s: float = 0,
    slice_s: float = 20,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """Wait until the job ends. Returns its status row plus timed_out. timeout_s 0 = no limit."""
    jid = resolve(client, target, job)
    t0 = clock()
    while True:
        left = None if not timeout_s else timeout_s - (clock() - t0)
        sl = slice_s if left is None else max(0.0, min(slice_s, left))
        n = int(sl * 5)
        script = (
            _dir(jid)
            + '[ -d "$D" ] || { echo "@nojob"; exit 0; }\n'
            + f'n=0\nwhile [ ! -f "$D/exit" ] && [ "$n" -lt {n} ]; do\n'
            + '  p=$(cat "$D/pid" 2>/dev/null)\n'
            + '  if [ -n "$p" ] && ! kill -0 "$p" 2>/dev/null; then break; fi\n'
            + "  sleep 0.2 2>/dev/null || { sleep 1; n=$((n+4)); }\n"
            + "  n=$((n+1))\n"
            + "done\n"
            + _STATUS_FN
            + 'st "$D"\n'
        )
        out = _run(client, target, script, timeout_s=sl + CALL_S)
        rows = _parse(out["stdout"])
        if not rows:
            raise ProviderError(f"no job {jid} in this box", "bad_request")
        row = rows[0]
        if row["state"] not in ("running", "starting"):
            return {**row, "timed_out": False}
        if left is not None and clock() - t0 >= timeout_s:
            return {**row, "timed_out": True}


def kill(client: Client, target: str, job: str, signal: str = "TERM") -> dict:
    """Signal the job's whole process group (the command and everything it started)."""
    sig = str(signal or "TERM").strip().upper()
    m = SIGNAL.match(sig)
    if not m:
        raise ProviderError(f"bad signal {signal!r} (a name like TERM or KILL, or a number)", "bad_request")
    sig = m.group(1)
    flag = f"-{sig}" if sig.isdigit() else f"-s {sig}"
    jid = resolve(client, target, job)
    script = (
        _dir(jid)
        + '[ -d "$D" ] || { echo "@nojob"; exit 0; }\n'
        + 'p=$(cat "$D/pid" 2>/dev/null)\n'
        + 'if [ ! -f "$D/exit" ] && [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then\n'
        + f'  echo {_q(sig)} > "$D/killed"\n'
        + f'  kill {flag} -- "-$p" 2>/dev/null || kill {flag} "-$p" 2>/dev/null || kill {flag} "$p" 2>/dev/null\n'
        + "  echo @sent\n"
        + "fi\n"
        + "sleep 0.2 2>/dev/null || sleep 1\n"
        + _STATUS_FN
        + 'st "$D"\n'
    )
    out = _run(client, target, script)
    rows = _parse(out["stdout"])
    if not rows:
        raise ProviderError(f"no job {jid} in this box", "bad_request")
    return {**rows[0], "sent": "@sent" in out["stdout"], "signal_sent": sig}


def write(client: Client, target: str, job: str, data: str) -> dict:
    """Write text to the job's stdin (the FIFO). Fails when the job ended or stdin was closed."""
    jid = resolve(client, target, job)
    data = str(data or "")
    if "\0" in data:
        raise ProviderError("stdin data cannot hold NUL bytes", "bad_request")
    pieces = [data[i : i + STDIN_CHUNK] for i in range(0, len(data), STDIN_CHUNK)] or [""]
    sent = 0
    for piece in pieces:
        script = (
            _dir(jid)
            + '[ -d "$D" ] || { echo "@nojob"; exit 0; }\n'
            + 'p=$(cat "$D/pid" 2>/dev/null)\n'
            + 'if [ -f "$D/exit" ] || ! kill -0 "$p" 2>/dev/null; then echo "@ended"; exit 0; fi\n'
            + '[ -s "$D/inpid" ] || { echo "@closed"; exit 0; }\n'
            + f"printf '%s' {_q(piece)} 1<>\"$D/in\" && echo @ok\n"
        )
        out = _run(client, target, script, timeout_s=30)
        s = out["stdout"]
        if "@nojob" in s:
            raise ProviderError(f"no job {jid} in this box", "bad_request")
        if "@ended" in s:
            raise ProviderError(f"job {jid} has ended: its stdin is gone", "bad_request")
        if "@closed" in s:
            raise ProviderError(f"job {jid}: stdin was closed", "bad_request")
        if "@ok" not in s:
            raise ProviderError(f"write to job {jid} failed (exit {out['exit']}): {out['stderr'][-300:]}", "other")
        sent += len(piece.encode())
    return {"job": jid, "bytes": sent}


def close_stdin(client: Client, target: str, job: str) -> dict:
    """End the job's stdin (it reads EOF). Idempotent."""
    jid = resolve(client, target, job)
    script = (
        _dir(jid)
        + '[ -d "$D" ] || { echo "@nojob"; exit 0; }\n'
        + 'if [ -s "$D/inpid" ]; then kill "$(cat "$D/inpid")" 2>/dev/null; rm -f "$D/inpid"; fi\n'
        + "echo @ok\n"
    )
    out = _run(client, target, script)
    if "@nojob" in out["stdout"]:
        raise ProviderError(f"no job {jid} in this box", "bad_request")
    return {"job": jid, "stdin": "closed"}


def exit_code(row: dict) -> int:
    """The CLI exit code for a finished job row: its own code, 124 on timeout, 128+N when signalled."""
    if row.get("timed_out"):
        return 124
    if row.get("exit") is not None:
        return int(row["exit"])
    sig = str(row.get("signal") or "")
    if sig.isdigit():
        return 128 + int(sig)
    return 128 + SIGNUM[sig] if sig in SIGNUM else 1
