---
name: allbox-nirvana
description: "Nirvana Labs VMs through allbox: the cheapest big CPU or RAM boxes (up to 32 vCPU in allbox), full Ubuntu KVM VM with SSH and its own public IP, no provider lifetime (allbox's reaper deletes at TTL). Setup, instance types, prices, gotchas."
---

# allbox on Nirvana

A Nirvana VM is a full KVM virtual machine (Ubuntu 24.04, AMD EPYC, x86_64, user `ubuntu` with passwordless
sudo) with its own static public IP in a VPC you own. allbox reaches it over SSH with a per-VM key. It is the
first pick for big CPU or RAM boxes on price. See the `allbox` skill for the shared rules.

## Good for

- Big CPU or RAM per hour at the lowest list price (16 vCPU / 32 GB about $0.40/h).
- Long runs: no provider max life (allbox's TTL reaper ends the box).
- A normal VM with root, SSH and a public IP.

Not for: locked-down egress (only `open`), snapshots, pause, fast starts (2 to 4 min), GPUs.

## Setup

1. Account at https://nirvanalabs.io, an org API key in the dashboard.
2. `export NIRVANA_API_KEY=...`
3. `ssh`, `scp` and `ssh-keygen` on PATH. No SDK needed (plain REST).
4. `allbox doctor`.

## Commands

```sh
allbox create -p nirvana --cpu 16 --mem 32 --ttl 120 --name n1     # picks the instance type that fits
allbox exec n1 -- 'nproc && free -g'
allbox extend n1 60
allbox rm n1
```

## Limits and prices (as of 2026-12-09, from the Nirvana cost quote API and docs)

- Per hour: $0.016 per vCPU + $0.004 per GB RAM + $0.004 per public IP + about $0.00013 per GB disk.
  `n1-highcpu-2` = about $0.06/h; `n1-highcpu-16` = $0.40/h; `n1-standard-64` (256 GB) = $2.06/h.
- Instance types, no free sizing: `n1-highcpu-N` (2 GB per vCPU), `n1-standard-N` (4 GB), `n1-highmem-N`
  (8 GB). allbox caps boxes at 128 vCPU / 512 GB (the biggest types on sale, 2026-12-16); create takes only a type on sale now.
- Org quotas per region (vCPU, RAM, public IPs, VPCs) are shared by all your VMs; new orgs start small.

## Gotchas

- **No lifetime on Nirvana's side: a VM bills until deleted.** allbox spawns a detached reaper that deletes
  at the TTL; if this machine slept or rebooted, run `allbox ls` / `allbox reap` to catch expired boxes.
- Create takes 1.5 to 4 min (VM ready, then SSH). The first create also makes a VPC, which can take 1 to 10 min; it is deleted with the last VM unless option `keep_vpc` is set.
- Inbound is SSH from this machine's IP only. Outbound is open except SMTP and a few abuse ports.
- Resizing a VM reboots it about 30 s later (processes are lost).
- One region may be the only one that works or has a size on sale: set option `regions` (e.g. `["us-sva-2", "us-wdc-1"]`) and create tries the next one when no type fits or the region has no room.
