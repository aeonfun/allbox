# azure

Azure VMs: big boxes (up to 64 vCPU / 512 GB) and long SSH runs, on your own `az` login.

Auth: `az login` (auth `cli`; allbox handles no key). Needs `az`, `ssh` and `ssh-keygen`.
Subscription: config `options.subscription`, else env `AZURE_SUBSCRIPTION_ID`, else az's current one.

Options (`[providers.azure] options = {...}`):

| option | default | meaning |
|---|---|---|
| `subscription` | az's current | subscription id or name |
| `regions` | `["eastus"]` | regions tried in order; one that refuses the size (capacity, SKU, quota) is cleaned up and the next tried |
| `sizes` | built-in table | list of `{name, cpu, mem_gib, arch, usd_h}`; replaces the table |
| `image` | Ubuntu 24.04 LTS (x64 or arm64) | image URN (`--image` wins) |
| `storage` | `StandardSSD_LRS` | OS disk SKU |
| `ready_wait_s` | 420 | how long create waits for SSH and cloud-init |
| `az` | `az` | path to the az CLI |
| `ip_urls` | ipify, AWS, ifconfig.me | where to read this machine's public IPv4 |

How it works:

- One resource group per box, named `allbox-<10 hex>` (that is the box id). It holds the VM, disk, NIC,
  public IP and NSG. The group and the VM carry the box labels as tags (`allbox=1`, `allbox-owner`,
  `allbox-ref`, your labels).
- Only groups named `allbox-*` **and** tagged `allbox=1` are ever changed or deleted. Any other group is
  refused before anything is sent, so the rest of the subscription is never touched.
- destroy deletes the whole group (`az group delete --no-wait`). A group Azure is still deleting counts as
  gone. Deletion takes a few minutes in the background.
- Size: the cheapest table entry with at least the asked vCPU and memory for the arch (smallest x64 is 1 vCPU /
  2 GB, the v7 AMD families). Disk: at least 32 GB (the Ubuntu image's own disk is 30 GB).
- Network `none`: the NSG is made with its rules **before** the VM, so the box never boots with a way out.
  It denies all outbound to the `Internet` service tag and to `AzurePlatformDNS` (Azure's resolver would
  recurse to the internet). Root in the box cannot change an NSG and the VM has no Azure identity.
  `open` = default outbound. `package` is not offered: an NSG matches IP ranges, not host names.
- Inbound: SSH (22) only from this machine's public IPv4. When your IP moves, the next exec/put/get moves
  the rule.
- Life: an Azure auto-shutdown (deallocate) at create + TTL, as a daily UTC time (so at most 24 h ahead),
  stops compute billing even when this machine is off. Deletion at the TTL is the allbox reaper (or
  `allbox reap`). `extend` moves the shutdown time.
- A per-box SSH key and the box IP live under `STATE/providers/azure/keys/<group>/`, removed at destroy.
- `ls --all` also shows every other VM the login can see as `group/vm`, read only.

Gotchas:

- A new subscription has a small regional core quota (often 10 or 20 vCPU per family); big sizes fail with
  kind `quota` until you raise it in the portal.
- Create takes about 2 to 4 minutes (group, NSG, VM, cloud-init).
- Prices in the size table are eastus pay-as-you-go list prices, an estimate only; the cost cap uses
  the per vCPU and per GB rates in `CAPS.price`.
