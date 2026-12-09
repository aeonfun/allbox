---
name: allbox-azure
description: "Azure VMs through allbox with your az login: big boxes up to 64 vCPU / 512 GB, x64 or arm64, long SSH runs over 24 h, network none or open. Use for over 32 vCPU in one box or multi-day jobs. Setup, quotas, prices, gotchas."
---

# allbox on Azure

allbox makes plain Azure Linux VMs (Ubuntu 24.04) in one resource group of its own, tags every resource it
makes, and reaches them over SSH from this machine's IP only. It uses your `az` login, no API key. See the
`allbox` skill for the shared commands and safety rules.

## Good for

- Over 32 vCPU in one box (up to 64 vCPU, 256 GB on D-series, 512 GB on E-series), any disk size.
- Runs over 24 h with SSH (no provider lifetime).
- arm64 sizes (about 20% cheaper than x64 for the same cores); `--network none` (outbound deny, enforced).

Not for: fast starts (1 to 3 min), small throwaway jobs (e2b), up to 32 vCPU on price (nirvana is cheaper).

## Setup

1. An Azure subscription with credit or billing.
2. Install the Azure CLI and log in: `az login` (optional `AZURE_SUBSCRIPTION_ID` to pick a subscription).
3. `ssh` and `ssh-keygen` on PATH.
4. `allbox doctor`.

## Commands

```sh
allbox route --cpu 48 --mem 192                          # azure is the pick above 32 vCPU
allbox create -p azure --cpu 64 --mem 256 --ttl 240 --name big1 --dry-run   # price and size first
allbox create -p azure --cpu 16 --mem 64 --arch arm64 --ttl 120 --name arm1
allbox exec big1 -- 'nproc && free -g'
allbox rm big1                                            # deletes the VM and every resource made with it
```

## Limits and prices (as of 2026-12-09, Azure pay-as-you-go retail list prices, East US)

- allbox estimates with about $0.035 per vCPU hour + $0.0026 per GB hour; real price depends on size and region.
  Examples: D16ps_v6 (16 vCPU arm64, 64 GB) about $0.60/h; D64as_v7 (64 vCPU) about $2.91/h; E64as_v7
  (64 vCPU / 512 GB) about $3.81/h. A 64 vCPU box for 4 h is over the default $5 cap: raise `--max-usd` on purpose.
- Cores quota is per region and per size family; new subscriptions often have low quotas (spot even lower).
  Raise it in the portal (Quotas > Compute) or with `az quota update`.
- No provider lifetime: allbox's reaper deletes at the TTL.

## Gotchas

- A new subscription may need the `Microsoft.Compute`, `Microsoft.Network` and `Microsoft.Storage` providers
  registered before the first VM (`az provider register -n Microsoft.Compute`, and so on).
- Many regions refuse new VMs of some sizes for some subscriptions ("not accepting new customers", capacity);
  try another region or size.
- A stopped (deallocated) VM still bills its disk: `rm` it when done.
- `az vm list-skus` is very slow (minutes); prefer the REST SKU API or the retail price API for sizes.
- If this machine's public IP changes, SSH to the VM is blocked until the rule is updated.
- Never `az group delete` a group allbox did not make.
