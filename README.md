# open-sandbox

One easy, safe CLI (`osb`) and Python library for cloud sandboxes: **e2b, daytona, depot, luxor, nirvana,
dedalus, azure, blacksmith** (Testboxes), plus `local` (subprocess or Docker) for tests.

Same commands on every provider, and the same safety rules:

- **Owner ledger + owner label** on every box. Commands only act on boxes this install created; a foreign box
  is refused (exit 2), and a list with one foreign box is refused whole.
- **TTL auto-delete** on every box (default 60 min), by the provider itself or a detached reaper, with
  `osb reap` as the backstop. No-end boxes need `--ttl 0 --keep`.
- **Cost cap** per create: list price x TTL over the cap (default $5) is refused (exit 4) unless you raise it
  with `--max-usd`.
- **Network modes** `none | package | open`, only where the provider really enforces them.
- **Keys never printed**: read from env vars (or `pass:` / `cmd:` sources), scrubbed from every error.
- **Plug-ins in any language**: providers speak JSON over stdin/stdout; drop `osb-provider-<name>` on PATH.

Status: core, CLI and the `local` provider work; the cloud providers are being filled in
(`osb providers` shows which are built). See [docs/SPEC.md](docs/SPEC.md) and [FEATURES.json](FEATURES.json).

## Install

```sh
pip install open-sandbox            # core + local
pip install 'open-sandbox[e2b]'     # plus a provider SDK (e2b, daytona, luxor, or all)
```

From a checkout: `pip install -e '.[dev]'`.

## Quickstart

```sh
export E2B_API_KEY=...                       # or DAYTONA_API_KEY, DEPOT_TOKEN, LUXOR_API_KEY, ...
osb doctor                                   # keys, CLIs and SDKs per provider
osb route --cpu 4 --mem 8 --network none     # which provider fits, and why the others do not

osb create --cpu 2 --mem 4 --ttl 30 --network none --name demo   # routed; or -p e2b
osb put demo ./src /work/src
osb exec demo -- "cd /work/src && make test"  # streams output, exits with the command's code
osb get demo /work/src/out ./out
osb ls                                        # your boxes; expired ones flagged
osb cost
osb rm demo                                   # or: osb rm --mine
```

Offline, no keys, for trying it out:

```sh
osb create -p local --ttl 10 --name t1
osb exec t1 -- 'echo hi from $PWD'
osb rm t1
```

Every command takes `--json` for scripts and agents.

## Config (optional)

`~/.config/open-sandbox/config.toml`:

```toml
max_usd = 5.0
default_ttl_min = 60

[providers.e2b]
key = "pass:path/to/entry"     # or env:NAME, cmd:SHELL COMMAND, file:PATH
max = { cpu = 8, mem_gib = 8 } # your plan's limits
```

## Writing a provider

Implement the ops in [docs/SPEC.md](docs/SPEC.md#provider-plug-in-contract) either as a Python class in
`open_sandbox/providers/<name>.py` or as an executable `osb-provider-<name>` in any language:

```sh
echo '{"cpu":1,"mem_gib":1,"network":"open","life_s":600,"labels":{}}' | osb-provider-myco create
# {"id": "box-123", "cpu": 1, "mem_gib": 1, "disk_gib": 10}
```

## License

MIT, see [LICENSE](LICENSE).
