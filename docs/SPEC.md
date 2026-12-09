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
| `guard.py` | labels, ownership checks, TTL and size rules, cost cap |
| `ledger.py` | the owner ledger |
| `reaper.py` | the detached TTL reaper process |
| `router.py` | requirement matching and the routing order |
| `keys.py` | key sources and scrubbing |
| `config.py` | XDG paths, config file, owner id |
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

Failure: exit non-zero and print `{"error": "text", "kind": "KIND"}` on stdout (or as the last stderr line).
The host scrubs the text again before showing it.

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
| `create` | `{"name","cpu","mem_gib","disk_gib","network":"none\|package\|open","image","arch","life_s","labels":{},"hosts":[],"from"}` | `{"id","cpu","mem_gib","disk_gib"}` (size really given) plus optional `url`, `host`, `ssh` |
| `exec` | `{"id","cmd":"sh string","cwd","env":{},"timeout_s","stream"}` | `{"exit","stdout","stderr"}`; timeout = `exit` 124, not an error; each stream capped at 1 MiB, tail kept |
| `put` | `{"id","local":"/abs","remote":"/work/x","skip":[".git"]}` | `{}`; a directory's contents merge into remote, a file lands at remote, parents made |
| `get` | `{"id","remote","local":"/abs"}` | `{}`; same path rules as put |
| `destroy` | `{"id"}` | `{}` (gone = success) |
| `list` | `{"labels":{}}` (filter; `{}` = every box the key can see) | `{"boxes":[{"id","labels","created","state"}]}` |
| `extend` | `{"id","life_s"}` (`0` = no end, only when `max_life_s` is null) | `{}` |
| `snapshot` | `{"id"}` | `{"snapshot":"ID"}` |
| `drop_snapshot` | `{"snapshot"}` | `{}` |
| `network` | `{"id","network","hosts":[]}` | `{}` only once the provider reports the new mode in force (read back) |
| `pause` / `resume` | `{"id"}` | `{}` |
| `url` | `{"id","port"}` | `{"url"}` |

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
| daytona | none, package, open | x64 | 4 / 8 / 10 (org tier) | 24 h | yes | Docker, GPU, any image, set_network |
| depot | open | x64, arm64 | 64 / 256 / 500 | 24 h | no | Docker, snapshots, per vCPU billing |
| luxor | none, open (+package with allow lists) | x64 | 32 / 128 / 100 | 24 h | yes | memory pause, snapshots |
| nirvana | open | x64 | 32 / 128 / 512 | none | yes (tags) | SSH, own IP; reaper ends boxes |
| dedalus | open | x64 | 16 / 64 / 20 | none | no | persistent disk, sleep/wake |
| azure | none, open | x64, arm64 | 64 / 512 / 1024 | none | yes (tags) | `az` login; reaper ends boxes |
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
  labels no longer match is refused, never deleted. A box missing from the provider is marked deleted, no
  destroy is sent.
- `rm A B C` resolves every target first: one foreign target refuses the whole list before anything is touched.
- `rm --mine` deletes only live ledger rows of this owner.
- `ls --all` shows other boxes the key can see, marked `mine: false, read_only: true`. Nothing acts on them.

### TTL and the reaper

- Every create has a TTL (`--ttl MIN`, default 60). `--ttl 0` means no end and needs `--keep`; it is refused
  on a provider with a `max_life_s`. A TTL over `max_life_s` is refused.
- The TTL is sent as `life_s`, so a provider with `native_ttl` ends the box itself.
- For other providers, create spawns a **detached reaper** (`python -m allbox.reaper KEY`, new session,
  so it outlives the CLI). The key goes over its stdin, never argv, env or a file. It sleeps until `expires`,
  then deletes the box through the same guarded path as `allbox reap`. It quits early when the row is deleted,
  the TTL is dropped, or a newer reaper took over (`extend` writes a new `reaper_pid`). Log: `STATE/reaper.log`.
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
- `extend` checks the new window the same way.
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
| `rate_usd_h`, `max_usd` | list price per hour, the cap it was created under |
| `pending` | true from before the create call until the id is written |
| `reaper_pid` | the live reaper for this row |
| `deleted`, `note` | when and why it ended (`removed`, `TTL reached`, `gone`, `create failed: ...`) |

