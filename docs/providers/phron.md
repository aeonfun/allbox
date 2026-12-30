# phron

[Phron Sandboxes](https://phron.net/products/sandboxes/) in two classes: **standard sandboxes** (the default) and
**VM sandboxes** (a virtual machine with its own Linux kernel, Docker, systemd and a desktop). Locations are in
Europe. No GPU.

Key: `PHRON_API_KEY`, or config `providers.phron.key`. No other tools needed (stdlib HTTP).

```sh
allbox create -p phron --cpu 2 --mem 4 --ttl 30                     # standard sandbox
allbox create -p phron --cpu 2 --mem 4 --image computer --ttl 30    # VM sandbox
allbox create -p phron --image base@hel1 --ttl 30                   # Helsinki instead of Falkenstein
```

Options (`[providers.phron] options = {...}`):

| option | default | meaning |
|---|---|---|
| `template` | `base` | template of a create with no `--image` |
| `prebuilt` | none | map of `prebuilt` names to templates |
| `paused_retention_s` | `86400` | Phron deletes a paused box after this long (min 1 h; 0 = Phron's own default) |
| `user` | the box's `user` account | user for exec and files |
| `domain` | `phronsandbox.com` | sandbox domain; boxes are at `49983-<id>.<domain>` |
| `api_url` | `https://api.<domain>` | API base |

How it works:

- The control plane is Phron's [E2B-compatible API](https://phron.net/docs/sandboxes/e2b/), called directly.
  The E2B libraries work with Phron too, but allbox's `e2b` provider takes sizes from E2B templates and has no
  domain option, so use this provider.
- Sizes are 1, 2, 4, 8 or 16 vCPU with 2, 3 or 4 GiB per vCPU (VM sandboxes stop at 8); an ask is rounded up to
  the first that fits.
  `--disk` above the default is sent with the create (a standard sandbox: up to 40 GiB per vCPU, 320 GiB).
  The default is 4 GiB for a standard sandbox and 10 GiB per vCPU for a VM sandbox.
- Phron deletes a box when its TTL passes. exec, put and get do not move that time.
- Phron ends one request to a box after 30 minutes, not the command in it: exec connects to the command again and
  goes on. Past about 1 MiB of output the reconnect can repeat some of it, and exec says so on stderr.
- Labels are stored as the box's metadata (16 KiB at most, allbox's own included): `list` filters on them, and
  `rm`, `extend` and the reaper check them on the live box.
- `pause` keeps memory, processes and files. It also ends Phron's timeout: allbox's reaper deletes a paused box
  at its TTL (`allbox reap` is the backstop), and Phron after `paused_retention_s` at the latest.
- A request to a paused box's address wakes it, so exec, put and get refuse a paused box: `resume` it first.
  A box woken that way from outside allbox has no Phron timeout until `resume`: only allbox's reaper ends it.
- put/get move a tar.gz through the box's file API, in parts of 64 MiB.
- Network: only `open`. No snapshots, and no `url` op: ports are private and need the box's token.
- Price (https://phron.net/pricing/sandboxes/, USD, checked 2026-12-30), per second. standard sandbox: $0.001 per
  vCPU hour, $0.00095 per GiB hour of memory, $0.000096 per GiB hour of disk. VM sandboxes have their own vCPU and memory rates, with
  10 GiB of disk per vCPU included (https://phron.net/pricing/devbox/). **allbox estimates every box at the standard
  rate, so estimates and the cost cap are too low for VM sandboxes.**
