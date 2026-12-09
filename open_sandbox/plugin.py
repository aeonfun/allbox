"""The JSON plug-in protocol: both sides.

Plug-in side (serve): an executable answers `<exe> <op>` with the request JSON on stdin and one
response JSON line on stdout, exit 0. On failure it prints {"error": "...", "kind": "..."} and exits
non-zero. The key arrives in env OSB_SECRET, the provider's config table as JSON in OSB_CONFIG.
`<exe> capabilities` prints the Capabilities JSON. An exec request with "stream": true may print
event lines {"stream": "stdout"|"stderr", "data": "..."} before its final response line.

Host side (ExternalProvider): runs such an executable for each op.

Any built-in provider can run as a plug-in too: `python -m open_sandbox.plugin <provider> <op>`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading

from . import ENV, keys
from .contract import Capabilities, OutputFn, Provider, ProviderError, classify

SECRET_ENV = f"{ENV}_SECRET"
CONFIG_ENV = f"{ENV}_CONFIG_JSON"
EXEC_GRACE_S = 120
OP_TIMEOUT_S = 900


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def serve(provider: Provider, argv: list[str] | None = None) -> int:
    """Run one op of provider as a plug-in process. Returns the exit code."""
    argv = sys.argv[1:] if argv is None else argv
    op = argv[0] if argv else ""
    keys.remember(provider.secret)
    try:
        raw = "" if op == "capabilities" else sys.stdin.read()
        req = json.loads(raw) if raw.strip() else {}
        if not isinstance(req, dict):
            raise ProviderError("request must be a JSON object", "bad_request")
        on_output = None
        if op == "exec" and req.get("stream"):

            def on_output(stream: str, data: str) -> None:
                _emit({"stream": stream, "data": keys.scrub(data)})

        out = provider.call(op, req, on_output=on_output)
        _emit(out)
        return 0
    except Exception as e:  # noqa: BLE001 - every failure becomes an error line
        _emit({"error": keys.scrub(f"{type(e).__name__}: {e}"), "kind": classify(e)})
        return 1


def serve_env(provider_cls: type[Provider], argv: list[str] | None = None) -> int:
    """serve() a provider class built from the plug-in env (OSB_SECRET, OSB_CONFIG_JSON)."""
    secret = os.environ.pop(SECRET_ENV, "")
    cfg = json.loads(os.environ.get(CONFIG_ENV) or "{}")
    return serve(provider_cls(secret=secret, config=cfg), argv)


def _parse_last(text: str) -> dict | None:
    for line in reversed(text.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                return None
    return None


class ExternalProvider(Provider):
    """A provider backed by an executable on PATH (osb-provider-<name>) or a configured path."""

    def __init__(self, name: str, exe: str, secret: str = "", config: dict | None = None):
        super().__init__(secret, config)
        self.name = name
        self.exe = exe
        self._caps: Capabilities | None = None

    def _env(self) -> dict:
        env = dict(os.environ)
        env[SECRET_ENV] = self.secret or ""
        env[CONFIG_ENV] = json.dumps(self.config or {})
        return env

    def capabilities(self) -> Capabilities:
        if self._caps is None:
            out = self._run("capabilities", {})
            out.setdefault("name", self.name)
            self._caps = Capabilities.from_json(out)
        return self._caps

    def call(self, op: str, req: dict, on_output: OutputFn | None = None) -> dict:
        if op == "capabilities":
            return self.capabilities().to_json()
        if op == "exec" and on_output is not None:
            return self._run_stream(req, on_output)
        return self._run(op, req)

    def _timeout(self, op: str, req: dict) -> float | None:
        if op == "exec":
            t = req.get("timeout_s")
            return None if not t else float(t) + EXEC_GRACE_S
        return OP_TIMEOUT_S

    def _fail(self, op: str, rc: int, stdout: str, stderr: str) -> ProviderError:
        err = _parse_last(stdout) or _parse_last(stderr)
        if err and "error" in err:
            return ProviderError(keys.scrub(str(err["error"])), str(err.get("kind") or "other"))
        tail = (stderr.strip().splitlines() or [""])[-1]
        return ProviderError(keys.scrub(f"{self.name} {op}: exit {rc}: {tail[:500]}"), "other")

    def _run(self, op: str, req: dict) -> dict:
        try:
            p = subprocess.run(
                [self.exe, op],
                input=json.dumps(req),
                capture_output=True,
                text=True,
                env=self._env(),
                timeout=self._timeout(op, req),
            )
        except subprocess.TimeoutExpired:
            raise ProviderError(f"{self.name} {op}: plug-in gave no answer in time", "outage") from None
        except OSError as e:
            raise ProviderError(f"{self.name}: cannot run plug-in ({e.strerror})", "other") from None
        if p.returncode != 0:
            raise self._fail(op, p.returncode, p.stdout, p.stderr)
        out = _parse_last(p.stdout)
        if out is None:
            raise ProviderError(f"{self.name} {op}: plug-in answered no JSON", "other")
        return out

    def _run_stream(self, req: dict, on_output: OutputFn) -> dict:
        req = {**req, "stream": True}
        p = subprocess.Popen(
            [self.exe, "exec"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self._env(),
        )
        err_buf: list[str] = []
        t = threading.Thread(target=lambda: err_buf.append(p.stderr.read()), daemon=True)
        t.start()
        p.stdin.write(json.dumps(req))
        p.stdin.close()
        last: dict | None = None
        rest: list[str] = []
        for line in p.stdout:
            s = line.strip()
            try:
                obj = json.loads(s) if s.startswith("{") else None
            except json.JSONDecodeError:
                obj = None
            if isinstance(obj, dict) and "stream" in obj and "data" in obj:
                on_output(str(obj["stream"]), str(obj["data"]))
            elif isinstance(obj, dict):
                last = obj
            else:
                rest.append(line)
        try:
            rc = p.wait(timeout=self._timeout("exec", req))
        except subprocess.TimeoutExpired:
            p.kill()
            raise ProviderError(f"{self.name} exec: plug-in gave no answer in time", "outage") from None
        t.join(timeout=5)
        if rc != 0:
            if last and "error" in last:
                raise ProviderError(keys.scrub(str(last["error"])), str(last.get("kind") or "other"))
            raise self._fail("exec", rc, "".join(rest), "".join(err_buf))
        if last is None:
            raise ProviderError(f"{self.name} exec: plug-in answered no JSON", "other")
        return last


def main(argv: list[str] | None = None) -> int:
    """python -m open_sandbox.plugin <builtin provider> <op>"""
    from .registry import builtin_class

    argv = sys.argv[1:] if argv is None else argv
    if len(argv) < 2:
        print("usage: python -m open_sandbox.plugin <provider> <op>", file=sys.stderr)
        return 64
    cls = builtin_class(argv[0])
    if cls is None:
        _emit({"error": f"no built-in provider {argv[0]!r}", "kind": "bad_request"})
        return 1
    return serve_env(cls, argv[1:])


if __name__ == "__main__":
    sys.exit(main())