The row is written **before** the provider create call, so a crash mid-create leaves a pending row with the
ref: `ls`/`reap` find the box by its `allbox-ref` label (providers with labels) or give up after an hour.

## Keys

- Default: the provider's `key_env` env vars (`E2B_API_KEY`, `DAYTONA_API_KEY`, `DEPOT_TOKEN`,
  `LUXOR_API_KEY`, `NIRVANA_API_KEY`, `DEDALUS_API_KEY`). `azure` and `blacksmith` use their own CLI login.
- Config `providers.<name>.key` overrides: `env:NAME`, `pass:ENTRY` (`pass show ENTRY`, first line),
  `cmd:SHELL COMMAND` (first line of stdout, e.g. a 1Password or keychain read), `file:PATH`.
- Keys are resolved only when a provider is called. `providers`/`doctor`/`route` only check that a key is
  configured (no `pass`/`cmd` run).
- Never printed: every resolved key is remembered in-process and `scrub()` replaces it with `<secret>` in every
  error, plug-in answer and reaper log line; common token shapes (Bearer headers, `api_key=...`, known key
  prefixes) are masked too. Plug-ins get the key in env `ALLBOX_SECRET`, the reaper over stdin. The local
  provider strips `*_API_KEY`, `*_TOKEN`, `*_SECRET` from a box's env.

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
7. **blacksmith**: CI runners (Testboxes) only, never a general box.

External plug-ins rank after the built-ins, by name. `local` is only used when named or allowed.

## CLI

All commands take `--json` (before or after the command). Exit codes: 0 ok, 1 provider or other error,
2 refused by a guard, 4 over the cost cap, 64 usage error; `exec` exits with the command's own code.
In `--json` mode errors are `{"error","kind","exit"}` on stdout.

| command | does |
|---|---|
| `allbox create [-p NAME] [--cpu --mem --disk --network --arch --image --ttl --keep --max-usd --name --label K=V --host H --dry-run]` | create (routes when no `-p`) |
| `allbox exec BOX [--cwd --env K=V --timeout S] -- CMD...` | run, streaming stdout/stderr, exit with its code (`--json`: collect) |
| `allbox put BOX LOCAL REMOTE [--skip PATH]` / `allbox get BOX REMOTE LOCAL` | copy in / out |
| `allbox ls [--all] [-p NAME]` | own boxes, expired flagged; `--all` adds foreign ones read-only |
| `allbox rm BOX... \| --mine [-p NAME] [--dry-run]` | delete own boxes only |
| `allbox extend BOX MIN \| --keep [--max-usd]` | new TTL from now |
| `allbox cost [BOX] [--all]` | spend so far and to TTL |
| `allbox route ...` | pick a provider, with reasons for the rest |
| `allbox providers` | capabilities, key present, implemented or stub, source |
| `allbox reap [--dry-run]` | delete own expired boxes |
| `allbox doctor` | keys, CLIs and SDKs per provider, with install hints |

## Config

Optional TOML at `$ALLBOX_CONFIG` or `~/.config/allbox/config.toml`:

```toml
max_usd = 5.0
default_ttl_min = 60

[providers.e2b]
key = "env:E2B_API_KEY"            # env:, pass:, cmd:, file:
max = { cpu = 8, mem_gib = 8 }     # lower caps to your plan
options = { template = "base" }    # passed to the provider only

[providers.blacksmith]
off = true

[providers.myco]
plugin = "/usr/local/bin/my-provider"   # an external plug-in under any name
```

State dir: `$ALLBOX_STATE_DIR`, else `$XDG_STATE_HOME/allbox`, else `~/.local/state/allbox`.

## Adding a provider

1. Fill `allbox/providers/<name>.py`: subclass `Provider` (drop `StubProvider`), keep the `CAPS` table
   true to what you enforce, implement the required ops, raise `ProviderError(msg, kind)`.
2. Or ship an executable `allbox-provider-<name>` in any language speaking the protocol above.
3. Add offline tests with a fake SDK or HTTP layer, and tick its rows in `FEATURES.json`.
