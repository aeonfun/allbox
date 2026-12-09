---
name: allbox-e2b
description: "E2B sandboxes (Firecracker microVMs) through allbox: the default small throwaway box, up to 8 vCPU / 8 GiB, under 24 h, starts in about a second, enforced network modes, pause/resume, public URL per port. Setup, limits, prices and gotchas."
---

# allbox on E2B

E2B runs small Linux microVMs that start in about a second, built from a **template** (default `base`).
A box runs until its timeout, then is killed (or paused). First pick in the allbox routing order for
small, short jobs. See the `allbox` skill for the commands and safety rules every provider shares.

## Good for

- Small throwaway boxes: tests, scripts, untrusted code, agent tool runs (up to 8 vCPU / 8 GiB).
- Network locked down for real: `--network none` or `package` (allow list) are enforced.
- A public URL per port, pause/resume with memory, snapshots.

Not for: Docker in Docker or GPUs (daytona), arm64 (depot), over 8 vCPU (luxor, nirvana, azure), over 24 h.

## Setup

1. Account at https://e2b.dev, API key in the dashboard (Keys).
2. `export E2B_API_KEY=e2b_...`
3. `pip install 'allbox[e2b]'` (the `e2b` Python SDK). Optional CLI: `npm i -g @e2b/cli` or `brew install e2b`.
4. `allbox doctor` shows e2b as ok.

## Commands

```sh
allbox create -p e2b --cpu 2 --mem 2 --ttl 30 --network none --name t1
allbox create -p e2b --ttl 20 --network package --host api.example.com   # registries + that host only
allbox create -p e2b --image code-interpreter-v1 --ttl 30                 # --image = template name
allbox exec t1 -- 'python3 -V && whoami'
allbox extend t1 45          # E2B set_timeout: 45 min from now (24 h max from create)
allbox rm t1
```

Config options (`[providers.e2b] options = {...}`): `template` (default template), `templates` (a list of
`{name, cpu, mem_gib, disk_gib}` sized templates to pick the smallest that fits).

## Limits and prices (as of 2026-12-09, from e2b.dev/pricing and the docs)

| plan | base | max box | max run | boxes at once | create rate |
|---|---|---|---|---|---|
| Hobby | $0/month, $100 one-time credit | 8 vCPU / 8 GiB / 10 GiB disk | 1 h | 10 | 1/s |
| Pro | $150/month | 8 vCPU / 8 GiB / 20 GiB disk (more via support) | 24 h | 100 (add-ons to 1,100) | 5/s |

Usage, per second while running: $0.000014 per vCPU + $0.0000045 per GiB RAM, disk free
(about $0.05 per vCPU hour + $0.016 per GiB hour). The default `base` box (2 vCPU / 512 MiB) is about
$0.11/h; 8 vCPU / 8 GiB about $0.53/h. On Hobby, lower the max life in config: a TTL over 1 h fails there.

## Gotchas

- **CPU and RAM come from the template, not the create call.** `base` is 2 vCPU / 512 MiB, small for builds
  (npm installs and scans get OOM-killed). Use a bigger template: build a sized copy once with the E2B CLI or
  SDK (`Template.build(..., cpu_count=, memory_mb=)`) and list it in `options.templates`.
- A box that runs out of memory can stop answering exec ("channel closed") while the API still says running:
  remove it and create a bigger one.
- Inside: user `user`, home `/home/user`, passwordless sudo. Base image is Debian with Python 3.
- The region is fixed per E2B project, not per box.
- Paused boxes keep files and memory until killed or their paused retention ends: `rm` them too.
- Public URLs (`https://<port>-<id>.e2b.app`) are open to anyone who has the link.
- Never `e2b sandbox kill --all` without a metadata filter: it kills every box in the team. Use `allbox rm`.
