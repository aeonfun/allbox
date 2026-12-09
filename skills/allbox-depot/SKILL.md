---
name: allbox-depot
description: "Depot Sandboxes through allbox: Linux microVMs, 2 to 64 vCPU, up to 256 GB RAM, amd64 or arm64, Docker built in, snapshot/restore, under 24 h. Use for native arm64 or fast Docker builds; priciest per vCPU. Setup, limits, prices, gotchas."
---

# allbox on Depot

A Depot Sandbox is a Linux microVM (Ubuntu 24.04, user `runner` with passwordless sudo, Docker built in)
made through an API. It boots in seconds and lives until its timeout (24 h max). allbox routes here first only
for arm64 or Docker asks, and last for big CPU boxes. See the `allbox` skill for the shared rules.

## Good for

- Native **arm64** boxes (`--arch arm64`) and fast Docker builds.
- Lots of RAM per vCPU under 24 h (up to 4 GB per vCPU, 256 GB at 64 vCPU): memory and disk are not billed.
- Snapshot and restore of the home dir and `/workspace`.

Not for: locked-down network (only `open`), runs over 24 h, cheap big CPU boxes (nirvana, azure).

## Setup

1. Account at https://depot.dev, then an organization token (org settings, API tokens).
2. `export DEPOT_TOKEN=...` (plus `DEPOT_ORG_ID` for a token that sees several orgs).
3. No SDK needed (`pip install allbox`; plain HTTPS). Optional CLI: `brew install depot/tap/depot`.
4. `allbox doctor`.

## Commands

```sh
allbox create -p depot --cpu 8 --mem 32 --arch arm64 --ttl 60 --name arm1
allbox create -p depot --cpu 16 --mem 64 --ttl 30 --dry-run     # price first: 16 vCPU = $2.88/h
allbox exec arm1 -- 'uname -m && docker --version'
allbox rm arm1
```

## Limits and prices (as of 2026-12-09, from depot.dev/pricing and the docs)

- $0.00005 per vCPU second (about $0.18 per vCPU hour); memory and disk are not billed.
  2 vCPU = $0.36/h, 8 = $1.44/h, 32 = $5.76/h, 64 = $11.52/h. Check the cost cap: a 64 vCPU box for an hour
  is over the default $5 cap.
- Plans: Developer $20/month with 2,000 included minutes, Startup $200/month with 20,000 (minutes counted at
  2 vCPU and shared with Depot CI and agents).
- Per box: 2 to 64 vCPU, at most 4 GB RAM per vCPU, whole GB only, 24 h max life.

## Gotchas

- **1 vCPU is refused**, and very odd sizes above 64 can fail to boot. Memory over 4 GB per vCPU is refused.
- Disk floor is about 150 GB whatever you ask.
- No labels: ownership is the box name plus the allbox ledger.
- No `/workspace` by default; files run as `runner` (no root writes without sudo).
- The arm64 image has Docker and Node but no Go, and Rust off the PATH (`. ~/.cargo/env`).
- Output streams one event per line (about 3,500 lines/s): write big output to a file and `allbox get` it.
- Depot Cache env vars (cache tokens) are in the box by default and can read and write the org cache:
  do not run untrusted code here unless the cache is turned off for the box.
- Custom images must be Depot snapshot images on `registry.depot.dev`, not plain Docker Hub refs.
- Ended boxes cannot restart: snapshot first if you need the files. Snapshots keep home + `/workspace` only.
