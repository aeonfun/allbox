<p align="center">
  <img src="docs/assets/readme-hero.jpg" alt="allbox - run code in any cloud sandbox. Shown as the allbox mark, a dashed cube with an orange chevron, inside a white ring over a dusk sky and a sea of clouds." width="100%" />
</p>

<h1 align="center">allbox</h1>

<p align="center">
  <strong>Star us&nbsp;❤️&nbsp;→</strong>&nbsp;&nbsp;
  <a href="https://github.com/aeonfun/allbox/stargazers"><img src="docs/assets/btn-star.svg" alt="Star allbox on GitHub" height="34" align="absmiddle"></a>&nbsp;&nbsp;
  <a href="https://pypi.org/project/allbox/"><img src="docs/assets/btn-pypi.svg" alt="allbox on PyPI" height="34" align="absmiddle"></a>&nbsp;&nbsp;
  <a href="docs/connect.md"><img src="docs/assets/btn-docs.svg" alt="allbox docs: connect your sandboxes" height="34" align="absmiddle"></a>&nbsp;&nbsp;
  <a href="https://www.aeon.fun/products#allbox"><img src="docs/assets/btn-site.svg" alt="allbox on aeon.fun" height="34" align="absmiddle"></a>&nbsp;&nbsp;
  <a href="https://x.com/aeonframework"><img src="docs/assets/btn-x.svg" alt="@aeonframework on X" height="34" align="absmiddle"></a>
</p>

<div align="center">

[![PyPI](https://img.shields.io/pypi/v/allbox?style=flat-square&label=pypi&color=F4EFE1&labelColor=0d0c0a&logo=pypi&logoColor=F4EFE1)](https://pypi.org/project/allbox/)
[![python](https://img.shields.io/badge/python-3.10+-F4EFE1?style=flat-square&labelColor=0d0c0a)](https://www.python.org/)
[![license](https://img.shields.io/badge/license-MIT-F4EFE1?style=flat-square&labelColor=0d0c0a)](LICENSE)
[![CI](https://img.shields.io/github/actions/workflow/status/aeonfun/allbox/ci.yml?branch=main&style=flat-square&label=ci&color=F4EFE1&labelColor=0d0c0a)](https://github.com/aeonfun/allbox/actions/workflows/ci.yml)

</div>

**Run code in any cloud sandbox with the same commands, from your terminal, Python or an AI agent - OpenRouter for sandbox.** Connect the providers you already pay for, then create, use
and delete boxes with the same commands everywhere:

**e2b · daytona · depot · luxor · nirvana · azure · dedalus · blacksmith** (CI Testboxes) · **ssh** (your own host,
Docker per box) · **phron**, plus `local` for tests.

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
| [e2b](https://e2b.dev) | small throwaway boxes, fast starts |
| [daytona](https://www.daytona.io) | Docker in Docker, any image, GPUs |
| [depot](https://depot.dev) | native arm64, fast Docker builds |
| [luxor](https://luxor.ai) | 8 to 32 vCPU, many boxes at once |
| [nirvana](https://nirvanalabs.io) | cheapest big CPU boxes, SSH |
| [azure](https://azure.microsoft.com) | very big boxes (64 vCPU / 512 GB), long runs |
| [dedalus](https://dedaluslabs.ai) | a disk that survives sleep |
| [blacksmith](https://www.blacksmith.sh) | a warm GitHub Actions runner (CI only) |
| ssh | your own Linux host over SSH, one Docker container per box |
| [phron](https://phron.net/products/sandboxes/) | standard or VM sandboxes in Europe, pause that keeps memory |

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
