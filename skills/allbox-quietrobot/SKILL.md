---
name: allbox-quietrobot
description: "Quiet Robot Sandboxes through allbox: microVMs with an enforced network (none, package, open) that can change on a running box, no 24 h cap on paid accounts. Use for untrusted code that needs its network cut or limited. Setup, sizes, prices, gotchas."
---

# allbox on Quiet Robot

A Quiet Robot box is a Linux microVM (Debian 12, x86_64, user `sandbox` with passwordless sudo). Its network
rules are applied outside the box, so root in it cannot lift them. See the `allbox` skill for the shared commands and
safety rules.

## Good for

- Untrusted code: install with `package`, then cut the network with `allbox net BOX none` before you run it.
- Runs over 24 h on a paid account.
- A preview URL that is private unless you ask for a public one.

Not for: pause or snapshots through allbox, arm64, GPUs, more than 8 vCPU / 16 GiB, registry images.

## Setup

1. Account at https://quietrobot.ai, API key in the dashboard (API keys, starts with `qr_live_`).
2. `export QR_API_KEY=qr_live_...`
3. `pip install 'allbox[quietrobot]'`.
4. `allbox doctor`.

## Commands

```sh
allbox create -p quietrobot --cpu 2 --mem 4 --ttl 30 --network package --name t1
allbox put t1 ./repo /work/repo
allbox exec t1 -- 'cd /work/repo && npm ci'
allbox net t1 none                                 # connections already open stop too
allbox exec t1 -- 'cd /work/repo && npm test'
allbox rm t1
```

`--image docker` gives a box with Docker running; `--image NAME` is a template name, not a registry image.

## Limits and prices (as of 2026-12-29, from https://quietrobot.ai/docs/sandboxes/plans-and-limits)

- Sizes (vCPU/GiB): 1/2, 2/4, 4/8, 8/16. An ask in between is rounded up. Disk 8, 16 or 32 GB.
- $0.025 per vCPU hour + $0.01 per GiB hour: 1/2 = $0.045/h, 2/4 = $0.09/h, 8/16 = $0.36/h.
- Dedicated CPUs: `[providers.quietrobot] options = { cpu_class = "performance" }`, $0.05 per vCPU hour + $0.0145 per
  GiB hour, and 1/4, 2/8 and 4/16 as well.
- Free account: $1 of usage once, 1 box at a time, 1 h per box, 2 h a day, no `open` network.

## Gotchas

- On a Free account name the network: `--network package` or `none`. The default, `open`, is refused (kind `quota`).
- A Free box pauses after 15 idle minutes. The next exec wakes it; allbox still deletes it at its TTL.
- `--disk` over 8 makes the start several seconds slower.
- `allbox url` hides the token of a private URL: add `--show-token` to get one that opens.
- Exec fails with "an approval rule ... holds the command" when the account makes that command wait for a person.
