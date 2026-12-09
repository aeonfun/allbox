---
name: allbox-dedalus
description: "Dedalus Machines through allbox: Linux microVMs whose disk survives sleep and wake, root and Docker, no 24 h cap, sleep on idle, live resize. Use for a box that keeps its disk across sessions. Setup, plan limits, prices, gotchas."
---

# allbox on Dedalus

A Dedalus Machine is a Linux VM (Ubuntu 24.04, x86_64, runs as `root`) whose root disk survives sleep and wake.
It starts in about 2 s, sleeps after an idle window and wakes on the next exec. Sleep keeps the disk but drops
RAM and processes. See the `allbox` skill for the shared commands and safety rules.

## Good for

- A box whose disk outlives a session: caches, checkouts, long-lived dev boxes.
- No 24 h cap; compute bills only while awake.
- Root and Docker.

Not for: network control (only `open`), snapshots, preview URLs, big boxes (16 vCPU max on Pro).

## Setup

1. Account at https://dedaluslabs.ai, API key in the dashboard (starts with `dsk_`).
2. `export DEDALUS_API_KEY=dsk_...`
3. No SDK needed (`pip install allbox`).
4. `allbox doctor`.

## Commands

```sh
allbox route --persistent                         # dedalus is the pick for a disk that survives sleep
allbox create -p dedalus --cpu 2 --mem 4 --ttl 240 --name dev1
allbox exec dev1 -- 'df -h / && docker --version'
allbox rm dev1
```

Long-lived box, only when the user asks for one: `allbox create -p dedalus --ttl 0 --keep` (bills storage
until `allbox rm`; compute only while awake).

## Limits and prices (as of 2026-12-09, from the Dedalus pricing docs, offline copy of 2026-12-01)

- Per second while awake: $0.0000126 per vCPU + $0.00000405 per GiB RAM ($0.045 per vCPU hour, $0.015 per
  GiB hour). 1 vCPU / 2 GiB = $0.075/h, 4 vCPU / 16 GiB = $0.41/h. Asleep = storage only.
- Plans: Hobby $0 ($20 one-time credit): 4 vCPU / 16 GiB / 10 GiB storage, 5 machines, 50 compute hours a
  month. Pro $20/month ($20 usage included): 16 vCPU / 64 GiB / 20 GiB, 20 machines.
- Storage past the plan allowance: $0.0001 per GiB hour, also while asleep. Asleep machines count toward the machine limit.
- On Hobby, lower `[providers.dedalus] max = { cpu = 4, mem_gib = 16 }`.

## Gotchas

- No name, tags or metadata on machines: the allbox ledger is the only owner record. Do not delete machines
  from the dashboard that allbox still lists.
- No provider lifetime: allbox's reaper deletes at the TTL; `allbox reap` is the backstop after a sleep or reboot.
- A fresh machine can report running before the guest is usable; allbox waits for a real exec.
- Exec output streams keep only about 16 KiB live and 64 KiB in the output call: write big output to a file and `allbox get` it.
- No file API: put/get go over exec (small files) or SSH (big ones), slower than other providers.
- Sleep drops processes: restart background jobs after a wake. Check files after a wake on critical runs.
- No nested virtualization (`/dev/kvm` missing).
