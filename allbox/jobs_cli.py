"""The `allbox` subcommands for background jobs: start, jobs, logs, wait, kill, write, close-stdin."""

from __future__ import annotations

import sys

from . import CLI, jobs

COMMANDS = ("start", "jobs", "logs", "wait", "kill", "write", "close-stdin")


def add_parsers(add) -> None:
    s = add("start", "start a detached background job in a box; prints its job id")
    s.add_argument("target")
    s.add_argument("command", nargs="*", help="command; put it after -- when it has options")
    s.add_argument("--cwd", default="")
    s.add_argument("--env", action="append", default=[], metavar="K=V")
    s.add_argument("--name", default="", help="a name to find the job by (newest wins)")

    j = add("jobs", "background jobs in a box: state, exit code, start time")
    j.add_argument("target")

    lg = add("logs", "a job's output; --follow streams until the job ends (Ctrl-C stops reading, not the job)")
    lg.add_argument("target")
    lg.add_argument("job", help="job id or name")
    lg.add_argument("--follow", "-f", action="store_true")
    lg.add_argument("--tail", type=int, default=0, metavar="N", help="only the last N lines")
    lg.add_argument("--stderr", action="store_true", help="the job's stderr instead of stdout")
    lg.add_argument("--interval", type=float, default=1.0, metavar="S", help="poll interval with --follow")

    w = add("wait", "wait for a job to end; exits with its exit code (124 on timeout)")
    w.add_argument("target")
    w.add_argument("job")
    w.add_argument("--timeout", type=float, default=0, metavar="S", help="seconds (default 0 = no limit)")

    k = add("kill", "signal a job's whole process group")
    k.add_argument("target")
    k.add_argument("job")
    k.add_argument("--signal", "-s", default="TERM", help="TERM (default), KILL, HUP, a name or number")

    wr = add("write", "write DATA to a job's stdin (- reads it from this stdin)")
    wr.add_argument("target")
    wr.add_argument("job")
    wr.add_argument("data")

    c = add("close-stdin", "close a job's stdin (it reads EOF)")
    c.add_argument("target")
    c.add_argument("job")


def _row(j: dict) -> list[str]:
    ex = "" if j.get("exit") is None else str(j["exit"])
    if j.get("signal") and j["state"] != "running":
        ex = ex or f"sig {j['signal']}"
    return [j["job"], j.get("name") or "", j["state"], ex, j.get("started") or "", j.get("cmd") or ""]


def run(args, client, emit, Usage, kv, quote) -> int:  # noqa: N803 - the cli's Usage class
    cmd = args.cmd
    if cmd == "start":
        command = args.command
        if not command:
            raise Usage("start needs a command after --")
        line = command[0] if len(command) == 1 else " ".join(quote(c) for c in command)
        out = client.start_job(args.target, line, cwd=args.cwd, env=kv(args.env, "--env"), name=args.name)
        emit(args, out, out["job"])
        return 0

    if cmd == "jobs":
        out = client.jobs(args.target)
        rows = [["JOB", "NAME", "STATE", "EXIT", "STARTED", "CMD"]] + [_row(j) for j in out["jobs"]]
        from .cli import _table

        emit(args, out, _table(rows) if out["jobs"] else "no jobs")
        return 0

    if cmd == "logs":
        if not args.follow:
            out = client.job_logs(args.target, args.job, tail=args.tail, stderr=args.stderr)
            emit(args, out, None)
            if not args.json:
                sys.stdout.write(out["data"])
                sys.stdout.flush()
            return 0
        try:
            for chunk in jobs.follow(client, args.target, args.job, tail=args.tail, stderr=args.stderr,
                                     interval_s=max(0.2, args.interval)):  # fmt: skip
                if args.json:
                    emit(args, chunk)
                else:
                    sys.stdout.write(chunk["data"])
                    sys.stdout.flush()
        except KeyboardInterrupt:
            sys.stderr.write(f"\n{CLI}: stopped following; the job runs on\n")
            return 130
        return 0

    if cmd == "wait":
        out = client.wait_job(args.target, args.job, timeout_s=args.timeout)
        code = jobs.exit_code(out)
        text = f"{out['job']} timed out after {args.timeout:g}s (still running)" if out["timed_out"] else None
        emit(args, out, text)
        return code

    if cmd == "kill":
        out = client.kill_job(args.target, args.job, signal=args.signal)
        msg = f"sent {out['signal_sent']} to {out['job']}" if out["sent"] else f"{out['job']} was not running"
        emit(args, out, f"{msg}; state {out['state']}")
        return 0

    if cmd == "write":
        data = sys.stdin.read() if args.data == "-" else args.data
        out = client.write_job_stdin(args.target, args.job, data)
        emit(args, out, f"wrote {out['bytes']} bytes to {out['job']}")
        return 0

    if cmd == "close-stdin":
        out = client.close_job_stdin(args.target, args.job)
        emit(args, out, f"{out['job']} stdin closed")
        return 0
    raise Usage(f"unknown command {cmd}")
