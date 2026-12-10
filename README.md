# allbox

**One CLI and Python library for cloud sandboxes.** Connect the providers you already pay for, then create, use
and delete boxes with the same commands everywhere:

**e2b · daytona · depot · luxor · nirvana · azure · dedalus · blacksmith** (CI Testboxes) · **ssh** (your own host,
Docker per box), plus `local` for tests.

```sh
allbox create --cpu 2 --mem 4 --ttl 30 --network none --name demo   # allbox picks the provider that fits
allbox put demo ./src /work/src
allbox exec demo -- "cd /work/src && make test"
allbox rm demo
```

## Get started in 3 steps

**1. Install** (Python 3.10+, 3.11+ for e2b):

```sh
pip install 'allbox[all]'        # or: uv tool install 'allbox[all]'
```

**2. Connect a provider:** give allbox your account's key. e2b is the easiest first one:

```sh
export E2B_API_KEY=e2b_...       # from https://e2b.dev, dashboard, Keys
```

Every provider's key, where to get it, and how to keep keys in `pass`, 1Password or a file:
**[docs/connect.md](docs/connect.md)**.

**3. Check and go:**

```sh
allbox doctor                                        # ok / NO per provider, and what is missing
allbox create -p e2b --ttl 30 --name t1 --dry-run    # plan and price, creates nothing
allbox create -p e2b --ttl 30 --name t1
allbox exec t1 -- 'uname -a'
allbox rm t1
```

No account yet? `allbox create -p local --ttl 10 --name t1` runs a box as a plain folder on your machine.

## Which provider?

| provider | best for |
|---|---|
| e2b | small throwaway boxes, fast starts |
| daytona | Docker in Docker, any image, GPUs |
| depot | native arm64, fast Docker builds |
| luxor | 8 to 32 vCPU, many boxes at once |
| nirvana | cheapest big CPU boxes, SSH |
| azure | very big boxes (64 vCPU / 512 GB), long runs |
| dedalus | a disk that survives sleep |
| blacksmith | a warm GitHub Actions runner (CI only) |
| ssh | your own Linux host over SSH, one Docker container per box |

Connect several and allbox routes each box to the first one that fits. `allbox route --cpu 16 --mem 64` shows
the pick and why every other provider was left out. Details: [docs/connect.md#6](docs/connect.md#6-several-providers-how-allbox-picks-one).

## Safe by default

- **Every box ends:** a TTL on every box (default 60 min), deleted by the provider or a background reaper, with
  `allbox reap` as a backstop. `--keep` is the only way to a box with no end.
- **Only your boxes:** allbox labels and records every box it makes, and refuses to touch any other.
- **Cost cap:** a create whose list price x TTL is over the cap (default $5) is refused unless you raise it.
- **Real network modes:** `none`, `package` (registries only) or `open`, and only where the provider enforces them.
- **Keys never printed:** read from env vars, `pass`, a command or a file; scrubbed from every error.

## Use it from

- **The shell:** every command takes `--json` for scripts. `allbox --help` lists them all.
- **Python:** `from allbox.core import Client`, same commands as methods. Example in
  [docs/connect.md#8](docs/connect.md#8-from-python).
- **AI agents:** `allbox mcp` is an MCP server (`claude mcp add allbox -- allbox mcp`), and
  `allbox skills install` adds agent skills for every provider. See [docs/connect.md#9](docs/connect.md#9-from-an-ai-agent-mcp-and-skills).

## Docs

- [docs/connect.md](docs/connect.md): connect providers, config file, routing, Python, agents, troubleshooting
- [docs/providers/](docs/providers/): one page per provider (options, limits, prices, gotchas)
- [docs/SPEC.md](docs/SPEC.md): full reference (commands, guards, plug-in contract)

## Add your own provider

Implement the ops in [docs/SPEC.md](docs/SPEC.md#provider-plug-in-contract) as a Python class in
`allbox/providers/<name>.py`, or as an executable `allbox-provider-<name>` on PATH in any language (JSON over
stdin and stdout):

```sh
echo '{"cpu":1,"mem_gib":1,"network":"open","life_s":600,"labels":{}}' | allbox-provider-myco create
# {"id": "box-123", "cpu": 1, "mem_gib": 1, "disk_gib": 10}
```

Development: `pip install -e '.[dev]'`, then `pytest`. Status of every feature: [FEATURES.json](FEATURES.json).

## License

MIT, see [LICENSE](LICENSE).
