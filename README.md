# allbox

One easy, safe CLI (`allbox`) and Python library for cloud sandboxes: **e2b, daytona, depot, luxor, nirvana,
dedalus, azure, blacksmith** (Testboxes), **ssh** (your own host, Docker per box), plus `local` (subprocess or Docker) for tests.

Same commands on every provider, and the same safety rules:

- **Owner ledger + owner label** on every box. Commands only act on boxes this install created; a foreign box
  is refused (exit 2), and a list with one foreign box is refused whole.
- **TTL auto-delete** on every box (default 60 min), by the provider itself or a detached reaper, with
  `allbox reap` as the backstop; a failed delete is retried and flagged in `allbox ls`. No-end boxes need `--keep`.
- **Cost cap** per create: list price x TTL over the cap (default $5) is refused (exit 4) unless you raise it
  with `--max-usd`; a total cap per box (default 4 x its create cap) bounds repeated `extend`.
- **Network modes** `none | package | open`, only where the provider really enforces them.
- **Keys never printed**: read from env vars (or `pass:` / `cmd:` sources), scrubbed from every error.
- **Plug-ins in any language**: providers speak JSON over stdin/stdout; drop `allbox-provider-<name>` on PATH.

Status: core, CLI, MCP server, agent skills and every built-in provider (e2b, daytona, depot, luxor, nirvana,
dedalus, azure, blacksmith, ssh, local) work, each with offline tests; `allbox providers` lists them. See [docs/SPEC.md](docs/SPEC.md) and [FEATURES.json](FEATURES.json).

## Install

```sh
pip install allbox            # core + local
pip install 'allbox[e2b]'     # plus a provider SDK (e2b, daytona, luxor, or all)
```

From a checkout: `pip install -e '.[dev]'`.

## Quickstart

```sh
export E2B_API_KEY=...                       # or DAYTONA_API_KEY, DEPOT_TOKEN, LUXOR_API_KEY, ...
allbox doctor                                   # keys, CLIs and SDKs per provider
allbox route --cpu 4 --mem 8 --network none     # which provider fits, and why the others do not

allbox create --cpu 2 --mem 4 --ttl 30 --network none --name demo   # routed; or -p e2b
allbox put demo ./src /work/src
allbox exec demo -- "cd /work/src && make test"  # streams output, exits with the command's code
allbox get demo /work/src/out ./out
allbox ls                                        # your boxes; expired ones flagged
allbox cost
allbox rm demo                                   # or: allbox rm --mine
```

Offline, no keys, for trying it out:

```sh
allbox create -p local --ttl 10 --name t1
allbox exec t1 -- 'echo hi from $PWD'
allbox rm t1
```

Every command takes `--json` for scripts and agents.

## MCP server

`allbox mcp` serves the same operations as MCP tools over stdio, for agents that speak MCP:

```sh
pip install 'allbox[mcp]'
claude mcp add allbox -- allbox mcp        # Claude Code
```

Other clients (JSON config):

```json
{ "mcpServers": { "allbox": { "command": "allbox", "args": ["mcp"] } } }
```

Tools: `providers`, `route`, `create`, `exec`, `put`, `get`, `ls`, `rm`, `extend`, `cost`, `reap`, `doctor`.
They go through the same `Client` as the CLI, so the guards are the same: only boxes this install created,
a TTL on every box (`create` requires `ttl_min > 0`; no-end boxes are CLI only), and the cost cap. On top:
`put`/`get` local paths stay inside one folder (config `mcp.root`, default `~/.local/share/allbox/work`; `get`
never overwrites unless `overwrite=true`), the `local` provider is refused unless config `mcp.allow_local = true`,
and a cap above the configured one needs config `mcp.allow_cap_override = true` plus a `max_usd_reason`, stored
on the box's ledger row. Errors come back as tool errors with the CLI's JSON `{"error","kind","exit"}`; `exec`
output keeps the last 20,000 characters per stream (`max_output_chars`).

## Agent skills

[skills/](skills/) holds Agent Skills (`SKILL.md` folders) for Claude Code and similar agents: a router skill
(`allbox`: when to use a sandbox, which provider, commands, safety rules) and one per provider (setup, limits,
prices with a date, gotchas).

```sh
allbox skills install                   # into ~/.claude/skills
allbox skills install --dir PATH        # any agent's skills dir; --force replaces existing copies
```

## Config (optional)

`~/.config/allbox/config.toml`:

```toml
max_usd = 5.0
default_ttl_min = 60

[providers.e2b]
key = "pass:path/to/entry"     # or env:NAME, cmd:SHELL COMMAND, file:PATH
max = { cpu = 8, mem_gib = 8 } # your plan's limits
```

## Writing a provider

Implement the ops in [docs/SPEC.md](docs/SPEC.md#provider-plug-in-contract) either as a Python class in
`allbox/providers/<name>.py` or as an executable `allbox-provider-<name>` in any language:

```sh
echo '{"cpu":1,"mem_gib":1,"network":"open","life_s":600,"labels":{}}' | allbox-provider-myco create
# {"id": "box-123", "cpu": 1, "mem_gib": 1, "disk_gib": 10}
```

## License

MIT, see [LICENSE](LICENSE).
