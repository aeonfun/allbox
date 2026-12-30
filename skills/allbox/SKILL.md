---
name: allbox
description: "Runs code in a cloud sandbox (e2b, daytona, depot, luxor, nirvana, dedalus, quietrobot, azure, blacksmith) through the allbox CLI or MCP server: route to a provider, create with a TTL, exec, put/get, rm. Use for any isolated box, VM or sandbox task, or to pick a provider."
---

# allbox: one safe CLI for many sandbox providers

`allbox` creates, uses and deletes sandboxes on many providers with the same commands and the same
safety rules. Use it instead of a provider's own CLI when you start a box for a task.

## When to use a sandbox

- Running untrusted code, a repo's build or tests, or anything that installs packages system-wide.
- A job needs more CPU, RAM, a GPU, Docker, arm64 or a clean Linux the local machine does not have.
- Many jobs in parallel, or a long job that should not hold the local machine.

Not needed for reading files, small scripts you trust, or work the local machine does fine.

## Pick a provider

`allbox route` does this for you and says why each other provider is out. The order it follows
(pick the first that fits):

1. **e2b**: default small throwaway box (up to 8 vCPU / 8 GiB, under 24 h), code interpreter, public URL, pause/resume.
2. **daytona**: Docker in Docker or compose, GPUs, any OCI image, bench boxes.
3. **depot**: native arm64, fast Docker builds, snapshot/restore, under 24 h.
4. **luxor**: 8 to 32 vCPU / up to 128 GiB, many boxes at once, memory-keeping pause.
5. **Big CPU or RAM box, cheapest first**: nirvana (up to 64 vCPU, SSH, own IP) > azure (up to 64 vCPU / 512 GB, runs over 24 h) > depot (most expensive per vCPU).
6. **dedalus**: persistent disk that survives sleep, no 24 h cap.
7. **quietrobot**: network mode enforced and changed live, up to 8 vCPU / 16 GiB, no 24 h cap.
8. **blacksmith**: CI runners (Testboxes) only, never a general box (route skips it unless allowed).

`local` (subprocess or Docker on this machine) is for tests and offline use; route only picks it when allowed.
Each provider has its own skill (`allbox-e2b`, `allbox-daytona`, ...) with setup, limits, prices and gotchas.

## Commands

```sh
allbox doctor                                    # keys, CLIs and SDKs per provider, with install hints
allbox providers                                 # capabilities, limits, list price, key present, built or stub
allbox route --cpu 4 --mem 8 --network none      # which provider fits, and why the others do not

allbox create --cpu 2 --mem 4 --ttl 30 --name job1            # routed; or -p e2b
allbox create -p daytona --cpu 2 --mem 4 --ttl 30 --dry-run   # plan and price only, creates nothing
allbox put job1 ./src /work/src --skip .git
allbox exec job1 -- 'cd /work/src && make test'               # streams, exits with the command's code
allbox get job1 /work/src/out ./out
allbox start job1 --name build -- 'make -j4 all'                # detached background job; prints its job id
allbox logs job1 build --follow                                # stream its output until it ends (Ctrl-C stops reading only)
allbox wait job1 build --timeout 600                           # exits with the job's code (124 on timeout)
allbox sync ./src job1:/work/src                               # only changed files (sha256 + mode); .gitignore honored
allbox sync job1:/work/src/out ./out --delete --dry-run        # plan first; --watch re-syncs on change
allbox extend job1 30                                          # new TTL: 30 min from now
allbox ls                                                      # your boxes; expired ones flagged
allbox cost                                                    # spend so far and to TTL (list-price estimate)
allbox rm job1                                                 # or: allbox rm --mine
allbox reap                                                    # delete your boxes past their TTL
```

Create flags: `-p NAME`, `--cpu N`, `--mem GIB`, `--disk GIB`, `--network none|package|open`, `--host H`
(extra allowed host for `package`), `--arch x64|arm64`, `--image REF`, `--ttl MIN`, `--max-usd USD`,
`--name`, `--label K=V`, `--dry-run`, `--from SNAPSHOT`, `--fallback P2,P3` (providers to try after `-p NAME`),
`--no-fallback`. A routed create that fails before any box exists (quota, key, size, rate, a clear outage) tries
the next provider `allbox route` lists under `create tries`; an unknown outcome (timeout) never does: check
`allbox ls`. `--from SNAPSHOT` never falls back (the snapshot lives on one provider); for a provider-specific
`--image` template name the provider with `-p`. Route also takes `--gpu --docker --snapshots --pause --persistent --image --allow NAME`.

Optional ops (only where the provider has them; else `provider X cannot <op>`, kind `unsupported`):

```bash
allbox snapshot job1                     # save it (--no-wait: answer at once while it saves)
allbox snapshots                         # your snapshots and their state
allbox create --from SNAP --ttl 30       # a box from your snapshot (on the provider that made it)
allbox snapshot-rm -p e2b SNAP           # drop it when done: snapshots have no TTL
allbox pause job1; allbox resume job1    # the TTL keeps counting while paused
allbox url job1 8000                     # public URL of a port; --show-token only if it needs a token
allbox net job1 none                     # change the network of a running box (enforced modes only)
```

Drop the snapshots you made when done, and never paste a `--show-token` URL anywhere public (anyone with it
gets in).

Work in `/work` (made by create, owned by the user exec runs as). A box is named by its name, id or ledger key.

