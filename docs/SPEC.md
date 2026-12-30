# Spec

One CLI (`allbox`) and one Python library (`allbox`) to create, use and delete sandboxes on many
providers, with the same safety rules on every one of them.

## Architecture

```
 allbox CLI  /  MCP server  /  library users
            |
          Client (core.py)  -- guard.py (owner labels, refuse foreign, TTL, cost cap)
            |                -- ledger.py (JSONL owner ledger, file lock)
            |                -- router.py (route: pick a provider)
            |                -- reaper.py (detached TTL reaper) + `allbox reap`
            |                -- keys.py (key resolution, scrubbing)
          Registry (registry.py)
            |-- built-in providers: allbox/providers/<name>.py, called in-process
            |-- external plug-ins: any executable `allbox-provider-<name>` on PATH (any language)
```

Every surface (CLI, MCP, library) goes through `Client`, so the safety rules can not be skipped by
picking another entry point. Providers know nothing of owners, ledgers or caps: they answer ops.

Files:

| file | what |
|---|---|
| `allbox/__init__.py` | `NAME`, `CLI` and the names derived from them (env prefix, label keys, plug-in prefix) |
| `contract.py` | ops, error kinds, `Capabilities`, `Price`, `Provider` base class, helpers |
| `plugin.py` | the JSON protocol, both sides: `serve()` for plug-ins, `ExternalProvider` for the host |
| `registry.py` | built-in table, PATH scan, config overrides, key lookup |
| `core.py` | `Client`: create, exec, put, get, ls, rm, extend, cost, route, providers, reap, doctor |
| `jobs.py`, `jobs_cli.py` | background jobs over the `exec` op (start, jobs, logs, wait, kill, stdin) and their CLI |
| `guard.py` | labels, ownership checks, TTL and size rules, cost cap |
| `ledger.py` | the owner ledger |
| `reaper.py` | the detached TTL reaper process |
| `router.py` | requirement matching and the routing order |
| `keys.py` | key sources and scrubbing |
| `config.py` | XDG paths, config file, owner id |
| `proxy.py` | the egress proxy: box tokens, `allbox proxy serve` (see "Egress proxy") |
| `cli.py` | the `allbox` command |
| `providers/*.py` | one file per provider |

## Provider plug-in contract

A provider answers **ops**. Each op takes one JSON object and returns one JSON object.

- **Built-in** providers subclass `contract.Provider` and implement `op_<name>(req) -> dict`
  (`op_exec(req, on_output=None)` may stream). They run in-process.
- **External** plug-ins are executables called as `<exe> <op>`: request JSON on stdin, one response JSON
  line on stdout, exit 0. Found as `allbox-provider-<name>` on PATH, or set by config
  `providers.<name>.plugin = "/path"`. Python plug-ins can reuse `allbox.plugin.serve_env(MyProvider)`.
- Every built-in also runs as a plug-in: `python -m allbox.plugin <name> <op>` (used by the
  contract tests, and handy to debug a provider by hand).

Plug-in process env:

| env | value |
|---|---|
| `ALLBOX_SECRET` | the provider key (never on argv; empty for `auth = cli/none`) |
| `ALLBOX_CONFIG_JSON` | the provider's `options` table from config, as JSON |

