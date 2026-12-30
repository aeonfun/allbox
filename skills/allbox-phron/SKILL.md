---
name: allbox-phron
description: "Phron Sandboxes through allbox: standard sandboxes or VM sandboxes (own Linux kernel, Docker, systemd, desktop) in Europe, pause that keeps memory. Use for Docker or a full Linux machine there, or a box that pauses. Setup, sizes, prices, gotchas."
---

# allbox on Phron

A Phron box is a standard sandbox (template `base`, the default) or a VM sandbox (template `computer`): a virtual
machine with its own Linux kernel, Docker, systemd and a desktop. Commands run as `user`, with passwordless sudo.
See the `allbox` skill for the shared commands and safety rules.

## Good for

- Boxes in Europe (Falkenstein by default, `base@hel1` for Helsinki).
- A pause that keeps memory, processes and files.
- Docker or systemd: a VM sandbox.

Not for: GPUs, arm64, network control (only `open`), snapshots.

## Setup

1. Account at https://phron.net, API key in the console (API Keys).
2. `export PHRON_API_KEY=...`
3. No SDK needed (`pip install allbox`).
4. `allbox doctor`.

## Commands

```sh
allbox create -p phron --cpu 2 --mem 4 --ttl 60 --name dev1
allbox create -p phron --cpu 2 --mem 4 --image computer --ttl 60 --name vm1
allbox exec dev1 -- 'uname -a'
allbox pause dev1 && allbox resume dev1
allbox rm dev1 vm1
```

## Limits and prices (as of 2026-12-30, USD, https://phron.net/pricing/sandboxes/)

- Sizes: 1, 2, 4, 8 or 16 vCPU with 2, 3 or 4 GiB per vCPU. VM sandboxes stop at 8.
- standard sandbox, per second: $0.001 per vCPU hour, $0.00095 per GiB hour memory, $0.000096 per GiB hour disk
  (4 GiB at least).
- VM sandbox: its own vCPU and memory rates, 10 GiB of disk per vCPU included (https://phron.net/pricing/devbox/).
  allbox's estimate uses the standard rate, so it and the cost cap are too low for VM sandboxes.

## Gotchas

- Labels are the box's metadata: `rm`, `extend` and the reaper refuse a box whose live labels do not match.
- `exec`, `put` and `get` refuse a paused box: `resume` first.
- An `exec` longer than 30 min reconnects to its command. Past about 1 MiB of output it can repeat some, and says so.
- A pause ends Phron's timeout: allbox's reaper deletes the box at its TTL (`allbox reap` after a reboot).
