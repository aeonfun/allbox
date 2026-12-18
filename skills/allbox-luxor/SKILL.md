---
name: allbox-luxor
description: "Luxor Agent Cloud sandboxes through allbox: Ubuntu VMs, 1 to 32 vCPU, up to 128 GiB, start in 1 to 2 s, many boxes at once, pause/resume that keeps memory, snapshots, preview URLs. Use for 8 to 32 vCPU boxes. Setup, limits, prices, gotchas."
---

# allbox on Luxor

A Luxor sandbox ("session") is a full Ubuntu 24.04 VM (x86_64, systemd) that starts in 1 to 2 s, runs as user
`tenki` (passwordless sudo, home `/home/tenki`), and can pause with its memory and processes kept. You pick
CPU, RAM and disk per box. Luxor Agent Cloud was called Tenki; the SDK is `luxor-ai`. See the `allbox` skill
for the shared commands and safety rules.

## Good for

- 8 to 32 vCPU / up to 128 GiB boxes, sized freely per box.
- Many boxes at once; pause/resume with memory (about 1 s each); snapshots and restore.
- `--network none` (enforced); `package` with the `egress_allowlist` option (allow lists are on in every workspace).

Not for: GPUs, Docker without setup, Windows/macOS, nested virtualization, over 32 vCPU (azure).

## Setup

1. Account at https://luxor.ai, API key in the workspace settings (starts with `lx_`).
2. `export LUXOR_API_KEY=lx_...`
3. `pip install 'allbox[luxor]'` (the `luxor-ai` SDK). Optional CLI: `luxor` (see the Luxor docs).
4. `allbox doctor`.

## Commands

```sh
allbox create -p luxor --cpu 16 --mem 64 --disk 50 --ttl 90 --name big1
allbox create -p luxor --cpu 2 --mem 4 --ttl 30 --network none
allbox exec big1 -- 'nproc && free -g'
allbox extend big1 60          # new end = now + 60 min
allbox rm big1
```

Config option: `[providers.luxor] options = { egress_allowlist = true }` adds `package` mode. Egress allow lists
are on in every workspace (Luxor support can only turn them off for one).

## Limits and prices (as of 2026-12-09, from the Luxor pricing docs, offline copy of 2026-11-24)

- Per second while running: $0.000014 per vCPU + $0.0000045 per GiB RAM + $0.00000003 per GiB disk past 5 GiB
  (same CPU/RAM rate as E2B and Daytona). 2 vCPU / 4 GiB = $0.17/h, 16 vCPU / 64 GiB / 100 GB = $1.85/h,
  32 vCPU / 128 GiB = $3.69/h. Paused boxes and snapshots bill as storage, $0.20 per GiB month.
- Plans: free tier with $100 credit once a payment method is added; Team $200/month (yearly) with $100/month usage.
- Per box: 1 to 32 vCPU, 512 MB to 128 GiB RAM, root disk 5 to 100 GB. Concurrent sessions are a workspace limit.

## Gotchas

- **At max duration Luxor PAUSES the box, it does not delete it**; the paused state is dropped later. allbox
  still deletes at the TTL, but `rm` boxes you are done with.
- The 5 GB default disk has only about 2 GB free: pass `--disk 20` or more for repos and installs.
- No Docker in the base image: `sudo apt-get install -y docker.io && sudo systemctl start docker`.
- Box metadata keys that look like secrets (for example "token") are rejected.
- The file API is rooted in `/home/tenki`; paths outside need a sudo move inside the box.
- Prebuilt images have a minimum size (often 2 vCPU / 4 GiB); smaller asks are refused.
- Preview URLs are public with no auth.
- Never use the CLI's bulk terminate forms (`--tags`, `--paused`): use `allbox rm`.