Nothing else of the host env gets in but a short allow list (`PATH`, `HOME`, `LANG`, `LC_*`, `TERM`, `TZ`, `TMPDIR`,
`USER`, `LOGNAME`, `SHELL`, and the state dir names `ALLBOX_STATE_DIR` and `XDG_STATE_HOME`, so a plug-in keeps its
ledgers and local boxes where the host does) and the names listed in config `providers.<name>.env` (e.g. a cloud CLI's config dir).
So a plug-in only ever sees its own key: never another provider's key, nor the host's config path.

Failure: exit non-zero and print `{"error": "text", "kind": "KIND"}` on stdout (or as the last stderr line).
The host scrubs the text again before showing it. A `create` that made a box but could not finish or clean it up
adds `"box_id": "ID"`: the host keeps that box in its ledger (an orphan row) and deletes it on the next reap.

Streaming: an `exec` request carries `"stream": true` when the host wants live output. The plug-in may then
print event lines `{"stream": "stdout"|"stderr", "data": "..."}` before its final response line. A plug-in
that ignores `stream` still works (output arrives at the end).

Rules for every provider:

- Stateless: every op names the box id. State a provider needs (a name map, SSH keys) lives under the
  state dir in `providers/<name>/`.
- `create` makes `/work` owned by the user `exec` runs as.
- Keep the labels it is given on the box when the provider has labels or tags (`labels = true`), so
  `list` can filter on them. Without labels, `list` returns what it can; the ledger is then the owner record.
- `destroy` of a box already gone is success.
- Declare in `network` only the modes the provider really **enforces**. Never "best effort".
- Never print the key; let errors pass through `classify()` for a kind.

### Ops

Required: `create`, `exec`, `put`, `get`, `destroy`, `list`. Optional (listed in `Capabilities.ops`):
`extend`, `snapshot`, `drop_snapshot`, `network`, `pause`, `resume`, `url`. Plus `capabilities` (no request).

| op | request | response |
|---|---|---|
| `capabilities` | none | the `Capabilities` JSON (below) |
| `create` | `{"name","cpu","mem_gib","disk_gib","network":"none\|package\|open","image","arch","life_s","labels":{},"hosts":[],"from","prebuilt"}` | `{"id","cpu","mem_gib","disk_gib"}` (size really given) plus optional `url`, `host`, `ssh` |
| `exec` | `{"id","cmd":"sh string","cwd","env":{},"timeout_s","stream"}` | `{"exit","stdout","stderr"}`; timeout = `exit` 124, not an error; each stream capped at 1 MiB, tail kept |
| `put` | `{"id","local":"/abs","remote":"/work/x","skip":[".git"]}` | `{}`; a directory's contents merge into remote, a file lands at remote, parents made |
| `get` | `{"id","remote","local":"/abs","file"}` | `{}`; same path rules as put. `"file": true`: one regular file (symlinks followed) through the provider's file API, no shell or `tar` in the box; anything else fails. A provider without a file API packs it with `tar` as a plain get |
| `destroy` | `{"id"}` | `{}` (gone = success) |
| `list` | `{"labels":{}}` (filter; `{}` = every box the key can see) | `{"boxes":[{"id","labels","created","state"}]}`, plus `"stopped"` (RFC3339) on a box the provider stopped |
| `list` (snapshots) | `{"snapshots":true,"labels":{}}` | `{"snapshots":[{"name","created","state","labels":{"install","folder","tail"}}]}`: this provider's own snapshots, filtered on the labels it keeps; a provider that cannot list them answers its boxes |
| `extend` | `{"id","life_s"}` (`0` = no end, only when `max_life_s` is null) | `{}` |
| `snapshot` (one call) | `{"id","labels","tail"}` | `{"snapshot":"ID"}` (`"ready": true` or no `ready` = saved in this call) |
| `snapshot` (start) | `{"id","start":true,"labels":{},"tail":"8 hex"}` | `{"snapshot":"ID","ready":false}` at once while the box still saves (`ready: true` when the provider saved in this call) |
| `snapshot` (wait) | `{"id","snapshot":"ID"}` | `{"snapshot":"ID","ready":true}` once the box is back and the snapshot can start boxes; an error = it never got there |
| `drop_snapshot` | `{"snapshot"}` | `{}` (already gone = success, or kind `gone`); refuses a snapshot still saving where the provider would answer ok and keep it |
| `network` | `{"id","network","hosts":[]}` | `{}` only once the provider reports the new mode in force (read back) |
| `pause` / `resume` | `{"id"}` | `{}` |
| `url` | `{"id","port"}` | `{"url"}` |

Snapshot fields: `labels` and `tail` name the snapshot where the provider keeps no labels on snapshots (`install`
and `folder` labels plus the 8 hex `tail` come back as labels in a snapshot `list`, so a save made after a failed
request is still found by its tail). `create` with `"from":"ID"` starts the box from a snapshot this provider made:
a snapshot gone or still saving fails kind `image` before any box is made, one smaller than the ask kind `size`.
`create` with `"prebuilt":"NAME"` is a hint: the provider maps NAME to its own image through `options.prebuilt`
and makes a plain box when the name is not there, or the request also has `from` or `image`; a mapped image the
provider no longer has fails kind `image`.

`hosts` adds names to the `package` allow list (validated, `*.name` allowed). Default list:
`contract.DEFAULT_PACKAGE_HOSTS`; a provider's `options.package_hosts` replaces it.

### Error kinds

| kind | meaning |
|---|---|
| `size` | asked size not available |
| `quota` | account limit (boxes at once, cores) |
| `rate` | too many calls, retry soon |
| `outage` | provider down, 5xx, a call that hung |
| `auth` | key missing or rejected |
| `credit` | balance empty |
| `image` | image, template or snapshot missing |
| `gone` | box no longer exists |
| `transfer` | put or get timed out or lost its connection |
| `unsupported` | op or option this provider does not have (a network mode it cannot enforce, an arch) |
| `bad_request` | malformed request |
| `other` | anything else |

The host adds two of its own, never sent by providers: `refused` (a guard said no, exit 2) and `cost`
(over the cost cap, exit 4).

### Capabilities

Declared once per provider (`Capabilities` in `contract.py`). Config can lower `max_*` and narrow
`network`, never raise them.

| field | type | meaning |
|---|---|---|
| `network` | list | modes the provider enforces: `none` (no egress), `package` (registries only), `open` |
| `arch` | list | `x64`, `arm64` |
| `ops` | list | ops it answers |
| `snapshots`, `pause`, `set_network` | bool | optional features |
| `gpu`, `docker`, `persistent_disk`, `public_url`, `images` | bool | box features (`images` = any OCI image) |
| `labels` | bool | the provider stores labels; `list` can filter on them |
| `native_ttl` | bool | the provider itself ends the box at `life_s` (no reaper process needed) |
| `general` | bool | false for CI runners: `route` never picks it unless allowed by name |
| `max_cpu`, `max_mem_gib`, `max_disk_gib` | number | per-box caps (0 = unknown) |
| `max_life_s` | int or null | longest life; null = no provider cap (the reaper is the only end) |
| `price` | object | list price per hour: `vcpu_hour`, `gib_hour`, `disk_gib_hour`, `flat_hour` |
| `key_env` | list | env vars that may hold the key, first set wins |
| `auth` | string | `key`, `cli` (a logged-in CLI like `az`), `none` |
| `needs` | list | `bin:NAME` and `py:MODULE` that `allbox doctor` checks |
| `extra` | string | pip extra: `pip install 'allbox[e2b]'` |

Built-in table (defaults; plan limits vary, lower them in config):

| provider | network enforced | arch | max vCPU / GiB / disk | max life | labels | notes |
|---|---|---|---|---|---|---|
| e2b | none, package, open | x64 | 8 / 8 / 20 | 24 h | yes | snapshots, pause, public URL |
| daytona | none, package, open | x64 | 32 / 32 / 0 (current platform, the default); 4 / 8 / 10 on the older platform (`options.tier_max`) | 24 h | yes | snapshots on both (v2 key needs write:snapshots); pause on v2 only with `options.persistent`; `options.platform = "v1"` or an older `api_url` picks the older platform; Docker, GPU, any image, set_network |
| depot | open (none, package, open with `options.lockdown`) | x64, arm64 | 64 / 256 / 500 | 24 h | yes (in the box name) | Docker (not with lockdown), snapshots, per vCPU billing; labels ride in the name `<name>--<owner>--<ref>`; lockdown enforces the mode in the box (nftables, no root for runner) and adds set_network |
| luxor | none, open (+package with allow lists) | x64 | 32 / 128 / 100 | 24 h | yes | memory pause, snapshots; no native TTL: the reaper ends boxes |
| nirvana | open | x64 | 64 / 384 / 512 | none | yes (tags) | SSH, own IP; reaper ends boxes |
| dedalus | open | x64 | 16 / 64 / 20 | none | no | persistent disk, sleep/wake |
| quietrobot | none, package, open | x64 | 8 / 16 / 32 | none | yes | set_network, public URL; its own time limit ends a box too, but stops while one is paused, so the reaper runs |
| azure | none, open | x64, arm64 | 64 / 512 / 1024 | none | yes (tags) | `az` login; reaper ends boxes; snapshots (managed OS disk, x64; `/work` kept) |
| blacksmith | open | x64, arm64 | 2 / 7 / 74 (runner label) | 2 h | no | CI Testbox only (`general = false`) |
| local | open (subprocess), none + open (docker) | host | host | none | yes | tests and offline use |

## Safety

### Owner id and labels

Each install has a random **owner id** (`STATE/owner-id`). Every box gets three labels:

| label | value |
|---|---|
| `allbox` | `1` |
| `allbox-owner` | the owner id |
| `allbox-ref` | a random token for this box (also in the ledger) |

Users can add their own labels (`--label k=v`); keys `allbox` and `allbox-*` are reserved and refused.

### Refusing foreign boxes

- Every command that names a box (`exec`, `put`, `get`, `rm`, `extend`, `cost <box>`) resolves it through
  the ledger: a box not created by this install (not in the ledger, or in it under another owner id) is
  refused with exit 2. A pending row (create never finished) is refused until `ls` resolves it.
- `rm`, `extend` and the reaper also check the **live** labels (`list` filtered on `allbox-ref`): a box whose
  labels no longer match is refused, never deleted. A box missing from the provider's list still gets a
  `destroy` (a list may skip stopped boxes or paginate; destroy of a gone box is success), then its row is closed.
- `rm` acts on each box in turn: one failure (refused or a provider error) is reported in `errors` and the
  rest still go (exit 1, or 2 when every failure was a refusal).
- `rm A B C` resolves every target first: one foreign target refuses the whole list before anything is touched.
- `rm --mine` deletes only live ledger rows of this owner.
- `ls --all` shows other boxes the key can see, marked `mine: false, read_only: true`. Nothing acts on them.

### TTL and the reaper

- Every create has a TTL (`--ttl MIN`, default 60). `--keep` means no end (it implies `--ttl 0`; `--keep` with a
  nonzero `--ttl` is refused, and `--ttl 0` alone needs `--keep`); it is refused on a provider with a
  `max_life_s`. A TTL over `max_life_s` is refused.
- The TTL is sent as `life_s`, so a provider with `native_ttl` ends the box itself.
- For other providers, create spawns a **detached reaper** (`python -m allbox.reaper KEY`, new session,
  so it outlives the CLI, started in the state dir so nothing in the caller's folder is imported). The key and a
  fresh **reaper token** go over its stdin, never argv, env or a file; the token is written to the row before
  the process starts. It sleeps until `expires`, then deletes the box through the same guarded path as
  `allbox reap`. It quits early when the row is deleted, the TTL is dropped, or the row's `reaper_token` is not
  its own (`extend` started a newer one). Log: `STATE/reaper.log`.
- A failed delete (provider down, rate limit, offline) is retried with backoff (1, 2, 5, 10, then every 15 min)
  until the box is gone or config `reaper_deadline_h` (default 24) past the TTL. Each failure is written to the
  row (`reap_error`, `reap_failed_at`), so `allbox ls` shows the box as `EXPIRED, DELETE FAILED` with a hint.
  A refusal is never retried.
- Backstop when the machine slept or rebooted: `allbox ls` flags expired boxes (`expired: true`, a hint line)
  and `allbox reap` deletes every own expired box (live labels checked). Never a foreign one.
- `extend BOX MIN` sets `expires = now + MIN` (cost-checked again; a provider max life counts from create).
- `ALLBOX_NO_REAPER=1` turns the detached reaper off (tests, CI).

### Cost model and cap

- `rate_usd_h = cpu x vcpu_hour + mem_gib x gib_hour + disk_gib x disk_gib_hour + flat_hour` from the
  provider's list `price`. It is an estimate, never a bill (credits, discounts and free tiers are not known).
- Create refuses (exit 4) when `rate x TTL` (a kept box: `rate x 24 h`) is over the cap. The cap is
  `--max-usd`, else `ALLBOX_MAX_USD`, else config `max_usd`, else **$5**. Raising it is always explicit: the
  error says the exact `--max-usd` that would pass.
- `extend` checks the new window the same way, and also the box's **total**: spend so far + the new window must
  stay under `max_total_usd` (config; default 4 x the cap the box was created under), so repeated extends can
  not keep a box alive forever under a per-window cap. A larger `--max-usd` on the CLI raises the total to 4 x it.
- A provider that gives a bigger box than asked has the cap checked again at the real size; over it, the box
  is deleted and the create fails with exit 4.
- `allbox cost` shows per box run hours, spend so far (rate x run time) and the projection to its TTL.
- `--dry-run` on create prints the plan, price and estimate and creates nothing.

### Network modes

`none` (no egress), `package` (package registries only, plus `--host` names), `open`. A create asking a mode
the provider does not enforce fails with kind `unsupported`. Nothing is "best effort". The default is `open`.

## Ledger

`STATE/ledger.jsonl` (mode 0600). One JSON event per line; rows are merged by `key` in file order (later
fields win), so a crash loses at most the last line and a torn line is skipped. Writers take `flock(LOCK_EX)`
and fsync; readers take `LOCK_SH`.

Row fields:

| field | meaning |
|---|---|
| `key` | `b:<16 hex>`, ours, never reused |
| `provider`, `id`, `name` | where the box is; `id` null while `pending` |
| `owner`, `ref` | owner id and the box's ref label |
| `labels` | user labels |
| `created`, `expires` | RFC 3339 UTC; `expires` null = kept |
| `cpu`, `mem_gib`, `disk_gib`, `network` | the size given and the mode |
| `rate_usd_h`, `max_usd`, `max_total_usd` | list price per hour, the per-window cap, the total cap across extends |
| `url`, `ssh`, `host` | access hints from create, with tokens stripped (query strings, URL users, token ssh users) |
| `pending` | true from before the create call until the id is written |
| `reaper_pid`, `reaper_token` | the live reaper for this row; only the reaper holding the token acts |
| `reap_error`, `reap_failed_at` | the last failed delete of an expired box (`ls` flags it) |
| `orphan` | a failed create left a box (`box_id` in the error): the row is live and expired, so reap deletes it |
| `unknown` | a pending row no list can resolve (provider without labels): kept visible, never silently closed |
| `deleted`, `note` | when and why it ended (`removed`, `TTL reached`, `gone`, `create failed: ...`) |

The row is written **before** the provider create call, so a crash mid-create leaves a pending row with the
ref. A create error closes the row only when its kind proves no box was made (`auth`, `credit`, `quota`, `size`,
`image`, `bad_request`, `unsupported`, `rate`); after `outage`, `transfer` or `other` it stays pending. `ls`/`reap`
then find the box by its `allbox-ref` label; on a provider with labels whose list shows no such box for an hour
the row is closed. On a provider without labels the row turns `unknown` after an hour, with a note naming the
console and the box name: delete it there, then `allbox rm KEY --forget` drops the row.

## Keys

- Default: the provider's `key_env` env vars (`E2B_API_KEY`, `DAYTONA_API_KEY`, `DEPOT_TOKEN`,
  `LUXOR_API_KEY`, `NIRVANA_API_KEY`, `DEDALUS_API_KEY`, `QR_API_KEY`). `azure` and `blacksmith` use their own CLI login.
- Config `providers.<name>.key` overrides: `env:NAME`, `pass:ENTRY` (`pass show ENTRY`, first line),
  `cmd:SHELL COMMAND` (first line of stdout, e.g. a 1Password or keychain read), `file:PATH`.
- Keys are resolved only when a provider is called. `providers`/`doctor`/`route` only check that a key is
  configured (no `pass`/`cmd` run).
- Never printed: every resolved key is remembered in-process and `scrub()` replaces it with `<secret>` in every
  error, plug-in answer and reaper log line; common token shapes (Bearer headers, `api_key=...`, known key
  prefixes) are masked too. Plug-ins get the key in env `ALLBOX_SECRET` (and no other provider's key), the
  reaper over stdin. A local subprocess box gets only `PATH`, `LANG`, `LC_*`, `TERM`, `TZ`, `TMPDIR`, `SHELL`,
  `USER`, `LOGNAME` from the host env (an allow list), its own `HOME`, and what the exec request sets.

## Routing

`allbox route [--cpu N --mem GIB --disk GIB --network M --arch A --ttl MIN --gpu --docker --snapshots --pause
--persistent --image --allow NAME]` and `allbox create` without `--provider`.

A provider is **out** when: off in config; not implemented (stub); no key; not general (unless `--allow`);
cannot enforce the network mode; lacks the arch, GPU, Docker, snapshots, pause, persistent disk or image
support asked; too small; its max life is shorter than the TTL (or it has one and `--keep` was asked); or the
TTL estimate is over the cost cap. Each excluded provider is listed with its reasons.

The rest are ranked by the shared routing order (`router.ROUTE_ORDER`):

1. **e2b**: default small throwaway box (up to 8 vCPU / 8 GiB, under 24 h), pause, public URL.
2. **daytona**: Docker in Docker or compose, GPUs, any image, bench boxes.
3. **depot**: native arm64, fast Docker builds, snapshot/restore, under 24 h (this early slot only for
   arm64 or `--docker` asks).
4. **luxor**: 8 to 32 vCPU / up to 128 GiB, many boxes, memory-keeping pause.
5. Big CPU or RAM box, cheapest first: **nirvana** (up to 32 vCPU, SSH, own IP) > **azure** (up to 64 vCPU /
   512 GB, long runs over 24 h) > **depot** (most expensive per vCPU).
6. **dedalus**: persistent disk that survives sleep, no 24 h cap.
7. **quietrobot**: network mode enforced and changed live, up to 8 vCPU / 16 GiB, no 24 h cap.
8. **blacksmith**: CI runners (Testboxes) only, never a general box.

External plug-ins rank after the built-ins, by name. `local` is only used when named or allowed.

The route answer has `fallback`: `{"order", "max_providers", "retries", "backoff_s"}`, the providers a routed
create tries in turn (the first `max_providers` ranked ones). `allbox route` prints it as `create tries: ...`.

### Create fallback

A create that fails **before any box exists** is tried again or moved to the next provider
(`allbox/fallback.py`); one that may have made a box never is.

- Which create falls back: a routed one (no `-p`) walks `fallback.order`. A named one (`-p NAME`) does not,
  unless `--fallback P2,P3` gives the order to try after it (MCP: `fallback` list). `--no-fallback` keeps a
  routed create on its pick.
- Moves on (no box made): `auth`, `credit`, `quota`, `size`, `image`, `bad_request`, `unsupported`, `rate`, and a
  **clear outage**: connection refused, a DNS failure, HTTP 503, "no capacity", or a provider error with
  `no_box` (it cleaned up every try, like azure after every region refused). Image names and request shapes
  are provider specific, so `image` and `bad_request` move on too. A guard refusal for that provider (off,
  size, TTL, cost cap) moves on before any call.
- Stops at once (outcome unknown): a timeout, a reset connection, a 500/502/504, `transfer`, `other`, or an
  error with `box_id`. The row stays pending (or orphan) exactly as without fallback, so `ls` / reap find it.
  A provider that made a box and then failed deletes it first (`create.cleanup_failed`); only when that
  delete fails does the error carry `box_id`.
- Within one provider, `rate` and a clear outage are tried again up to `retries` times, waiting `backoff_s`,
  then 2x, 4x ... before moving on.
- Every attempt is a full create: guards and the cost cap are checked per provider, each has its own ledger
  row (closed when no box was made). The answer has `attempts`, one per try:
  `{"provider","try","ok":true}` or `{"provider","try","kind","error"}` (messages scrubbed); an error after
  fallback carries the same list (`--json`: `{"error","kind","exit","attempts"}`; text: one line per try).
- `create --from SNAPSHOT` never falls back: the snapshot lives on one provider, so the create is pinned to it
  (as if `--no-fallback`), and `--from` with `--fallback` is refused (exit 2).
- `--image REF` does not pin the create: a routed create with an image only goes to providers that take any
  OCI registry image (`capabilities.images`), so the same ref means the same image on each one tried; a provider
  that can not pull it fails with kind `image` before making a box, so the next one is tried. For a provider-specific
  template (an e2b template id, a Daytona snapshot name) name the provider with `-p` (no fallback by default) or
  add `--no-fallback`.
- `--proxy/--cred` is checked once before the first attempt (a refusal costs no attempt). The box token is
  minted only after a create answers with a box id, for that attempt's ledger key and box id; a failed attempt
  never gets a token.

## CLI

All commands take `--json` (before or after the command). Exit codes: 0 ok, 1 provider or other error,
2 refused by a guard, 4 over the cost cap, 64 usage error; `exec` exits with the command's own code.
In `--json` mode errors are `{"error","kind","exit"}` on stdout. Exit codes of the commands that run something:
`exec` and `wait` exit with the command's or job's code (`wait`: 124 on timeout, 128+N when killed by signal N);
`snapshots` exits 1 when a provider's listing failed (the rest is still printed). The two streaming modes print
one JSON object per line with `--json`: `logs --follow` one per chunk (Ctrl-C stops reading, exit 130, the job
runs on) and `sync --watch` one per pass (Ctrl-C ends after the pass, exit 0; a second Ctrl-C exits 130).

| command | does |
|---|---|
| `allbox create [-p NAME] [--cpu --mem --disk --network --arch --image --ttl --keep --max-usd --name --label K=V --host H --dry-run --fallback P2,P3 --no-fallback --from SNAPSHOT --proxy URL --cred HOST]` | create (routes when no `-p`; falls back when no box was made, see "Create fallback") |
| `allbox create --from SNAPSHOT [-p NAME] ...` | start from a snapshot: one of yours goes to the provider that made it; any other needs `-p` |
| `allbox create ... --proxy URL --cred HOST[,HOST]` | the box calls those hosts through the egress proxy, key kept outside |
| `allbox exec BOX [--cwd --env K=V --timeout S] -- CMD...` | run, streaming stdout/stderr, exit with its code (`--json`: collect) |
| `allbox put BOX LOCAL REMOTE [--skip PATH]` / `allbox get BOX REMOTE LOCAL` | copy in / out |
| `allbox sync SRC DST [--delete] [--dry-run] [--watch] [--skip PATH] [--no-gitignore]` | one-way sync of changed files (see Sync) |
| `allbox ls [--all] [-p NAME]` | own boxes, expired flagged; `--all` adds foreign ones read-only |
| `allbox rm BOX... \| --mine [-p NAME] [--dry-run]` | delete own boxes only; `rm KEY --forget` drops an `unknown` pending row |
| `allbox extend BOX MIN \| --keep [--max-usd]` | new TTL from now |
| `allbox cost [BOX] [--all]` | spend so far and to TTL |
| `allbox route ...` | pick a provider, with reasons for the rest |
| `allbox providers` | capabilities, key present, implemented or stub, source |
| `allbox reap [--dry-run]` | delete own expired boxes |
| `allbox doctor` | keys, CLIs and SDKs per provider, with install hints |
| `allbox snapshot BOX [--wait/--no-wait]` | save a snapshot of your box (recorded in the snapshot ledger) |
| `allbox snapshots [-p NAME]` | your snapshots and their state |
| `allbox snapshot-rm -p NAME SNAPSHOT [--dry-run]` | drop a snapshot this install made, never a foreign one |
| `allbox pause BOX` / `allbox resume BOX` | pause / resume your box (TTL keeps counting, see below) |
| `allbox url BOX PORT [--show-token]` | public URL of a port in your box, tokens hidden unless `--show-token` |
| `allbox net BOX none\|package\|open [--host H]` | change a running box's network mode |
| `allbox start BOX [--cwd --env K=V --name N] -- CMD...` | start a detached background job; prints its job id |
| `allbox jobs BOX` | the box's jobs: state (running, exited, killed, lost), exit code, start time |
| `allbox logs BOX JOB [--follow --tail N --stderr --interval S]` | a job's output; `--follow` polls until it ends (Ctrl-C stops reading, not the job) |
| `allbox wait BOX JOB [--timeout S]` | wait for the job; exits with its code (124 on timeout, 128+N when killed by signal N) |
| `allbox kill BOX JOB [--signal TERM]` | signal the job's whole process group |
| `allbox write BOX JOB DATA\|-` / `allbox close-stdin BOX JOB` | write to (or close) the job's stdin |
| `allbox proxy serve [--listen HOST:PORT] [--rules FILE] [--tls-cert PEM --tls-key PEM]` | run the egress proxy |
| `allbox mcp` | serve the MCP tools on stdio (see MCP server) |
| `allbox skills install\|list [--dir D --force]` | install or list the agent skills shipped with allbox |

### Optional ops on own boxes

`snapshot`, `snapshots`, `snapshot-rm`, `pause`, `resume`, `url`, `net` and `create --from` (code: `ops.py`) keep the
rules of every other command: the box must be yours (ledger row of this owner id; live labels checked where the
provider keeps labels, a mismatch refused with exit 2). A provider that does not answer the op fails before any
call with `provider X cannot <op>`, kind `unsupported` (exit 1). Which providers answer which op: `allbox providers
--json` (`capabilities.ops`).

- **Snapshots.** `snapshot` writes a row to `STATE/snapshots.jsonl` (same format as the box ledger, keys
  `s:<16 hex>`, fields `provider`, `owner`, `box`, `snapshot`, `tail`, `ready`, `pending`, `deleted`) **before**
  the provider call, and sends `labels {"install": owner id, "folder": "allbox"}` plus the row's `tail`. A save
  whose answer was lost stays `pending` and `snapshots` finds it later by its tail. `--wait` (default) is the
  one-call shape; `--no-wait` the start shape (`ready: false` while it saves). `snapshots` lists the ledger rows
  with the state the provider lists (`active`, `saving`, `not listed`), plus snapshots listed under this install's
  label that are not in the ledger, read-only. `snapshot-rm` needs `-p` and drops only a snapshot of the ledger
  under this owner id; where the provider keeps labels, one it lists under another install's label is refused
  and not touched. Snapshots have no TTL and may cost storage: drop them when done.
- **create --from.** Without `-p` the snapshot must be in the ledger (its provider is used); with `-p` a
  snapshot made elsewhere is allowed. A snapshot key (`s:...`) works too. Size, TTL and cost cap rules are those
  of a plain create; a box bigger than asked is checked again at its real size. The row keeps `from`.
- **Pause and the TTL.** The TTL keeps counting while a box is paused (wall clock): a paused box is deleted at
  its TTL as if it ran. On a provider with a native TTL whose clock may stop while paused (e2b), `pause` starts
  the detached reaper so the box can not outlive its TTL. `resume` sends `life_s` = the time the ledger has left,
  so the provider ends it then; a box past its TTL is not resumed (`allbox reap` deletes it). The row has
  `paused` (when) and `ls` shows `paused`. Cost keeps counting at the running list price while paused: an upper
  bound, providers bill a paused box less (often storage only).
- **url.** Prints the provider's URL with `_clean_access` rules: query strings and user parts (tokens) are
  dropped, and account keys are never shown. When that changes the URL, the provider's URL needs its token to
  work: the answer has `token_needed: true` and a hint, and `--show-token` (MCP `show_token`) prints it whole.
  Anyone with that URL gets in. Daytona's signed preview URLs carry their access in the URL itself (not a query) and
  end after `options.url_ttl_s`; an e2b URL is public while the box runs. The URL is never written to the ledger.
- **net.** The mode must be one the provider enforces (`capabilities.network`), else kind `unsupported`; the
  provider answers only once it reads the new mode back. `--host` only with `package`. The row's `network` and
  `hosts` follow.

### Background jobs

Built only on `exec`, so every provider has them with no new op. `start` writes a job folder in the box,
`${HOME:-/tmp}/.allbox-jobs/<id>/`: `cmd`, `out`, `err`, `pid` (the process group leader), `exit` (written when
it ends), `start`, `end`, `name`, `killed` (signal sent) and `in`, a FIFO for stdin held open by a `sleep` until
`close-stdin`. The command runs as `sh cmd` under a wrapper started with `setsid` (else `set -m`), so it has its
own session and process group, outlives the exec call and `kill` reaches everything it started. The wrapper traps
TERM, INT and HUP so it can write the exit code after a group kill; a KILL leaves state `killed` with no code.
Plain POSIX sh only (dash, busybox): every value is quoted with shlex. `cwd` and `env` go through the exec request,
never into a file. Note: a non-interactive sh starts background commands with INT ignored, so use TERM or KILL.
Jobs live and die with the box; the same ownership guard applies (a foreign box is refused).

## Config

Optional TOML at `$ALLBOX_CONFIG` or `~/.config/allbox/config.toml`:

```toml
max_usd = 5.0
max_total_usd = 20.0               # per box across extends (default 4 x its create cap)
default_ttl_min = 60
reaper_deadline_h = 24             # the reaper retries a failed delete this long past the TTL

[fallback]                         # create fallback (see "Create fallback")
max_providers = 3                  # providers a routed create tries, the pick included
retries = 2                        # extra tries on one provider after a rate limit or clear outage
backoff_s = 2.0                    # first wait between those tries, doubled each time

[mcp]
root = "~/agent-files"             # MCP put/get local paths must sit under it
allow_local = false                # let MCP create boxes on the local provider (no isolation)
allow_cap_override = false         # let MCP raise the cost cap (with max_usd_reason)
max_usd_limit = 50.0               # optional ceiling for such an override
proxy_hosts = ["api.anthropic.com"]  # hosts MCP create may ask as creds (default none)

[proxy]                            # egress proxy (see "Egress proxy")
url = "https://proxy.example.com:8790"
secret = "pass:allbox/proxy-secret"  # env:, pass:, cmd:, file:; else $ALLBOX_PROXY_SECRET
rules = "~/.config/allbox/proxy.toml"  # for `allbox proxy serve`
listen = "0.0.0.0:8790"

[providers.e2b]
key = "env:E2B_API_KEY"            # env:, pass:, cmd:, file:
max = { cpu = 8, mem_gib = 8 }     # lower caps to your plan
options = { template = "base" }    # passed to the provider only

[providers.blacksmith]
off = true

[providers.myco]
plugin = "/usr/local/bin/my-provider"   # an external plug-in under any name
env = ["MYCO_CONFIG_DIR"]               # extra host env names this plug-in may see
```

State dir: `$ALLBOX_STATE_DIR`, else `$XDG_STATE_HOME/allbox`, else `~/.local/state/allbox`.

## MCP server

`allbox mcp` serves the `Client` ops as MCP tools over stdio (extra `mcp`, SDK 1.7 or later). Tools, in order:
`providers`, `route`, `create`, `exec`, `put`, `get`, `sync`, `ls`, `rm`, `extend`, `cost`, `reap`, `doctor`,
`snapshot`, `snapshots`, `snapshot_rm`, `pause`, `resume`, `url`, `net`, `start_job`, `job_status`, `job_logs`,
`wait_job`, `kill_job`, `write_job_stdin` (no `proxy serve`, `mcp` or `skills`). Same guards as the CLI, plus
rules for an agent caller:

- No `keep`, no `--all` delete: `ttl_min` is required and over 0, `extend` minutes over 0.
- `put` / `get` local paths are relative to (or must resolve inside) one root folder: config `mcp.root`, default
  `$XDG_DATA_HOME/allbox/work` (else `~/.local/share/allbox/work`, made 0700). Symlinks are resolved and a path
  that leads out is refused (exit 2). `get` refuses an existing local path unless `overwrite=true`, and never
  writes through a symlink inside the target.
- `create` with `provider = "local"` (no isolation), or `local` in its `fallback` list, is refused unless config
  `mcp.allow_local = true`. Its answer (and error) lists every attempt (`attempts`, see "Create fallback").
  `creds` hosts must be in config `mcp.proxy_hosts` (see "Egress proxy").
- Optional ops as tools: `snapshot`, `snapshots` (read-only), `snapshot_rm` (destructive), `pause`, `resume`,
  `url` (`show_token` false by default), `net`, and `create` with `from_snapshot`. Same rules as the CLI.
- Background jobs: `start_job`, `job_status` (job empty = all), `job_logs` (byte `offset` paging; `state` not
  running and `offset == size` = complete), `wait_job` (`timeout_s` over 0, at most 600), `kill_job`,
  `write_job_stdin` (`close=true` closes it).
- A cost cap above the configured one needs config `mcp.allow_cap_override = true` **and** a written
  `max_usd_reason` (stored on the row); `mcp.max_usd_limit` bounds it when set. A lower cap never needs either.
- `sync` takes the same root rule for its local side; a local destination that exists needs `overwrite=true`.
  No watch over MCP.

## Sync

`allbox sync SRC DST` (and `Client.sync`, MCP `sync`) copies only what changed, one way, on every provider. It
uses the ops every provider has (exec, put, get), no new provider op. Code: `allbox/sync.py`.

- **Endpoints:** a local folder or `BOX:/abs/path` (box = name, id or key). Local to box, box to local, and box to
  box (through a local temp folder). Two local folders are refused (use rsync).
- **Change detection:** per file its kind (file or symlink), permission bits and sha256 (a symlink's target in
  place of the hash). A box side is listed by one exec: python3 when present, else POSIX sh with `sha256sum`,
  `shasum -a 256` or `openssl dgst -sha256`; none of them = a clear error. A listing over ~900 KB comes back by
  `get` instead of exec stdout (capped at 1 MiB).
- **Move:** the changed files go as one tar through the existing `put` into a staging folder in the box's
  `$HOME` (`.allbox-sync-*`), then one exec puts them in place, sets modes, does deletes and removes the staging
  folder. From a box: one put (the path list), one exec (tar of those paths), one `get`, one cleanup exec.
- **What is sent:** a local source honors `.gitignore` (nested files and the repo's own, also from a subfolder of
  a repo) via `git ls-files --others --cached --exclude-standard` inside a git repo (submodules walked), else a
  small matcher (`*`, `?`, `**`, `[]`, `!`, trailing `/`, anchored `/`). `--no-gitignore` sends everything.
  `.git` and `--skip` paths are always left out, on both sides. A box source sends everything but `.git`.
  Executable bits and symlinks are kept; empty folders are not synced.
- **--delete** removes destination-only files, never a skipped one or one a local side's `.gitignore` ignores;
  folders it empties go too. Without it nothing is deleted, except a file that must make way for a folder (or
  the other way), reported as `replace`.
- **Refused (exit 2):** a filesystem root on either side, `--delete` into your home folder, overlapping folders
  on the same box, a source symlink that is absolute or leads out of the source (skip it with `--skip`), a box
  path that is not absolute, paths with a tab or newline.
- **--dry-run** prints the plan: add / update / delete / replace paths and counts, nothing moved.
  **--watch** runs a pass, then polls every 2 s: a local source is re-listed (hashes cached by size and mtime)
  and a pass runs only when it changed; a box source gets a pass each poll. One pass at a time; the first Ctrl-C
  stops after the running pass, a second stops at once. Transfer and outage errors are reported and retried.
- **Result** (`--json`): `src`, `dst`, `dry_run`, `add`, `update`, `delete`, `replace`, `counts`
  (`add`, `update`, `delete`, `replace`, `unchanged`), `moved` (files sent), `bytes`, `seconds`.

## Adding a provider

1. Fill `allbox/providers/<name>.py`: subclass `Provider` (drop `StubProvider`), keep the `CAPS` table
   true to what you enforce, implement the required ops, raise `ProviderError(msg, kind)`.
2. Or ship an executable `allbox-provider-<name>` in any language speaking the protocol above.
3. Add offline tests with a fake SDK or HTTP layer, and tick its rows in `FEATURES.json`.

## Egress proxy

Goal: code in a box calls an API that needs a key, and the key never enters the box. `allbox proxy serve`
(`proxy.py`, stdlib only) runs outside the box on a host the box can reach. It is a plain reverse proxy, no
TLS interception and no CA in the box.

```
 box: POST $ALLBOX_PROXY_URL/h/api.anthropic.com/v1/messages   (header carries the box token)
   -> proxy: check token signature + expiry, host in the token, host has a rule
   -> drop the token headers, set the rule's header to the real key
   -> https://api.anthropic.com/v1/messages, answer streamed back (chunked, keys masked)
```

**Box token**: `abx1.<payload>.<sig>`. Payload = base64url JSON `{"v":1,"b":ledger key,"i":box id,"h":[hosts],
"e":unix expiry}`; sig = HMAC-SHA256 over `abx1.<payload>` with the proxy secret (16 chars or more). The proxy
keeps no state: any allbox host holding the same secret can mint tokens, the proxy checks them alone.

- `create --cred HOST[,HOST]` (repeatable) needs `--proxy URL` or config `proxy.url`, and the secret (config
  `proxy.secret`, else `$ALLBOX_PROXY_SECRET`). All checks run before any box is made: `--network none` refused
  (the box can not reach the proxy), `--keep` refused (the token must end), plain host names only.
- With `--network package` the proxy's host name joins the request's `hosts`.
- The token's expiry is the box's `expires`. `extend` mints a new one for the new window (`--keep` refused);
  `rm` and the reaper need nothing: the token dies with its TTL.
- The ledger row keeps `proxy` (`url`, `hosts`, shown by `ls`) and `proxy_token` (never shown in output).
  `exec` merges the box env (below) under the request's own env, on every provider.
- The proxy takes the token from `x-allbox-token`, `Authorization: Bearer`, the rule's header, or `x-api-key`,
  so SDKs work with the token in their usual key var. It strips all of these and hop-by-hop headers before
  forwarding, and sets `Host` to the upstream.
- Answers: 401 no, bad, forged or expired token; 403 host not in the token, or no rule for it; 404 path not
  `/h/<host>/...`; 413 body over 64 MiB; 502 upstream unreachable; else the upstream's status, headers and body.
- Every resolved key is masked out of the answer (headers and the streamed body, holding back only a tail
  that could start a key), and out of the log. Log line per request: time, box key, host, method, path
  without query, status, bytes, ms. Never a key or token.
- `--tls-cert/--tls-key` serve https; on a non-loopback address without TLS the proxy warns at start.

Box env set on every `exec`:

| env | when |
|---|---|
| `ALLBOX_PROXY_URL`, `ALLBOX_PROXY_TOKEN` | always |
| `ANTHROPIC_BASE_URL` (`URL/h/api.anthropic.com`), `ANTHROPIC_API_KEY` (= token) | `api.anthropic.com` |
| `OPENAI_BASE_URL` (`URL/h/api.openai.com/v1`), `OPENAI_API_KEY` (= token) | `api.openai.com` |
| `OPENROUTER_BASE_URL` (`URL/h/openrouter.ai/api/v1`), `OPENROUTER_API_KEY` (= token) | `openrouter.ai` |

Rules file (TOML): top-level `secret` (a key source, else config `proxy.secret`, else env) and
`[hosts."NAME"]` with `key` (key source, resolved once at start), `header` (default `authorization`),
`format` (default `Bearer {key}` for authorization, else `{key}`), `upstream` (default `https://NAME`).
Only hosts with a rule are ever forwarded to, so a box can not use the proxy to reach anything else.

MCP: `create` takes `creds`; each host must be in config `mcp.proxy_hosts` (default none), so an agent can not
grant a box a key the user did not list.

Not in v1: a CONNECT allowlist mode (`HTTPS_PROXY`) for providers without network modes, revoking a token
before its TTL, per-box rate limits, and the box env outside `allbox exec` (SSH sessions, a shell profile).
