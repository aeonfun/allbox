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
| `work_disk` | `""` | `local` = `/work` on the size's local NVMe Direct disk, OS disk managed; see below |
| `ready_wait_s` | 420 | how long create waits for SSH and cloud-init |
| `pack_wait_s` | 3600 | how long a snapshot may take to tar `/work` onto the OS disk (`work_disk` local) |
| `snapshot_wait_s` | 3600 | how long a snapshot's image may take (the wait form, and the one-call save) |
| `snapshot_storage` | `Premium_LRS` | storage of a snapshot's gallery image version |
| `snapshot_replication` | `Shallow` | `Shallow` (no copy, fastest to make) or `Full` |
| `live_check_s` | 300 | exec/put/get read the group (az) at most once per this many seconds per box; 0 = every op |
| `az` | `az` | path to the az CLI |
| `ip_urls` | ipify, AWS, ifconfig.me | where to read this machine's public IPv4 |
| `os` | `linux` | `windows` = Windows Server boxes (see Windows boxes below) |
| `win_usd_vcpu_h` | 0.046 | Windows license added to a size's price, per vCPU hour (`os` windows) |
| `git_url`, `git_sha256` | Git for Windows 2.56.1.2 | the Git installer a Windows box gets its bash, tar and coreutils from; set both |
| `win_setup_s` | 1800 | how long the Windows setup (az run-command) may take |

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
- exec/put/get make no az call while the box's live check is fresh: the group's tags and state are read
  (`az group show`, about 0.7 s, more than the ssh call itself) at create, then at most once every
  `options.live_check_s` seconds (default 300; 0 = before every op, as before), and at once when ssh cannot
  reach the box. That check refuses a group no longer tagged as ours, fails with kind `gone` for a deleted
  one, moves the SSH rule when your IP moved, and starts a stopped VM; the op runs once more only when the
  VM was started or the rule moved. The cache is the box's own record (ip, time of the last check) next to
  its key, made by this install at create; with the per-box key and pinned host key, a cached op only
  reaches that VM, and the core still refuses a box not in this install's ledger before any call.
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

Fast disk (`work_disk = "local"` or `os_disk = "ephemeral"`):

Both need a size with a local NVMe disk: entries with `local_gib` (its size in GiB). With no `sizes` option the
built-in `LOCAL_SIZES` table is used (the D, E and F `ads_v7` families, eastus list prices, about 25% dearer
than the `as_v7` sizes). The disk asked must fit `local_gib`, else the next bigger size is picked.

- `work_disk = "local"` (fastest): `/work` is the size's NVMe Direct disk (ext4, noatime; several are striped
  with mdadm), formatted at create. The OS disk stays a managed disk (`storage`; `Premium_LRS` is a good pair).
  The disk is wiped by a deallocate (auto-shutdown at the TTL, or by hand), so such a box is not started again:
  the next exec, put or get fails with kind `gone` and the caller makes a fresh box, instead of running on in an
  empty `/work`. A VM Azure moves to another host (service healing, redeploy) comes back with a blank disk
  that is not mounted: every exec, put and get first checks, in the same ssh call, that `/work` is still a
  mount (`mountpoint -q /work`, about 1 ms on the box, no extra round trip), and fails with kind `gone` when
  it is not, so nothing runs in a bare `/work` folder on the OS disk. A reboot or a stop that keeps the VM
  allocated keeps the disk. Files outside `/work` (home, `/tmp`, apt) are on the OS disk.
- `os_disk = "ephemeral"`: the OS disk itself is made on the local NVMe (`--ephemeral-os-disk
  --ephemeral-os-disk-placement NvmeDisk`, ReadOnly caching), so everything is on it, at lower speed than the
  NVMe Direct disk (the local disk is used up by the OS disk, so no `work_disk` with it). Such a VM cannot be
  deallocated, so it gets **no** auto-shutdown: deletion at the TTL by the reaper (or an Azure-side cleaner,
  option `cleaner`) is its only end. Azure host maintenance that moves the VM loses the disk.

Snapshots (`allbox snapshot BOX`, `allbox create --from SNAPSHOT`):

- Only boxes with a managed OS disk (`os_disk` managed, the default; `work_disk` local is fine), x64 only. An
  ephemeral OS disk cannot be captured: refused with kind `unsupported`.
- The save: when `/work` is a mount (`work_disk` local, so not on the OS disk) it is first tarred onto the OS
  disk (`/var/lib/allbox/work.tar`, zstd -1; refused when the OS disk has under a third of `/work`'s size free:
  ask a bigger `disk_gib`), then `sync`; an incremental snapshot of the OS disk is taken (crash consistent, the box
  keeps running) and the tar removed from the box; the snapshot then becomes a gallery image version (Azure
  Compute Gallery, one per snapshot). A plain managed image is not enough: the v7 sizes boot from NVMe only and
  refuse an image that does not say its OS can (gallery feature `DiskControllerTypes=SCSI,NVMe`); a Trusted
  Launch box's image is marked `TrustedLaunchSupported` and its boxes made Trusted Launch too.
