# Connect your sandboxes

allbox talks to each sandbox provider with **your own account**. "Connecting" a provider means giving allbox
that account's key (or CLI login). Nothing else: no server to run, no account with allbox.

This page walks you through it: install, connect one provider, check it, add more, then use them from the shell,
Python or an AI agent.

- [1. Install](#1-install)
- [2. Pick a provider](#2-pick-a-provider)
- [3. Connect it](#3-connect-it) (one short block per provider)
- [4. Check it works](#4-check-it-works)
- [5. Keep keys out of your shell (config file)](#5-keep-keys-out-of-your-shell-config-file)
- [6. Several providers: how allbox picks one](#6-several-providers-how-allbox-picks-one)
- [7. Work in a box](#7-work-in-a-box)
- [8. From Python](#8-from-python)
- [9. From an AI agent (MCP and skills)](#9-from-an-ai-agent-mcp-and-skills)
- [10. When something fails](#10-when-something-fails)

## 1. Install

Python 3.10+ (3.11+ for e2b):

```sh
pip install 'allbox[all]'        # every provider's SDK + MCP
pip install 'allbox[e2b]'        # or only the ones you use
```

Extras: `e2b`, `daytona`, `luxor`, `quietrobot`, `mcp`, `all`. depot, nirvana, dedalus, azure and blacksmith need no extra
(plain HTTPS or their own CLI). With uv: `uv tool install 'allbox[all]'`.

Try it with no account at all, on the `local` provider (a plain folder on your machine, **no isolation**):

```sh
allbox create -p local --ttl 10 --name t1
allbox exec t1 -- 'echo hi from $PWD'
allbox rm t1
```

## 2. Pick a provider

Start with one. **e2b** is the easiest first pick for small throwaway boxes; add others when you need what they do.

| provider | pick it for | login | extra tools |
|---|---|---|---|
| [e2b](providers/e2b.md) | small throwaway boxes, fast starts (up to 8 vCPU / 8 GiB, under 24 h) | `E2B_API_KEY` | extra `e2b` |
| [daytona](providers/daytona.md) | Docker in Docker, any image, GPUs | `DAYTONA_API_KEY` | extra `daytona` |
| [depot](providers/depot.md) | native arm64, fast Docker builds (2 to 64 vCPU, 24 h max) | `DEPOT_TOKEN` | none |
| [luxor](providers/luxor.md) | 8 to 32 vCPU, many boxes at once, pause that keeps memory | `LUXOR_API_KEY` | extra `luxor` |
| [nirvana](providers/nirvana.md) | cheapest big CPU boxes, own public IP, SSH | `NIRVANA_API_KEY` | `ssh`, `ssh-keygen` |
| [azure](providers/azure.md) | very big boxes (up to 64 vCPU / 512 GB), long runs | `az login` | `az`, `ssh`, `ssh-keygen` |
| [dedalus](providers/dedalus.md) | a disk that survives sleep, no 24 h cap | `DEDALUS_API_KEY` | none |
| [quietrobot](providers/quietrobot.md) | an enforced network you can cut on a running box (up to 8 vCPU / 16 GiB) | `QR_API_KEY` | extra `quietrobot` |
| [blacksmith](providers/blacksmith.md) | a warm CI runner (GitHub Actions) only; never for untrusted code | `blacksmith auth login` | `blacksmith`, `git` |
| [ssh](providers/ssh.md) | your own Linux host (VM or server), one Docker container per box | `ALLBOX_SSH_KEY` (an SSH private key) | `ssh` |

## 3. Connect it

Each block: where to get the key, how to give it to allbox. Every one ends with `allbox doctor` (step 4).

### e2b

1. Make an account at https://e2b.dev and copy an API key from the dashboard (Keys).
2. `export E2B_API_KEY=e2b_...`
3. Needs the `e2b` extra and Python 3.11+.

### daytona

1. Make an account at https://app.daytona.io and copy an API key from the dashboard (Keys).
2. `export DAYTONA_API_KEY=dtn_...`
3. Needs the `daytona` extra. allbox works with both Daytona platforms; see [providers/daytona.md](providers/daytona.md)
   for `options.platform`.

### depot

1. Make an account at https://depot.dev, then an **organization** token (org settings, API tokens).
2. `export DEPOT_TOKEN=...` (a token that sees several orgs also needs `options.org_id`, see the provider page).

### luxor

1. Make an account at https://luxor.ai and copy an API key from the workspace settings (starts with `lx_`).
2. `export LUXOR_API_KEY=lx_...`
3. Needs the `luxor` extra.

### nirvana

1. Make an account at https://nirvanalabs.io and make an org API key in the dashboard.
2. `export NIRVANA_API_KEY=...`
3. `ssh` and `ssh-keygen` must be on PATH (allbox makes a fresh SSH key per box).

### azure

1. An Azure subscription with credit or billing.
2. Install the Azure CLI and log in: `az login`. allbox uses that login; it never holds an Azure key.
   Set `AZURE_SUBSCRIPTION_ID` to pick one subscription when you have several.
3. `ssh` and `ssh-keygen` must be on PATH. Boxes only accept SSH from your current public IP.

### dedalus

1. Make an account at https://dedaluslabs.ai and copy an API key from the dashboard (starts with `dsk_`).
2. `export DEDALUS_API_KEY=dsk_...`

### quietrobot

1. Make an account at https://quietrobot.ai and make an API key in the dashboard (API keys, starts with `qr_live_`).
2. `export QR_API_KEY=qr_live_...`
3. Needs the `quietrobot` extra.
4. A Free account has no `open` network: create with `--network package` or `none`, and `--ttl 60` at most.

### blacksmith

For CI-style work only: a Blacksmith Testbox is a GitHub Actions job kept alive, with your repo's CI secrets in it.
allbox never picks it unless you name it.

1. A GitHub org with the Blacksmith GitHub App installed (https://app.blacksmith.sh).
2. Install the `blacksmith` CLI and log in: `blacksmith auth login`.
3. In your repo, run `blacksmith testbox init` once and push the workflow it writes.
4. Tell allbox which repo and workflow, in the config file (step 5):

   ```toml
   [providers.blacksmith]
   options = { repo = "owner/name", workflow = "blacksmith-testbox.yml", ref = "main" }
   ```

### ssh

Your own Linux host as a provider: allbox runs one Docker container per box on it. Nothing is billed by allbox.

1. On the host: sshd with key login for a user, Docker, and that user in the `docker` group (`docker info` works).
2. Give allbox the SSH private key (not encrypted): `export ALLBOX_SSH_KEY="$(cat ~/.ssh/allbox_host)"`, or
   `options.key_file` in the config.
3. Tell allbox where the host is, in the config file (step 5):

   ```toml
   [providers.ssh]
   options = { host = "203.0.113.10", user = "boxes", image = "ubuntu:24.04", known_hosts = "203.0.113.10 ssh-ed25519 AAAA..." }
   ```

   `known_hosts` pins the host's key (get it with `ssh-keyscan -t ed25519 HOST`). More options:
   [providers/ssh.md](providers/ssh.md).

## 4. Check it works

```sh
allbox doctor
```

```text
ok  local
NO  e2b: no key: set E2B_API_KEY; missing py:e2b (pip install 'allbox[e2b]')
NO  daytona: no key: set DAYTONA_API_KEY
ok  azure
```

Every `NO` line says what is missing. Fix it, run `doctor` again. Then try a box without paying anything:

```sh
allbox create -p e2b --cpu 2 --mem 2 --ttl 30 --dry-run    # shows the plan and the price, creates nothing
```

`allbox providers` lists every provider with its limits, network modes and whether its key is present.

## 5. Keep keys out of your shell (config file)

Env vars work, but you can also point allbox at a password manager or a file. Make
`~/.config/allbox/config.toml` (all optional):

```toml
max_usd = 5.0              # refuse a create whose TTL x price is over this (raise per box with --max-usd)
default_ttl_min = 60       # every box is deleted after this many minutes unless you say otherwise

[providers.e2b]
key = "pass:sandbox/e2b"   # `pass show sandbox/e2b`, first line

[providers.daytona]
key = "cmd:op read op://Private/daytona/key"   # any command that prints the key (1Password here)

[providers.depot]
key = "file:~/.secrets/depot-token"

[providers.luxor]
key = "env:MY_LUXOR_KEY"   # an env var with another name
max = { cpu = 8, mem_gib = 16 }   # lower allbox's limits to your plan

[providers.azure]
off = true                 # never use this one
```

Key sources: `env:NAME`, `pass:ENTRY`, `cmd:SHELL COMMAND`, `file:PATH`. With no `key` line, allbox reads the
provider's usual env var (the "login" column above). Keys are never printed: allbox scrubs them from every error.

Other places: `$ALLBOX_CONFIG` picks another config file; `$ALLBOX_STATE_DIR` moves allbox's own records (default
`~/.local/state/allbox`).

## 6. Several providers: how allbox picks one

Connect as many as you like. When you do not name one (`-p NAME`), `allbox route` (and `create` with no `-p`)
drops the ones that cannot do the job, then takes the first left in this order:

1. **e2b**: small throwaway box
2. **daytona**: Docker in Docker, GPUs
3. **depot**: only here when you ask arm64 or Docker
4. **luxor**: 8 to 32 vCPU
5. **nirvana**, then **azure**, then **depot**: big CPU or RAM, cheapest first
6. **dedalus**: persistent disk
7. **quietrobot**: enforced network, up to 8 vCPU / 16 GiB, no 24 h cap
8. **blacksmith** and **local**: only when you allow them (`--allow blacksmith`)

A provider is dropped when it is off, has no key, cannot enforce the network mode you asked, lacks something
you asked (`--arch arm64`, `--docker`, `--gpu`, `--pause`, `--persistent`...), is too small, cannot live as long
as the TTL, or would cost more than the cap. Ask why:

```sh
allbox route --cpu 16 --mem 64 --network none
```

```text
pick: azure
  1. azure  ~$0.7314/h  est $0.7314
  out e2b: 16 vCPU over its max 8; 64 GiB RAM over its max 8
  out daytona: no key set (DAYTONA_API_KEY); 64 GiB RAM over its max 32
  out nirvana: no key set (NIRVANA_API_KEY); cannot enforce network 'none' (has open)
  ...
create tries: azure (up to 3 providers, 2 retries each on rate or outage)
```

The answer names the pick and, for every other provider, the reason it was dropped.

If the pick fails before it makes a box (quota full, key refused, size not offered, rate limit, provider
down), `create` tries the next provider on the `create tries` line and prints each try. If the outcome is
unknown (a timeout: a box might exist), it stops and keeps the row so `allbox ls` finds the box. With
`-p NAME` there is no fallback unless you give one: `--fallback daytona,luxor`. `--no-fallback` turns it off.
Tune it in config under `[fallback]` (`max_providers`, `retries`, `backoff_s`).

## 7. Work in a box

```sh
allbox create --cpu 2 --mem 4 --ttl 30 --network none --name demo   # routed; add -p e2b to choose
allbox put demo ./src /work/src                                     # copy files in
allbox exec demo -- "cd /work/src && make test"                     # streams output, exits with its code
allbox get demo /work/src/out ./out                                 # copy files out
allbox start demo --name srv -- "python3 -m http.server 8000"      # background job, survives the call
allbox logs demo srv --follow                                       # its output (also: jobs, wait, kill, write)
allbox sync ./src demo:/work/src                                    # again later: only changed files move
allbox extend demo 30                                               # 30 more minutes
allbox ls                                                           # your boxes, expired ones flagged
allbox cost                                                         # spend so far
allbox rm demo                                                      # or: allbox rm --mine
```

- **Network:** `--network none` (no internet), `package` (package registries only, plus `--host NAME` for more),
  `open` (default). allbox refuses a mode the provider cannot really enforce instead of pretending.
- **Safety you get for free:** every box has a TTL and is deleted when it runs out (`--keep` turns that off);
  allbox only touches boxes it created; a create over the cost cap is refused (exit 4).
- **Scripts:** every command takes `--json` and prints one JSON object.

## 8. From Python

```python
from allbox.core import Client

c = Client()  # same config and keys as the CLI
box = c.create(provider="e2b", cpu=2, mem_gib=2, ttl_min=30, network="none", name="demo")
c.put("demo", "./src", "/work/src")
r = c.exec("demo", "cd /work/src && make test", timeout_s=600)
print(r["exit"], r["stdout"])
c.get("demo", "/work/src/out", "./out")
c.rm("demo")
```

Leave out `provider` to let allbox route. Guard failures raise `allbox.guard.Refused`; provider failures raise
`allbox.contract.ProviderError` with a `.kind` (`auth`, `quota`, `image`, `gone`, `outage`...).

## 9. From an AI agent (MCP and skills)

**MCP** (Claude Code, Cursor, any MCP client): the same operations as tools, with the same guards plus a few more
(files only from one folder, no `local` boxes, no cap raise unless your config allows it).

```sh
pip install 'allbox[mcp]'
claude mcp add allbox -- allbox mcp                                   # Claude Code
```

```json
{ "mcpServers": { "allbox": { "command": "allbox", "args": ["mcp"] } } }
```

The agent uses your connected providers: connect them first (steps 3 to 5) and check with `allbox doctor`.

**Skills:** `allbox skills install` copies a router skill and one skill per provider into `~/.claude/skills`
(`--dir PATH` for another agent), so the agent knows when to use a sandbox and which provider fits.

## 10. When something fails

| you see | what to do |
|---|---|
| `NO e2b: no key: set E2B_API_KEY` | set the env var, or a `key` line in the config (step 5) |
| `missing py:e2b (pip install 'allbox[e2b]')` | install that extra |
| `the e2b SDK needs Python 3.11+` | reinstall allbox under Python 3.11 or newer (the e2b extra installs nothing on 3.10) |
| `NO azure` / `NO blacksmith` | run `az login` / `blacksmith auth login`, and check the CLI is on PATH |
| exit 4, over the cost cap | shorten `--ttl`, use a smaller box, or raise `--max-usd` |
| exit 2, `not created by this install` | allbox only acts on boxes it made; remove other boxes with the provider's own console |
| a create is refused for the network mode | that provider cannot enforce it; pick another (`allbox route --network none`) |
| kind `image` | the image or template name does not exist on that provider (check the tag) |
| kind `quota` / `rate` | your plan's limit: wait, remove old boxes (`allbox rm --mine`), or lower `max` in the config |
| a box you forgot | `allbox ls`, then `allbox rm NAME`; `allbox reap` deletes every box of yours past its TTL |

Exit codes: 0 ok, 1 provider error, 2 refused by a guard, 4 over the cost cap, 64 bad usage; `exec` exits with
the command's own code. Full reference: [SPEC.md](SPEC.md). Per-provider options and gotchas:
[providers/](providers/).

## 11. Call keyed APIs from a box (egress proxy)

Code in a box often needs an API that wants a key (an LLM API, GitHub). Putting the key in the box hands it to
whatever runs there. Instead, run the allbox **egress proxy** on a host you control: the box gets a short-lived
**box token**, the proxy swaps it for the real key on the way out. The key never enters the box.

**1. A shared secret** (signs box tokens; the host that creates boxes and the proxy host both need it):

```sh
python3 -c 'import secrets; print(secrets.token_urlsafe(32))' | pass insert -m allbox/proxy-secret
```

**2. A rules file** on the proxy host, e.g. `~/.config/allbox/proxy.toml`:

```toml
secret = "pass:allbox/proxy-secret"

[hosts."api.anthropic.com"]
header = "x-api-key"
key = "pass:api/anthropic"         # env:, pass:, cmd:, file: like provider keys

[hosts."api.openai.com"]
key = "env:OPENAI_API_KEY"         # header defaults to authorization, sent as "Bearer KEY"

[hosts."api.github.com"]
key = "cmd:gh auth token"
```

**3. Run it** where your boxes can reach it (a small VM, your SSH host; a box can not reach your laptop):

```sh
allbox proxy serve --listen 0.0.0.0:8790 --rules ~/.config/allbox/proxy.toml \
  --tls-cert cert.pem --tls-key key.pem          # or put it behind Caddy or another TLS front
```

**4. Create boxes with it** (on the machine you run allbox from):

```toml
[proxy]                            # in config.toml, so you can drop --proxy
url = "https://proxy.example.com:8790"
secret = "pass:allbox/proxy-secret"
```

```sh
allbox create --ttl 30 --cred api.anthropic.com --name agent1
allbox exec agent1 -- 'python3 my_agent.py'   # the Anthropic SDK just works
```

Every `allbox exec` in that box gets:

| env | value |
|---|---|
| `ALLBOX_PROXY_URL`, `ALLBOX_PROXY_TOKEN` | the proxy and the box token: call `$ALLBOX_PROXY_URL/h/<host>/<path>` with header `x-allbox-token: $ALLBOX_PROXY_TOKEN` (or `Authorization: Bearer`) |
| `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY` | with `--cred api.anthropic.com` (the key var holds the box token) |
| `OPENAI_BASE_URL`, `OPENAI_API_KEY` | with `--cred api.openai.com` |
| `OPENROUTER_BASE_URL`, `OPENROUTER_API_KEY` | with `--cred openrouter.ai` |

Any other host: `curl "$ALLBOX_PROXY_URL/h/api.github.com/user" -H "x-allbox-token: $ALLBOX_PROXY_TOKEN"`.

Rules: the token works only for its `--cred` hosts, and only until the box's TTL (`extend` makes a new one;
`--keep` is refused). `--network none` is refused (the box could not reach the proxy); with `--network package`
the proxy host is added to the allow list. The proxy logs box, host, method, path (no query), status and size,
never a key or token. Over MCP, `creds` must be listed in config `mcp.proxy_hosts`.
