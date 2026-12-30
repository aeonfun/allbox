---
name: allbox-phron
description: "Phron through allbox: Standard Sandbox, Standard Devbox or Performance Devbox (a full Linux machine with Docker) in Europe, pause that keeps memory. Use for Docker or a full Linux machine there, or a box that pauses. Setup, sizes, prices, gotchas."
---

# allbox on Phron

A Phron box is a Standard Sandbox (template `base`, the default: an isolated environment for running code), a
Standard Devbox (`computer`: a full Linux machine with its own kernel, Docker, systemd and a desktop) or a
Performance Devbox (`computer@cpu=performance`: the same on faster processors, more sizes, Germany only).
Commands run as `user`, with passwordless sudo.
See the `allbox` skill for the shared commands and safety rules.

## Good for

- Boxes in Europe (Falkenstein by default, `base@hel1` for Helsinki).
- A pause that keeps memory, processes and files.
- Docker or systemd: a Devbox.

Not for: GPUs, arm64, network control (only `open`), snapshots.

## Setup

1. Account at https://phron.net, API key in the console (API Keys).
2. `export PHRON_API_KEY=...`
3. No SDK needed (`pip install allbox`).
4. `allbox doctor`.

## Commands

```sh
allbox create -p phron --cpu 2 --mem 4 --ttl 60 --name dev1
allbox create -p phron --cpu 2 --mem 4 --image computer --ttl 60 --name box1
allbox create -p phron --cpu 2 --mem 4 --image computer@cpu=performance --ttl 60 --name fast1
allbox exec dev1 -- 'uname -a'
allbox pause dev1 && allbox resume dev1
allbox rm dev1 box1 fast1
```

## Limits and prices (as of 2026-12-30, USD, https://phron.net/pricing/sandboxes/)

- Sizes, vCPU with GiB per vCPU: Standard Sandbox 1, 2, 4, 8, 16 or 24 with 2, 3 or 4; Standard Devbox the same up
  to 8 vCPU; Performance Devbox 1 to 16 with 2, 3, 4 or 6, and 24 with 2, 3 or 4.
- Standard Sandbox, per second: $0.001 per vCPU hour, $0.00095 per GiB hour memory, $0.000096 per GiB hour disk
  (4 GiB at least).
- Devboxes cost more: $0.0011 and $0.0022 (Standard), $0.0014 and $0.0031 (Performance) per vCPU hour and GiB hour,
  10 GiB of disk per vCPU free (https://phron.net/pricing/devbox/). allbox's estimate uses the Standard Sandbox
  rate, so it and the cost cap are too low for both.

## Gotchas

- Labels are the box's metadata: `rm`, `extend` and the reaper refuse a box whose live labels do not match.
- `exec`, `put` and `get` refuse a paused box: `resume` first.
- An `exec` longer than 30 min reconnects to its command. Past about 1 MiB of output it can repeat some, and says so.
- A pause ends Phron's timeout: allbox's reaper deletes the box at its TTL (`allbox reap` after a reboot).