- `snapshot --no-wait` answers right after the disk snapshot (the box can be deleted from then on) with the
  image still being made (`snapshots` shows `saving`, then `active`); `--wait` (default) answers once it is made.
- The snapshot id is its own resource group, `allbox-snap-<install8>-<folder8>-<time hex>-<tail>`, tagged
  `allbox=1` and `allbox-kind=snapshot` (and `allbox-state=ready` once its image is made), holding the disk
  snapshot, the gallery, its image and version. `ls` never shows it as a box, box ops refuse it, `snapshots`
  lists it, `snapshot-rm` deletes the group (guarded like boxes). It has no expiry tag: an Azure-side cleaner
  that matches expired box groups never deletes it.
- create `--from`: the image, in the snapshot's region only, disk at least the snapshotted one. cloud-init sees
  a new instance and provisions again (new host keys, the new box's own SSH key); the ready step then makes that
  key the only one in `authorized_keys` (the snapshotted box's key no longer works) and unpacks the tar back
  into `/work`. Apt packages, home and caches outside `/work` come with the OS disk. A snapshot of a box whose
  `/work` was a plain folder (no `work_disk`), restored with `work_disk = "local"`: the folder is moved aside
  before the NVMe disk is mounted at `/work`, then copied onto it, so its files are not hidden by the mount.

Measured 2026-12-15 on 4 vCPU boxes (eastus, `D4as_v7`/`D4als_v7` on StandardSSD_LRS vs `D4ads_v7`):

| test | StandardSSD OS | Premium OS | ephemeral OS | NVMe `/work` |
|---|---|---|---|---|
| write 1 GB + fsync | 19.6 s | 7.0 s | 5.7 s | 3.9 s |
| 4k random write, queue depth 1 | n/a | 512 IOPS | 10.8k IOPS | 50.6k IOPS |
| 4k write + fsync each | n/a | 161 /s | 5.4k /s | 11.2k /s |
| 4k random read, queue depth 32 | n/a | 20.5k IOPS | 17.7k IOPS | 102k IOPS |
| apt install clang llvm lld protoc cmake ... | 61.9 s | 37.0 s | 28.3 s | (OS disk) |

The first read of any file that came with the image is slow on every kind (the disk fills from the image in
the background: reading all of `/usr` once took 43-72 s, then 6 s): put build trees in `/work`.

Gotchas:

- A new subscription has a small regional core quota (often 10 or 20 vCPU per family); big sizes fail with
  kind `quota` until you raise it in the portal.
- Create takes about 2 to 4 minutes (group, NSG, VM, cloud-init).
- Prices in the size table are eastus pay-as-you-go Linux list prices (retail prices API, checked
  2026-12-09), an estimate only. The cost cap uses the per vCPU and per GB rates in `CAPS.price`; create
  also answers the chosen size's own rate as `rate_usd_h`.
- `az vm create` in a new VNet can make Azure create `NetworkWatcherRG` / `NetworkWatcher_<region>` in
  the subscription (Azure's own, free). allbox did not ask for it and never deletes it.

## Windows boxes (`os = "windows"`)

Windows Server 2025 Datacenter Azure Edition, x64 only (`image` replaces it). Checked live 2026-12-18.

- The VM is made with a random admin password (kept only in the box's key folder, mode 600; RDP is never
  opened) and a computer name of `ab-<10 hex>` (Windows allows 15 characters).
- One `az vm run-command` (PowerShell, as SYSTEM) then sets the box up: OpenSSH server on, Git for Windows
  installed (its sha256 checked in the box) with Git Bash as the ssh login shell, the box key in
  `administrators_authorized_keys`, `C:\work` mounted at `/work`, Defender kept off `C:\work` and
  `C:\Users`, automatic updates off (no reboot mid-run). Create fails, and the group is deleted, unless the
  script ends with its ready mark.
- From then on exec, put and get are the same ssh, bash and tar calls as on Linux: `bash -lc`, `timeout`
  (exit 124), tar.gz put/get, `/work` as the working folder. Windows programs run from bash
  (`powershell -NoProfile -Command ...`, `./app.exe`). Git Bash turns `/x` arguments into paths: write
  `cmd //c ver`, not `cmd /c ver`, or set `MSYS_NO_PATHCONV=1`.
- Network `none`: setup needs the internet (the OpenSSH feature, the Git installer), so the deny rules are
  added right after setup, before create returns: nothing of yours is on the box before they are in place.
- Disk at least 128 GB (the image's own disk is 127 GB). Prices add `win_usd_vcpu_h` per vCPU (the license).
- A box takes about 5 minutes to make (VM 1-2 min, setup about 3 min).
- Not with `os_disk` ephemeral, `work_disk` local, snapshots or `from` (refused before any call). No Docker.

