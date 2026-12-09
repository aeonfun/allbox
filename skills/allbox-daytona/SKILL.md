---
name: allbox-daytona
description: "Daytona sandboxes through allbox: Docker in Docker or compose, GPUs, any OCI image, bench boxes, enforced network modes, live network change. Second in the allbox routing order. Setup, tier limits, prices and gotchas."
---

# allbox on Daytona

Daytona runs sandboxes from any OCI image, with Docker inside, GPU boxes and snapshots. allbox routes here
when a job needs Docker, a GPU or its own image. See the `allbox` skill for the shared commands and safety rules.

## Good for

- Docker in Docker, `docker compose`, building and running images inside the box.
- GPUs, any registry image (`--image`), bench sandboxes.
- Network modes `none`, `package`, `open`, and changing the mode of a running box.

Not for: runs over 24 h (nirvana, azure, dedalus), arm64 (depot).

## Setup

1. Account at https://app.daytona.io, API key in the dashboard (Keys).
2. `export DAYTONA_API_KEY=dtn_...` (plus `DAYTONA_API_URL` for a non-default endpoint).
3. `pip install 'allbox[daytona]'` (the `daytona` Python SDK). Optional CLI: `brew install daytonaio/cli/daytona`.
4. `allbox doctor`.

## Commands

```sh
allbox route --docker --cpu 2 --mem 4            # daytona is the usual pick for Docker
allbox create -p daytona --cpu 2 --mem 4 --ttl 60 --name d1
allbox create -p daytona --image python:3.12-slim --ttl 30 --network none
allbox route --gpu                                # GPU boxes
allbox exec d1 -- 'docker run --rm hello-world'
allbox rm d1
```

The TTL is set as the box's own auto-delete, so the box ends at its TTL even if this machine is off.

## Limits and prices (as of 2026-12-09, from daytona.io/pricing and the docs)

- Usage, billed per second: $0.0504 per vCPU hour, $0.0162 per GiB RAM hour, $0.000108 per GiB disk hour
  (first 5 GiB free). $200 free compute for new accounts.
- Per box: 24 h max life on the current platform. Per box size depends on the org tier; allbox defaults to
  4 vCPU / 8 GiB / 10 GiB. Raise `[providers.daytona] max = {cpu = ..., mem_gib = ...}` to your org's limits.
- Org totals by tier (vCPU / RAM / storage): Tier 1 (email verified) 10 / 10 GiB / 30 GiB; Tier 2 (card + $25)
  100 / 200 GiB / 300 GiB; Tier 3 ($500 top-up) 250 / 500 GiB / 2 TiB; Tier 4 500 / 1 TiB / 5 TiB.
- Network limits can also follow the billing tier.

## Gotchas

- Two platform generations exist; keys from one get 401 on the other. Use a key for the API your SDK talks to.
- Daytona CLI sizes: `--cpu` is in cores (1 core = 2 vCPU) and `--memory`/`--disk` in MiB; allbox takes vCPU and GiB.
- Boxes run as `root`, x86_64. Right after create a box can say "creating" for a few seconds.
- Preview URLs for a port are public to anyone with the (signed) link.
- macOS boxes need a paid reservation: never create one without the user's go.
- Never bulk-delete with `daytona sandbox delete --all`: it wipes every box in the org. Use `allbox rm`.