Background jobs (any provider, built on exec): `allbox start BOX [--cwd --env K=V --name N] -- CMD` returns a job
id; `allbox jobs BOX` lists them (running / exited / killed / lost, exit code, start time); `logs BOX JOB
[--follow --tail N --stderr]`; `wait BOX JOB [--timeout S]`; `kill BOX JOB [--signal TERM|KILL]` (the whole
process group); `write BOX JOB DATA|-` and `close-stdin BOX JOB` for its stdin. JOB = id or name. Use a job for
anything longer than a few minutes or a server, instead of a long `exec`. Jobs end with the box.

**Keyed APIs from a box (egress proxy):** never copy an API key into a box. If the user runs `allbox proxy serve`
(config `proxy.url` + `proxy.secret`), create with `--cred api.anthropic.com` (comma list, repeatable): every
`allbox exec` and `allbox start` job then has `ANTHROPIC_BASE_URL` / `OPENAI_BASE_URL` / `OPENROUTER_BASE_URL` and the matching key var
set to a box token, plus `ALLBOX_PROXY_URL` and `ALLBOX_PROXY_TOKEN` for other hosts
(`$ALLBOX_PROXY_URL/h/<host>/<path>`, header `x-allbox-token`). The token works only for those hosts and ends
with the box's TTL. Not with `--network none` or `--keep`. Setup: docs/connect.md step 11.

## Safety rules (always)

- **Always set `--ttl`** to the time the job needs plus a margin. Default is 60 min. `--ttl 0 --keep` (no end)
  only when the user asks for a box that outlives the session.
- **`rm` when done**, even after a failure. Check `allbox ls` at the end of a task: nothing of yours should be left.
- **Only your boxes.** Commands refuse a box this install did not create (exit 2), and a `rm` list with one
  foreign box is refused whole. `ls --all` shows other boxes read-only: never try to delete them by other means.
- **Never bulk-delete with a provider's own CLI** (`--all`, tag or org-wide deletes): it would kill other people's boxes.
- **Cost cap**: a create whose list price x TTL is over the cap (default $5) is refused (exit 4) and the
  error says the `--max-usd` that would pass. Raise it only when the user agrees to the cost.
- **Network**: ask `--network none` for untrusted code when the provider enforces it; a mode the provider
  cannot enforce is refused, never "best effort".
- Never print or paste keys. allbox reads them from env vars (or `pass:` / `cmd:` sources in config) and scrubs them from errors.

## JSON output

Add `--json` to any command for one JSON object on stdout.

- `create`: `{"key","provider","id","name","created","expires","network","cpu","mem_gib","disk_gib","rate_usd_h","max_usd","expired","run_h","usd","attempts"}`
  (`attempts`: one `{"provider","try","ok"}` or `{"provider","try","kind","error"}` per try; a failed create's error has it too)
- `create --dry-run`: `{"dry_run":true,"provider","request","ttl_min","rate_usd_h","est_usd","max_usd","route"?,"fallback"}`
- `exec`: `{"exit","stdout","stderr"}`; exit 124 = timed out
- `start` / `jobs` / `wait` / `kill`: job rows `{"job","name","state","exit","pid","started","ended","signal","cmd"}`
  (`wait` adds `timed_out`, `kill` adds `sent`); `logs`: `{"data","offset","size","state","exit"}`
- `ls`: `{"boxes":[...],"expired":N,"foreign"?:[{"provider","id","mine":false,"read_only":true}]}`
- `rm`: `{"removed":[{"key","provider","id","state":"deleted|gone","usd"}],"dry_run"}`
- `route`: `{"pick","ranked":[{"name","rate_usd_h","est_usd"}],"excluded":[{"name","why":[...]}]}`
- `cost`: `{"boxes":[{"run_h","usd","projected_usd_to_ttl"}],"total_usd","note"}`
- errors: `{"error","kind","exit"}`

Exit codes: 0 ok, 1 provider or other error, 2 refused by a guard, 4 over the cost cap, 64 usage error;
`exec` exits with the command's own code. Error kinds: `size`, `quota`, `rate` (retry soon), `outage`,
`auth`, `credit`, `image`, `gone`, `transfer`, `unsupported`, `bad_request`, `refused`, `cost`, `other`.

## MCP server

`allbox mcp` serves the same operations as MCP tools over stdio (`pip install 'allbox[mcp]'`). Claude Code:
`claude mcp add allbox -- allbox mcp`. Tools: providers, route, create, exec, put, get, sync (no watch), ls, rm,
extend, cost, reap, doctor, snapshot, snapshots, snapshot_rm, pause, resume, url, net, start_job, job_status,
job_logs, wait_job, kill_job, write_job_stdin. `create` requires `ttl_min`; a higher cost cap needs `max_usd` plus
`max_usd_reason`; `creds` only for hosts in config `mcp.proxy_hosts`.

## Setup

```sh
pip install allbox                 # core + local
pip install 'allbox[e2b]'          # plus a provider SDK: e2b, daytona, luxor, mcp, or all
export E2B_API_KEY=...             # each provider skill names its key
allbox doctor
```

Optional config `~/.config/allbox/config.toml`: `max_usd`, `default_ttl_min`, and per provider `key`
(`env:NAME`, `pass:ENTRY`, `cmd:COMMAND`, `file:PATH`), `max = {cpu, mem_gib}` (your plan's limits), `options`, `off`.
