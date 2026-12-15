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
| `storage` | `StandardSSD_LRS` | OS disk SKU (`os_disk` managed) |
| `os_disk` | `managed` | `ephemeral` = the OS disk (and `/work`) on the size's local NVMe; see below |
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
- Life: deletion at the TTL is the allbox reaper (or `allbox reap`). A TTL up to 24 h also sets an Azure
  auto-shutdown (deallocate) at the TTL, which stops compute billing even when this machine is off (disk
  and public IP still bill until the group is deleted). Azure's schedule is a daily UTC time, so a TTL over
  24 h or a kept box gets **no** auto-shutdown (it would deallocate the box every day mid-run): the reaper
  is then the only end. `extend` sets the new time, or turns the schedule off for a longer window.
- exec/put/get that cannot reach a box check its power state: a deallocated or stopped VM is started
  (`az vm start`, about 1 to 2 minutes) and the call runs once more; a start that fails says so.
- A failed create deletes its group, tried 3 times. If that still fails, the error carries the group name
  (`box_id`), so the ledger keeps it and `allbox rm` / `allbox reap` delete it. The same goes for the
  group of a region that refused the size: create then stops instead of trying the next region.
- When `az vm create` fails with only the generic "At least one resource deployment operation failed",
  create reads the failed deployment operations in the group (their `statusMessage` error codes, such as
  `QuotaExceeded` or `SkuNotAvailable`) before deleting it, and decides from those whether the region
  refused; the codes are added to the error. If they cannot be read, the generic text counts as a region
  refusal, so the next region is tried.
- exec env (`--env`) goes over ssh's stdin as `export` lines and is read by the remote shell: it is never
  in the remote command line or the guest's process list. get streams the archive to a local file, so
  any size works.
- SSH trusts the box's host key on first use (`StrictHostKeyChecking=accept-new`, a per-box known_hosts
  file dropped at destroy): a man in the middle on the very first connection after create is not caught.
- A per-box SSH key and the box IP live under `STATE/providers/azure/keys/<group>/`, removed at destroy.
- `ls --all` also shows every other VM the login can see as `group/vm`, read only.

Fast disk (`os_disk = "ephemeral"`):

- The OS disk is made on the size's local NVMe (`--ephemeral-os-disk --ephemeral-os-disk-placement NvmeDisk`,
  ReadOnly caching), so everything, `/work` included, is on local flash. Measured 2026-12-15 on 4 vCPU
  boxes: see the PR that added it (writing 1 GB with fsync, many small files, apt installs).
- Only sizes with a local disk fit: entries with `local_gib` (the NVMe size in GiB). With no `sizes` option
  the built-in `LOCAL_SIZES` table is used (the D, E and F `ads_v7` families, eastus list prices, a bit
  dearer than the `as_v7` sizes). The disk asked must fit `local_gib`, else the next bigger size is picked.
- Such a VM cannot be deallocated, so it gets **no** auto-shutdown: deletion at the TTL by the reaper (or an
  Azure-side cleaner, option `cleaner`) is its only end. Its disk is lost if the VM is stopped or moved by
  Azure (host maintenance can redeploy it): fine for throwaway build boxes, not for a box that must keep data.

Gotchas:

- A new subscription has a small regional core quota (often 10 or 20 vCPU per family); big sizes fail with
  kind `quota` until you raise it in the portal.
- Create takes about 2 to 4 minutes (group, NSG, VM, cloud-init).
- Prices in the size table are eastus pay-as-you-go Linux list prices (retail prices API, checked
  2026-12-09), an estimate only. The cost cap uses the per vCPU and per GB rates in `CAPS.price`; create
  also answers the chosen size's own rate as `rate_usd_h`.
- `az vm create` in a new VNet can make Azure create `NetworkWatcherRG` / `NetworkWatcher_<region>` in
  the subscription (Azure's own, free). allbox did not ask for it and never deletes it.
