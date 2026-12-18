"""Azure VMs (big boxes up to 64 vCPU / 512 GB, long SSH runs). See docs/providers/azure.md.

Driven through the `az` CLI on your own login (`az login`; auth "cli", no key handled here). Optional:
AZURE_SUBSCRIPTION_ID (else az's current subscription), AZURE_CONFIG_DIR (read by az itself).
Needs `az`, `ssh`, `ssh-keygen`.

- One resource group per box, named `allbox-<10 hex>` (the box id), holding the VM, disk, NIC, IP and NSG.
  The group and VM carry the box labels as tags (`allbox=1`, `allbox-owner`, `allbox-ref`, user labels).
  Only groups named `allbox-*` with tag `allbox=1` are ever changed or deleted; anything else is refused.
  destroy deletes the whole group (`az group delete --no-wait`); a group Azure is deleting counts as gone.
- network none: the NSG (made with its rules BEFORE the VM, so the box never boots with a way out) denies
  all outbound to the Internet service tag and to AzurePlatformDNS (Azure's resolver recurses to the
  internet). root in the box cannot change an NSG and the VM has no Azure identity. open = default
  outbound. package is not enforced (an NSG matches IP ranges, not host names), so it is not declared.
- Inbound: SSH (22) only from this machine's public IPv4; when that IP moves, exec/put/get move the rule.
- Size: the cheapest entry of the size table (options.sizes replaces it) that fits cpu, memory and arch.
  Regions (options.regions) are tried in order; a region that refuses the size (capacity, SKU, quota) is
  cleaned up and the next one tried. A generic "resource deployment operation failed" is decided from the
  deployment's failed operations (QuotaExceeded, SkuNotAvailable...), read before the group is deleted; when
  they cannot be read, it counts as refused. If that cleanup fails, create stops with an error carrying the
  group name (box_id), so the ledger keeps it and `allbox rm` / reap delete it.
- Life: deletion at TTL is the allbox reaper. A TTL up to 24 h also sets an Azure auto-shutdown
  (deallocate, a daily UTC time) at the TTL, which stops compute billing even when this machine is off.
  A longer TTL or a kept box gets no auto-shutdown (it would deallocate the box every day mid-run);
  extend sets it again or turns it off. exec/put/get start a box found deallocated or stopped.
- A failed create deletes its group (tried again); if that fails, the error carries the group name.
- Per box SSH key under STATE/providers/azure/keys/<group>/; the box's IP is cached beside it.
- exec/put/get skip az while the box's live check is fresh (LIVE_CHECK_S, options.live_check_s; 0 = every op):
  the group's tags and state are read (az group show, ~0.7 s) at create and then at most once per window, and
  at once when ssh cannot reach the box (that check also refuses a group no longer ours, raises "gone" for a
  deleted one, moves the SSH rule, starts a stopped VM). Only a box this install made has the record (box.json
  with its ip and the time of the last check), the host key is pinned and the key is per box, so a cached op
  can only reach the VM made here; the core refuses a box not in this install's ledger before any call.
- list reports a deallocated or stopped VM as state "stopped" with "stopped" = min(expiry, now); expiry is
  the group's `allbox-expires` tag (set at create, moved by extend).
- Options beyond sizes/regions/image/storage: `prebuilt` (name -> image ref, used for a create's "prebuilt"
  name with no image or from), `tags` (static tags on every group, e.g. what an Azure-side cleaner
  matches), `cleaner` (an Azure-side cleaner's install record, "" = STATE/providers/azure/cleaner.json if
  there, "off" = none: its role is granted on each new group alone), `config_dir` (AZURE_CONFIG_DIR for az),
  `put_never` (folders no put sends, at any depth).
- options.os_disk "ephemeral": the OS disk (so /work too) lives on the size's local NVMe (--ephemeral-os-disk,
  placement NvmeDisk): writes and fsync about 30x faster than a StandardSSD managed disk. Only sizes with a
  local disk fit (entries with `local_gib`; built-in table LOCAL_SIZES, the D/E/F ads_v7 families), and the
  disk asked must fit it. Such a VM cannot be deallocated, so it gets no auto-shutdown: the reaper (or an
  Azure-side cleaner) is its only end. "managed" (default) = as before.
- options.work_disk "local": /work is the size's local NVMe Direct disk (ext4, noatime; several are striped with
  mdadm), formatted at create. A deallocate (auto-shutdown at the TTL, or by hand) wipes it, so a box found
  deallocated is not started again: exec/put/get raise kind "gone" and the caller makes a fresh box, instead of
  running on in an empty /work. A VM Azure moved to another host (service healing, redeploy) is gone too: every
  exec/put/get first checks, in the same ssh call, that /work is still a mount (WORK_GUARD, about 1 ms on the box).
  A plain reboot or a stop that keeps the VM allocated keeps it. The OS disk stays
  managed (options.storage). Only sizes with `local_gib` fit; not with os_disk ephemeral (that disk holds the OS).
  "" (default) = /work is a folder on the OS disk.
- snapshot (managed OS disk boxes only; an ephemeral OS disk cannot be captured, refused kind unsupported; x64
  only): when /work is a mount (work_disk local) it is first tarred onto the OS disk (WORK_TAR, zstd), then
  synced; an incremental snapshot of the OS disk (crash consistent, the box keeps running) becomes a gallery
  image version (a plain managed image cannot say its OS boots from NVMe, which the v7 sizes need: feature
  DiskControllerTypes; Trusted Launch kept). All of it lives in its own group named by _boxio.snap_name
  (`allbox-snap-<install8>-<folder8>-<time>-<tail>`, the snapshot id), tagged `allbox=1` and `allbox-kind=snapshot`
  (plus `allbox-state=ready` once the image is made): list skips it as a box, list {"snapshots": true} reads it
  back, drop_snapshot deletes the group (guarded like boxes). start answers right after the disk snapshot (the
  box may go then) with ready false; the wait form waits for the image (options.snapshot_wait_s, 3600).
  options.snapshot_storage (Premium_LRS) and snapshot_replication (Shallow) shape the image version.
- create with "from": the image, in its region only, disk at least the snapshot's. cloud-init sees a new
  instance and provisions again (new host keys, the new box's own SSH key); the ready step then makes the new
  key the only one in authorized_keys and unpacks WORK_TAR back into /work. A snapshot of a box whose /work was a
  plain folder, restored with work_disk local: the folder is moved aside before the NVMe mount and copied onto it.
- options.os "windows": Windows Server boxes (WIN_IMAGE, x64 only, OS disk at least WIN_MIN_DISK). The VM is made
  with a random admin password (kept only in the box's key folder, 0600; RDP is never opened), then one az
  run-command (PowerShell, WIN_SETUP) turns on OpenSSH with Git Bash as its login shell, puts the box key in
  administrators_authorized_keys, mounts C:\\work at /work, keeps Defender off /work and turns automatic
  updates off (no reboot mid-run). From then on exec, put and get are the same ssh, bash and tar calls as on
  Linux. network none: setup needs the internet (the OpenSSH feature, the Git installer, checked against
  options.git_sha256), so the deny rules land right after setup, before create returns and before any put or
  exec can bring code in. Prices add options.win_usd_vcpu_h per vCPU (the Windows license). Not with
  os_disk ephemeral, work_disk local, snapshots or "from".
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import LABEL, keys
from ..contract import Capabilities, OutputFn, Price, Provider, ProviderError, need_mode
from ..guard import MARK_LABEL
from . import _boxio as io
from . import _remote as R

PREFIX = f"{LABEL}-"
USER = "azureuser"
IMAGES = {
    "x64": "Canonical:ubuntu-24_04-lts:server:latest",
    "arm64": "Canonical:ubuntu-24_04-lts:server-arm64:latest",
}
MIN_DISK = 32  # the Ubuntu image's own disk is 30 GiB
OSES = ("linux", "windows")
# options.os "windows": Windows Server 2025 Azure Edition (Gen2; OpenSSH server ships in the image, NVMe ready)
WIN_IMAGE = "MicrosoftWindowsServer:WindowsServer:2025-datacenter-azure-edition:latest"
WIN_MIN_DISK = 128  # the Windows image's own disk is 127 GiB
# The Windows license on top of the Linux size price: eastus pay-as-you-go, retail prices API 2026-11
# (D4s_v4 Windows $0.376/h vs Linux $0.192/h = $0.046 per vCPU hour); options.win_usd_vcpu_h replaces it
WIN_USD_VCPU_H = 0.046
# Git for Windows (bash, coreutils, tar, gzip: the shell every ssh op runs in), checked by sha256 in the box;
# options.git_url and options.git_sha256 replace them together
GIT_URL = "https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.2/Git-2.56.1.2-64-bit.exe"
GIT_SHA256 = "4666c08263a3d9e2b2631cc27a4b4b4fac67ce9815470b8fe10219dc09bd8b1f"
WIN_READY = "ALLBOX-WINDOWS-READY"
# Run once by az run-command (as SYSTEM) on a new Windows box; {key}, {git_url} and {git_sha256} filled in.
# Prints WIN_READY last: anything else (an error stops the script) fails the create.
WIN_SETUP = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) {{
  Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0 | Out-Null
}}
$gi = Join-Path $env:TEMP 'allbox-git.exe'
Invoke-WebRequest -UseBasicParsing -Uri '{git_url}' -OutFile $gi
if ((Get-FileHash -Algorithm SHA256 $gi).Hash -ne '{git_sha256}') {{ throw 'Git installer sha256 mismatch' }}
$p = Start-Process -Wait -PassThru -FilePath $gi -ArgumentList '/VERYSILENT','/NORESTART','/NOCANCEL','/SP-','/SUPPRESSMSGBOXES'
if ($p.ExitCode -ne 0) {{ throw "Git installer exit $($p.ExitCode)" }}
Remove-Item -Force $gi
$bash = 'C:\Program Files\Git\bin\bash.exe'
if (-not (Test-Path $bash)) {{ throw 'no Git Bash after install' }}
New-Item -Force -Path 'HKLM:\SOFTWARE\OpenSSH' | Out-Null
New-ItemProperty -Force -Path 'HKLM:\SOFTWARE\OpenSSH' -Name DefaultShell -Value $bash -PropertyType String | Out-Null
$ak = 'C:\ProgramData\ssh\administrators_authorized_keys'
New-Item -Force -ItemType Directory -Path 'C:\ProgramData\ssh' | Out-Null
Set-Content -Path $ak -Value '{key}' -Encoding ascii
icacls $ak /inheritance:r /grant 'Administrators:F' /grant 'SYSTEM:F' | Out-Null
New-Item -Force -ItemType Directory -Path 'C:\work' | Out-Null
$fstab = 'C:\Program Files\Git\etc\fstab'
if (-not (Select-String -Quiet -SimpleMatch -Path $fstab -Pattern 'C:/work /work ')) {{
  Add-Content -Path $fstab -Value 'C:/work /work ntfs binary,noacl 0 0'
}}
try {{ Add-MpPreference -ExclusionPath 'C:\work','C:\Users' }} catch {{ }}
$au = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU'
New-Item -Force -Path $au | Out-Null
New-ItemProperty -Force -Path $au -Name NoAutoUpdate -Value 1 -PropertyType DWord | Out-Null
Set-Service sshd -StartupType Automatic
Restart-Service sshd
if (-not (Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue)) {{
  New-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -DisplayName 'OpenSSH Server' -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22 | Out-Null
}}
Write-Output '{ready}'
"""
DAY_S = 24 * 3600
EXPIRES_TAG = f"{LABEL}-expires"
KIND_TAG = f"{LABEL}-kind"  # "snapshot" on a snapshot group: never a box
STATE_TAG = f"{LABEL}-state"  # "ready" on a snapshot group once its image version is made
SECURITY_TAG = f"{LABEL}-security"  # the snapshotted VM's security type (TrustedLaunch, or "")
# A snapshot group's gallery, image definition and version (one of each; the group is the snapshot's id).
GALLERY_VERSION = ("sig", "image-version")
GALLERY_IDS = ("-r", "allbox_snap", "-i", "image", "-e", "1.0.0")
WORK_TAR = "/var/lib/allbox/work.tar"  # /work packed onto the OS disk for a snapshot (work_disk local)
# exec/put/get trust the box's own record (ip, last live check) this long before reading the group again
LIVE_CHECK_S = 300

# Pay-as-you-go Linux list prices in eastus (USD per hour, retail prices API, 2026-12), a starting table:
# options.sizes replaces it. Older families (F_v2, D_v5) are not offered to every subscription; arm64 sizes
# are not offered in every region (set options.regions).
SIZES = [
    {"name": "Standard_F1als_v7", "cpu": 1, "mem_gib": 2, "arch": "x64", "usd_h": 0.0605},
    {"name": "Standard_F1as_v7", "cpu": 1, "mem_gib": 4, "arch": "x64", "usd_h": 0.0683},
    {"name": "Standard_D2als_v7", "cpu": 2, "mem_gib": 4, "arch": "x64", "usd_h": 0.0804},
    {"name": "Standard_D2as_v7", "cpu": 2, "mem_gib": 8, "arch": "x64", "usd_h": 0.0908},
    {"name": "Standard_E2as_v7", "cpu": 2, "mem_gib": 16, "arch": "x64", "usd_h": 0.119},
    {"name": "Standard_D4als_v7", "cpu": 4, "mem_gib": 8, "arch": "x64", "usd_h": 0.161},
    {"name": "Standard_D4as_v7", "cpu": 4, "mem_gib": 16, "arch": "x64", "usd_h": 0.182},
    {"name": "Standard_E4as_v7", "cpu": 4, "mem_gib": 32, "arch": "x64", "usd_h": 0.238},
    {"name": "Standard_D8als_v7", "cpu": 8, "mem_gib": 16, "arch": "x64", "usd_h": 0.322},
    {"name": "Standard_D8as_v7", "cpu": 8, "mem_gib": 32, "arch": "x64", "usd_h": 0.363},
    {"name": "Standard_E8as_v7", "cpu": 8, "mem_gib": 64, "arch": "x64", "usd_h": 0.477},
    {"name": "Standard_D16als_v7", "cpu": 16, "mem_gib": 32, "arch": "x64", "usd_h": 0.643},
    {"name": "Standard_D16as_v7", "cpu": 16, "mem_gib": 64, "arch": "x64", "usd_h": 0.726},
    {"name": "Standard_E16as_v7", "cpu": 16, "mem_gib": 128, "arch": "x64", "usd_h": 0.954},
    {"name": "Standard_D32als_v7", "cpu": 32, "mem_gib": 64, "arch": "x64", "usd_h": 1.286},
    {"name": "Standard_D32as_v7", "cpu": 32, "mem_gib": 128, "arch": "x64", "usd_h": 1.453},
    {"name": "Standard_E32as_v7", "cpu": 32, "mem_gib": 256, "arch": "x64", "usd_h": 1.907},
    {"name": "Standard_D48als_v7", "cpu": 48, "mem_gib": 96, "arch": "x64", "usd_h": 1.93},
    {"name": "Standard_D64als_v7", "cpu": 64, "mem_gib": 128, "arch": "x64", "usd_h": 2.573},
    {"name": "Standard_D64as_v7", "cpu": 64, "mem_gib": 256, "arch": "x64", "usd_h": 2.906},
    {"name": "Standard_E64as_v7", "cpu": 64, "mem_gib": 512, "arch": "x64", "usd_h": 3.814},
    {"name": "Standard_D2pls_v6", "cpu": 2, "mem_gib": 4, "arch": "arm64", "usd_h": 0.062},
    {"name": "Standard_D2ps_v6", "cpu": 2, "mem_gib": 8, "arch": "arm64", "usd_h": 0.0702},
    {"name": "Standard_D4ps_v6", "cpu": 4, "mem_gib": 16, "arch": "arm64", "usd_h": 0.14},
    {"name": "Standard_D8ps_v6", "cpu": 8, "mem_gib": 32, "arch": "arm64", "usd_h": 0.281},
    {"name": "Standard_D16ps_v6", "cpu": 16, "mem_gib": 64, "arch": "arm64", "usd_h": 0.562},
    {"name": "Standard_D32ps_v6", "cpu": 32, "mem_gib": 128, "arch": "arm64", "usd_h": 1.123},
    {"name": "Standard_D64ps_v6", "cpu": 64, "mem_gib": 256, "arch": "arm64", "usd_h": 2.246},
    {"name": "Standard_E64ps_v6", "cpu": 64, "mem_gib": 512, "arch": "arm64", "usd_h": 2.95},
]

# Sizes with a local NVMe disk (local_gib, from az vm list-skus NvmeDiskSizeInMiB, eastus 2026-12-15), for
# options.os_disk = "ephemeral"; eastus pay-as-you-go Linux list prices (retail prices API, 2026-12-15).
LOCAL_SIZES = [
    {"name": "Standard_F1ads_v7", "cpu": 1, "mem_gib": 4, "arch": "x64", "usd_h": 0.0858, "local_gib": 110},
    {"name": "Standard_D2ads_v7", "cpu": 2, "mem_gib": 8, "arch": "x64", "usd_h": 0.114, "local_gib": 110},
    {"name": "Standard_E2ads_v7", "cpu": 2, "mem_gib": 16, "arch": "x64", "usd_h": 0.145, "local_gib": 110},
    {"name": "Standard_D4ads_v7", "cpu": 4, "mem_gib": 16, "arch": "x64", "usd_h": 0.228, "local_gib": 220},
    {"name": "Standard_E4ads_v7", "cpu": 4, "mem_gib": 32, "arch": "x64", "usd_h": 0.29, "local_gib": 220},
    {"name": "Standard_D8ads_v7", "cpu": 8, "mem_gib": 32, "arch": "x64", "usd_h": 0.456, "local_gib": 440},
    {"name": "Standard_E8ads_v7", "cpu": 8, "mem_gib": 64, "arch": "x64", "usd_h": 0.581, "local_gib": 440},
    {"name": "Standard_D16ads_v7", "cpu": 16, "mem_gib": 64, "arch": "x64", "usd_h": 0.912, "local_gib": 880},
    {"name": "Standard_E16ads_v7", "cpu": 16, "mem_gib": 128, "arch": "x64", "usd_h": 1.162, "local_gib": 880},
    {"name": "Standard_D32ads_v7", "cpu": 32, "mem_gib": 128, "arch": "x64", "usd_h": 1.824, "local_gib": 1760},
    {"name": "Standard_E32ads_v7", "cpu": 32, "mem_gib": 256, "arch": "x64", "usd_h": 2.323, "local_gib": 1760},
    {"name": "Standard_D48ads_v7", "cpu": 48, "mem_gib": 192, "arch": "x64", "usd_h": 2.736, "local_gib": 2640},
    {"name": "Standard_D64ads_v7", "cpu": 64, "mem_gib": 256, "arch": "x64", "usd_h": 3.648, "local_gib": 3520},
    {"name": "Standard_E64ads_v7", "cpu": 64, "mem_gib": 512, "arch": "x64", "usd_h": 4.646, "local_gib": 3520},
]
OS_DISKS = ("managed", "ephemeral")
WORK_DISKS = ("", "local")

# Mounts the size's local NVMe Direct disk(s) at /work when /work is not a mount yet: formats a raw one (a new
# box; a deallocated one is never started again, start_if_stopped), stripes several with mdadm, and hands /work to the user.
MOUNT_LOCAL_WORK = (
    "if ! mountpoint -q /work; then "
    'ds=; for b in /sys/block/nvme*; do case "$(cat "$b/device/model" 2>/dev/null)" in '
    "*'NVMe Direct Disk'*) ds=\"$ds /dev/${b##*/}\";; esac; done; "
    '[ -n "$ds" ] || { echo "no local NVMe disk on this size" >&2; exit 1; }; '
    "set -- $ds; d=$1; "
    'if [ "$#" -gt 1 ]; then d=/dev/md/allbox-work; [ -e "$d" ] || sudo -n mdadm --assemble "$d" "$@" >/dev/null 2>&1 || '
    'sudo -n mdadm --create "$d" --run --level=0 --raid-devices="$#" "$@" >/dev/null || exit 1; fi; '
    'sudo -n blkid "$d" >/dev/null 2>&1 || sudo -n mkfs.ext4 -q -F -E nodiscard -L allbox-work "$d" || exit 1; '
    'sudo -n mkdir -p /work && sudo -n mount -o noatime "$d" /work && sudo -n chown "$(id -u):$(id -g)" /work || exit 1; '
    # a reboot mounts it again; nofail: a boot on a raw disk goes on without it
    "grep -q allbox-work /etc/fstab || echo 'LABEL=allbox-work /work ext4 noatime,nofail,x-systemd.device-timeout=5 0 2' "
    "| sudo -n tee -a /etc/fstab >/dev/null; "
    "fi"
)
# Before every exec/put/get on a work_disk local box, in the same ssh call: /work must still be the NVMe
# mount. A VM Azure moved to another host (service healing, redeploy) boots with a blank NVMe that the fstab
# line (nofail) skips, so /work is a bare folder on the OS disk; ops would run there with no error. Kind "gone",
# like a deallocated one (start_if_stopped).
WORK_GUARD = R.guard_cmd(
    "mountpoint -q /work", "/work is no longer its local NVMe disk (VM moved or redeployed, disk wiped), make a new box"
)

# Before a snapshot: when /work is a mount (the local NVMe, not in the OS disk), tar it onto the OS disk; prints
# "packed" when it did. Exit 45 = not enough room on the OS disk. tar exit 1 = files changed while read: kept.
PACK_WORK = (
    "set -u; if mountpoint -q /work; then "
    f't={WORK_TAR}; sudo -n mkdir -p "${{t%/*}}" || exit 1; sudo -n rm -f "$t"; '
    'used=$(sudo -n du -sxk /work | cut -f1); free=$(df -k --output=avail "${t%/*}" | tail -1); '
    'if [ "$free" -lt $((used / 3)) ]; then echo "the OS disk has $((free / 1048576)) GiB free and /work holds '
    '$((used / 1048576)) GiB: ask a bigger disk (disk_gib)" >&2; exit 45; fi; '
    'if command -v zstd >/dev/null 2>&1; then c="zstd -T0 -1"; else c="gzip -1"; fi; '
    'sudo -n tar -C /work -I "$c" --numeric-owner --warning=no-file-changed --ignore-failed-read -cpf "$t" .; '
    'rc=$?; if [ "$rc" -gt 1 ]; then sudo -n rm -f "$t"; echo "tar of /work failed (exit $rc)" >&2; exit 1; fi; '
    "echo packed; fi; sync"
)
WORK_FOLDER = "/var/lib/allbox/work.folder"  # a snapshot's plain /work folder, moved aside for the NVMe mount
# On a work_disk local box made from a snapshot, before the NVMe is mounted at /work: a snapshot of a box whose
# /work was a plain folder on the OS disk (work_disk "", so PACK_WORK packed nothing) still has its files there,
# and the mount would hide them. Moved aside (same disk, a rename), then copied onto the mount by UNPACK_WORK.
# Not done twice: a folder already moved aside is kept (a ready step run again finds /work empty).
SAVE_WORK_FOLDER = (
    f'if [ -d /work ] && ! mountpoint -q /work && [ ! -e {WORK_FOLDER} ] && [ -n "$(ls -A /work 2>/dev/null)" ]; '
    f"then sudo -n mkdir -p {WORK_FOLDER.rsplit('/', 1)[0]} && "
    f"sudo -n mv /work {WORK_FOLDER} || {{ echo 'moving the snapshot /work folder aside failed' >&2; exit 1; }}; fi; "
)
# On a box made from a snapshot, after /work exists: the packed /work back in place (once: the tar is removed),
# and a /work folder moved aside by SAVE_WORK_FOLDER copied onto the NVMe mount (then dropped).
UNPACK_WORK = (
    f"if [ -f {WORK_TAR} ]; then sudo -n tar -C /work --numeric-owner -xpf {WORK_TAR} && sudo -n rm -f {WORK_TAR} "
    "|| { echo 'unpacking /work from the snapshot failed' >&2; exit 1; }; fi; "
    f"if [ -d {WORK_FOLDER} ]; then sudo -n cp -a {WORK_FOLDER}/. /work/ && sudo -n rm -rf {WORK_FOLDER} "
    "|| { echo 'copying the snapshot /work folder onto the local disk failed' >&2; exit 1; }; fi"
)

# A region that refuses for one of these is skipped, not the whole create.
REGION_REFUSED = re.compile(
    r"(?i)SkuNotAvailable|AllocationFailed|OverconstrainedAllocation|ZonalAllocation|QuotaExceeded|"
    r"exceeding approved|results in exceeding|not available in location|capacity|LocationNotAvailable|"
    r"NotAvailableForSubscription|\bquota\b|cores? limit"
)
# az vm create's generic ARM failure: the real cause (QuotaExceeded, SkuNotAvailable, ...) is in the
# deployment's operations, read before the group is deleted (deploy_details). When they cannot be read, this
# text alone counts as region-refused, so the next region is tried.
DEPLOY_FAILED = re.compile(r"(?i)DeploymentFailed|resource deployment operation failed")


def az_kind(text: str) -> str:
    t = text.lower()
    for kind, words in (
        (
            "auth",
            (
                "az login",
                "aadsts",
                "authorizationfailed",
                "invalidauthenticationtoken",
                "expiredauthenticationtoken",
                "no subscription found",
                "refresh token has expired",
                "interactive authentication is needed",
            ),
        ),
        (
            "credit",
            (
                "readonlydisabledsubscription",
                "subscription is disabled",
                "spending limit",
                "disabled subscription",
                "subscriptionnotfound",
            ),
        ),
        ("rate", ("toomanyrequests", "throttl", "429")),
        ("quota", ("quotaexceeded", "exceeding approved", "results in exceeding", "operationnotallowed")),
        ("image", ("imagenotfound", "invalid image", "platformimagenotfound")),
        ("size", ("skunotavailable", "notavailableforsubscription", "invalidparameter")),
        ("gone", ("resourcegroupnotfound", "resourcenotfound", "could not be found", "was not found")),
        (
            "outage",
            (
                "allocationfailed",
                "overconstrained",
                "zonalallocation",
                "capacity",
                "internalservererror",
                "serviceunavailable",
                "gatewaytimeout",
                "timed out",
                "connection",
            ),
        ),
    ):
        if any(w in t for w in words):
            return kind
    return "other"


def tag_key(k: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", k)[:200]


def tag_value(v: str) -> str:
    return re.sub(r"[<>%&?/\\\s]", "-", v)[:200]


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def ours(group: dict) -> bool:
    return str(group.get("name", "")).startswith(PREFIX) and (group.get("tags") or {}).get(MARK_LABEL) == "1"


def is_snap(group: dict) -> bool:
    return (group.get("tags") or {}).get(KIND_TAG) == "snapshot"


def run_az(argv: list[str], timeout: float, env: dict | None = None) -> tuple[int, str, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, env=env)
    except subprocess.TimeoutExpired:
        return 124, "", f"az timed out after {timeout:g}s"
    except FileNotFoundError:
        return 127, "", "the az CLI is not on PATH (install azure-cli, then az login)"
    return p.returncode, p.stdout, p.stderr


class AzError(ProviderError):
    # inner: the failed deployment operations' codes and messages (None when not a deployment failure, or
    # when they could not be read)
    inner: str | None = None


def region_refused(e: AzError) -> bool:
    """A refusal to try the next region for: the words of REGION_REFUSED (inner details included), or a
    generic deployment failure whose inner details could not be read."""
    text = str(e)
    if REGION_REFUSED.search(text) or e.kind == "quota":
        return True
    return e.inner is None and bool(DEPLOY_FAILED.search(text))


def _op_errors(err, out: list[str]) -> None:
    """code: message of an ARM error and its nested details, depth first."""
    if not isinstance(err, dict):
        return
    code, msg = str(err.get("code") or ""), str(err.get("message") or "")
    if code or msg:
        out.append(f"{code}: {msg[:400]}" if code else msg[:400])
    for d in err.get("details") or []:
        _op_errors(d, out)


class AzureProvider(Provider):
    name = "azure"
    CAPS = Capabilities(
        name="azure",
        network=["none", "open"],
        arch=["x64", "arm64"],
        ops=["create", "exec", "put", "get", "destroy", "list", "extend", "snapshot", "drop_snapshot"],
        snapshots=True,
        labels=True,
        docker=True,
        native_ttl=False,
        max_cpu=64,
        max_mem_gib=512,
        max_disk_gib=1024,
        max_life_s=None,
        key_env=[],
        auth="cli",
        needs=["bin:az", "bin:ssh", "bin:ssh-keygen"],
        extra="azure",
        notes="Uses your az login; subscription core quota per region applies. A TTL up to 24 h also sets an "
        "Azure auto-shutdown at the TTL (compute stops even if the reaper never runs); longer TTLs rely on the reaper. "
        "Snapshots: managed OS disk boxes only (x64), /work kept; create from one runs in the snapshot's region.",
        price=Price(vcpu_hour=0.035, gib_hour=0.0026, disk_gib_hour=0.0001, flat_hour=0.005),
    )

    runner = staticmethod(run_az)  # tests swap these
    ssh_runner = None
    sleep = staticmethod(time.sleep)

    def __init__(self, secret: str = "", config: dict | None = None):
        super().__init__(secret, config)
        self._ip: str | None = None

    def capabilities(self) -> Capabilities:
        return self.CAPS

    def call(self, op: str, req: dict, on_output: OutputFn | None = None) -> dict:
        try:
            return super().call(op, req, on_output)
        except Exception as e:  # noqa: BLE001
            raise R.as_provider_error(e, op) from None

    # ------------------------------------------------------------ az

    def subscription(self) -> str:
        return str(self.config.get("subscription") or os.environ.get("AZURE_SUBSCRIPTION_ID", "")).strip()

    def az(self, *args: str, json_out: bool = True, timeout: float = 900, check: bool = True):
        argv = [str(self.config.get("az") or "az"), *args, "--only-show-errors", "-o", "json" if json_out else "tsv"]
        if self.subscription() and args[0] != "account":
            argv += ["--subscription", self.subscription()]
        cdir = str(self.config.get("config_dir") or "").strip()
        if cdir:  # options.config_dir: az's login folder (AZURE_CONFIG_DIR), when the env does not carry it
            code, out, err = self.runner(
                argv, timeout, env={**os.environ, "AZURE_CONFIG_DIR": os.path.expanduser(cdir)}
            )
        else:
            code, out, err = self.runner(argv, timeout)
        if code != 0:
            if not check:
                return None
            text = (err or out).strip()
            kind = "outage" if code == 124 else "auth" if code == 127 else az_kind(text)
            raise AzError(keys.scrub(f"az {' '.join(args[:3])}: {_last_error(text)}"), kind)
        if not json_out:
            return out.strip()
        return json.loads(out) if out.strip() else None

    # ------------------------------------------------------------ state

    def _box_dir(self, rg: str):
        return R.state(self.name) / "keys" / R.safe_name(rg)

    def _info(self, rg: str) -> dict:
        p = self._box_dir(rg) / "box.json"
        try:
            return json.loads(p.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, rg: str, **kv) -> None:
        d = self._box_dir(rg)
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = {**self._info(rg), **kv}
        (d / "box.json").write_text(json.dumps(info))

    # ------------------------------------------------------------ guard

    def group(self, rg: str) -> dict | None:
        """The live group, None when gone or being deleted. A group that is not ours is refused."""
        if not rg.startswith(PREFIX) or not re.fullmatch(r"[A-Za-z0-9_.-]+", rg):
            raise ProviderError(f"refused {rg!r}: not a {LABEL} box group", "other")
        g = self.az("group", "show", "-n", rg, check=False)
        if g is None:
            if self.az("group", "exists", "-n", rg, json_out=False) == "false":
                return None
            self.az("group", "show", "-n", rg)  # raises with az's words
        if not ours(g):
            raise ProviderError(f"refused {rg}: its live tags are not {LABEL}'s", "other")
        if is_snap(g):
            raise ProviderError(f"refused {rg}: it is a snapshot, not a box", "other")
        if (g.get("properties") or {}).get("provisioningState") == "Deleting":
            return None
        return g

    def snap_group(self, name: str, kind: str = "other") -> dict | None:
        """The live snapshot group, None when gone or being deleted. Anything else is refused (kind)."""
        if not name.startswith(io.SNAP_PREFIX) or not re.fullmatch(r"[a-z0-9-]+", name):
            raise ProviderError(f"refused {name!r}: not a {LABEL} azure snapshot", kind)
        g = self.az("group", "show", "-n", name, check=False)
        if g is None:
            if self.az("group", "exists", "-n", name, json_out=False) == "false":
                return None
            self.az("group", "show", "-n", name)  # raises with az's words
        if not ours(g) or not is_snap(g):
            raise ProviderError(f"refused {name}: its live tags are not a {LABEL} snapshot's", kind)
        if (g.get("properties") or {}).get("provisioningState") == "Deleting":
            return None
        return g

    def live(self, rg: str) -> dict:
        g = self.group(rg)
        if g is None:
            raise ProviderError(f"box {rg} is gone", "gone")
        return g

    # ------------------------------------------------------------ ssh

    def my_ip(self) -> str:
        if self._ip is None:
            self._ip = R.my_ip(self.config.get("ip_urls"))
        return self._ip

    def ssh_rule(self, rg: str, ip: str) -> None:
        self.az(
            "network",
            "nsg",
            "rule",
            "create",
            "-g",
            rg,
            "--nsg-name",
            rg + "NSG",
            "-n",
            f"ssh-from-{LABEL}",
            "--priority",
            "1000",
            "--source-address-prefixes",
            ip + "/32",
            "--destination-port-ranges",
            "22",
            "--access",
            "Allow",
            "--protocol",
            "Tcp",
            json_out=False,
        )
        self._save(rg, ssh_ip=ip)

    def ssh(self, rg: str, guard: bool = False) -> R.Ssh:
        """The box's ssh. guard (the ops' ssh): on a work_disk local box every command first checks /work is
        still the NVMe mount (WORK_GUARD)."""
        info = self._info(rg)
        ip = info.get("ip")
        if not ip:
            ip = self.az("vm", "show", "-d", "-g", rg, "-n", rg, "--query", "publicIps", json_out=False)
            if not ip:
                raise ProviderError(f"box {rg} has no public IP", "outage")
            self._save(rg, ip=ip)
        d = self._box_dir(rg)
        g = WORK_GUARD if guard and info.get("work_disk") == "local" else ""
        return R.Ssh(USER, ip, R.box_key(self.name, rg), d / "known_hosts", runner=self.ssh_runner, guard=g)

    def checked(self, rg: str) -> bool:
        """True while the box's last live check (create, or a ready() that read the group) is fresh: within
        LIVE_CHECK_S (options.live_check_s; 0 = never), on a box this install made (its record has the ip), with
        no newer IP of this machine known in this process. Then an op goes straight to ssh, no az call."""
        info = self._info(rg)
        window = float(self.config.get("live_check_s", LIVE_CHECK_S) or 0)
        at = info.get("live_at")
        if window <= 0 or not info.get("ip") or not isinstance(at, (int, float)):
            return False
        if self._ip is not None and info.get("ssh_ip") != self._ip:
            return False
        return 0 <= time.time() - at < window

    def ready(self, rg: str, fast: bool = False) -> R.Ssh:
        """The box's guarded ssh, with the SSH rule moved first when this machine's IP changed. fast: no az call
        while checked(rg) (on_box checks for real when ssh then fails)."""
        if fast and self.checked(rg):
            return self.ssh(rg, guard=True)
        self.live(rg)
        ip = self.my_ip()
        if self._info(rg).get("ssh_ip") != ip:
            self.ssh_rule(rg, ip)
        self._save(rg, live_at=time.time())
        return self.ssh(rg, guard=True)

    # ------------------------------------------------------------ create

    def os(self) -> str:
        """options.os: "linux" (default, Ubuntu) or "windows" (Windows Server over OpenSSH + Git Bash)."""
        v = str(self.config.get("os") or "linux").strip().lower()
        if v not in OSES:
            raise ProviderError(f"azure options.os: {v!r} is not one of {', '.join(OSES)}", "bad_request")
        return v

    def windows_checks(self, req: dict, arch: str) -> None:
        """What a Windows box cannot do, refused before any az call."""
        if arch != "x64":
            raise ProviderError("azure: Windows boxes are x64 only", "unsupported")
        if req.get("from"):
            raise ProviderError("azure: Windows boxes cannot start from a snapshot", "unsupported")
        if self.os_disk() == "ephemeral" or self.work_disk() == "local":
            raise ProviderError("azure: os_disk ephemeral and work_disk local are Linux only", "bad_request")
        self.git_pin()

    def git_pin(self) -> tuple[str, str]:
        """(url, sha256) of the Git for Windows installer: options.git_url needs its own options.git_sha256."""
        url = str(self.config.get("git_url") or GIT_URL)
        sha = str(self.config.get("git_sha256") or (GIT_SHA256 if url == GIT_URL else ""))
        if not re.fullmatch(r"[0-9a-fA-F]{64}", sha):
            raise ProviderError("azure options.git_url needs options.git_sha256 (64 hex)", "bad_request")
        if not url.startswith("https://") or "'" in url or "\n" in url:
            raise ProviderError("azure options.git_url must be an https URL with no quote", "bad_request")
        return url, sha.upper()

    def os_disk(self) -> str:
        """options.os_disk: "managed" (default, a managed disk of options.storage) or "ephemeral" (local NVMe)."""
        v = str(self.config.get("os_disk") or "managed").strip().lower()
        if v not in OS_DISKS:
            raise ProviderError(f"azure options.os_disk: {v!r} is not one of {', '.join(OS_DISKS)}", "bad_request")
        return v

    def work_disk(self) -> str:
        """options.work_disk: "" (default, /work on the OS disk) or "local" (/work on the local NVMe)."""
        v = str(self.config.get("work_disk") or "").strip().lower()
        if v not in WORK_DISKS:
            raise ProviderError(f'azure options.work_disk: {v!r} is not "" or local', "bad_request")
        if v and self.os_disk() == "ephemeral":
            raise ProviderError("azure: work_disk local and os_disk ephemeral both want the local NVMe", "bad_request")
        return v

    def pick_size(self, cpu: float, mem: float, arch: str, disk: float = 0) -> dict:
        local = self.work_disk() == "local" or self.os_disk() == "ephemeral"  # work_disk() refuses both at once
        sizes = self.config.get("sizes") or (LOCAL_SIZES if local else SIZES)
        fits = [s for s in sizes if s.get("arch", "x64") == arch and s["cpu"] >= cpu and s["mem_gib"] >= mem]
        if local:  # the OS disk or /work lives on the size's local NVMe: only sizes with one big enough
            fits = [s for s in fits if float(s.get("local_gib") or 0) >= max(disk, MIN_DISK)]
        if not fits:
            what = f" with a local disk of {max(disk, MIN_DISK):g} GiB+ (os_disk / work_disk)" if local else ""
            raise ProviderError(f"no Azure size in the table fits {cpu:g} vCPU / {mem:g} GiB ({arch}){what}", "size")
        p = self.CAPS.price
        return min(
            fits,
            key=lambda s: (float(s.get("usd_h") or (s["cpu"] * p.vcpu_hour + s["mem_gib"] * p.gib_hour)), s["cpu"]),
        )

    def op_create(self, req: dict) -> dict:
        mode = req.get("network") or "open"
        need_mode(self.CAPS, mode)
        arch = req.get("arch") or "x64"
        if arch not in self.CAPS.arch:
            raise ProviderError(f"azure has no {arch} boxes", "unsupported")
        win = self.os() == "windows"
        if win:
            self.windows_checks(req, arch)
        src = self.snap_source(str(req["from"])) if req.get("from") else None
        floor = WIN_MIN_DISK if win else MIN_DISK
        disk = max(floor, int(-(-float(req.get("disk_gib") or 0) // 1)), src["disk_gib"] if src else 0)
        size = self.pick_size(float(req.get("cpu") or 1), float(req.get("mem_gib") or 1), arch, disk)
        rate = size.get("usd_h")
        if win and rate is not None:  # the Windows license, per vCPU
            rate = round(float(rate) + size["cpu"] * float(self.config.get("win_usd_vcpu_h", WIN_USD_VCPU_H)), 4)
        life_s = int(req["life_s"] if req.get("life_s") is not None else 3600)  # 0 = kept: no auto-shutdown
        ip = self.my_ip()
        labels = {str(k): str(v) for k, v in (req.get("labels") or {}).items()}
        if src:  # a managed image is used in its own region only
            image, regions = src["image"], [src["region"]]
            labels[f"{LABEL}-from"] = str(req["from"])
        else:
            image = (
                req.get("image")
                or R.prebuilt_ref(self.config, req)
                or self.config.get("image")
                or (WIN_IMAGE if win else IMAGES[arch])
            )
            regions = self.config.get("regions") or ["eastus"]
        refused = []
        for region in regions:
            try:
                rg = self._create_in(region, size, disk, image, ip, life_s, mode, labels, src=src)
            except AzError as e:
                if region_refused(e):
                    refused.append(f"{region}: {str(e)[:900]}")
                    continue
                raise
            return {
                "id": rg,
                "cpu": size["cpu"],
                "mem_gib": size["mem_gib"],
                "disk_gib": disk,
                "host": self._info(rg)["ip"],
                "rate_usd_h": rate,  # the size's own list price (CAPS.price is a rough fit), Windows license added
            }
        kinds = [az_kind(r) for r in refused]
        kind = "quota" if "quota" in kinds else "size" if kinds and all(k == "size" for k in kinds) else "outage"
        # every refused region's group was deleted (else cleanup raised with its id): no box is left
        raise ProviderError(f"no region could make a {size['name']}: " + "; ".join(refused)[-1500:], kind, no_box=True)

    def _create_in(self, region, size, disk, image, ip, life_s, mode, labels, src=None) -> str:
        rg = PREFIX + secrets.token_hex(5)
        created = datetime.now(timezone.utc)
        extra = {str(k): str(v) for k, v in (self.config.get("tags") or {}).items()}
        # The mark is the provider's own: a plug-in caller (allbox.plugin) skips core's owner labels, and the
        # guard (ours) refuses every later op on a group without it.
        tags = [f"{tag_key(k)}={tag_value(v)}" for k, v in {**extra, **labels, MARK_LABEL: "1"}.items()]
        tags.append(f"{LABEL}-created={iso(created)}")
        if life_s > 0:  # read by list (a deallocated box's stop time) and by an Azure-side cleaner
            tags.append(f"{EXPIRES_TAG}={iso(created + timedelta(seconds=life_s))}")
        key = R.box_key(self.name, rg)
        self.az("group", "create", "-n", rg, "-l", region, "--tags", *tags, json_out=False)
        try:
            self.grant_cleaner(rg)
            nsg = rg + "NSG"
            # The VM is made on an NSG that already holds its rules: a none box never boots with a way out (a
            # Windows box gets its deny rules right after setup, before create returns: nothing of the caller is
            # on it yet).
            self.az("network", "nsg", "create", "-g", rg, "-n", nsg, "-l", region, "--tags", *tags, json_out=False)
            self.ssh_rule(rg, ip)
            win = self.os() == "windows"
            if mode == "none" and not win:  # a Windows box gets them right after its setup (WIN_SETUP)
                self.deny_out(rg, nsg)
            vm = self.az(
                "vm",
                "create",
                "-g",
                rg,
                "-n",
                rg,
                "-l",
                region,
                "--size",
                size["name"],
                "--image",
                image,
                "--admin-username",
                USER,
                *(["--admin-password", self.win_password(rg)] if win else ["--ssh-key-values", str(key) + ".pub"]),
                # a Windows computer name is at most 15 characters: "ab-" + the group's 10 hex
                *(["--computer-name", "ab-" + rg[len(PREFIX) :]] if win else []),
                "--os-disk-size-gb",
                str(disk),
                *self.disk_args(),
                # a Trusted Launch box's snapshot starts Trusted Launch boxes (as the box it came from)
                *(["--security-type", "TrustedLaunch"] if src and src.get("security") == "TrustedLaunch" else []),
                "--public-ip-sku",
                "Standard",
                "--nsg",
                nsg,
                "--tags",
                *tags,
            )
            ip_box = (vm or {}).get("publicIpAddress") or self.az(
                "vm", "show", "-d", "-g", rg, "-n", rg, "--query", "publicIps", json_out=False
            )
            self._save(rg, ip=ip_box, region=region, size=size["name"])
            self._save(rg, os_disk=self.os_disk(), work_disk=self.work_disk(), os=self.os())
            self.set_shutdown(rg, life_s, create=True)
            if win:
                self.win_setup(rg, key)
                if mode == "none":
                    self.deny_out(rg, nsg)
                deadline = time.time() + float(self.config.get("ready_wait_s") or 420)
                R.wait_ssh(self.ssh(rg), deadline, R.MKWORK, sleep=self.sleep)
                self._save(rg, live_at=time.time())
                return rg
            ready = (
                # the box's own name in /etc/hosts, so sudo never waits on a DNS lookup a none box cannot make
                # (a whole field match: grep -w would take allbox-ab for allbox-abc)
                '{ h=$(hostname); [ -z "$h" ] || awk -v h="$h" \'{ for (i = 2; i <= NF; i++) if ($i == h) f = 1 } '
                'END { exit !f }\' /etc/hosts || echo "127.0.1.1 $h" | sudo -n tee -a /etc/hosts >/dev/null; }; '
                "cloud-init status --wait >/dev/null 2>&1; "
                "sudo -n systemctl stop unattended-upgrades >/dev/null 2>&1; "
                + (SAVE_WORK_FOLDER if src and self.work_disk() == "local" else "")
                + self.work_cmd()
            )
            if src:  # cloud-init added this box's key next to the snapshotted box's: keep only the new one
                pub = shlex.quote(R.pub_key(key))
                ready = (
                    f"printf '%s\\n' {pub} > ~/.ssh/authorized_keys.new && chmod 600 ~/.ssh/authorized_keys.new && "
                    "mv ~/.ssh/authorized_keys.new ~/.ssh/authorized_keys || exit 1; " + ready + "; " + UNPACK_WORK
                )
            deadline = time.time() + float(self.config.get("ready_wait_s") or 420)
            R.wait_ssh(self.ssh(rg), deadline, ready, sleep=self.sleep)
            self._save(rg, live_at=time.time())  # the group was made here: ops skip az until LIVE_CHECK_S
        except BaseException as e:
            if isinstance(e, AzError) and DEPLOY_FAILED.search(str(e)):
                e = self.with_deploy_details(rg, e)  # read before the group (and its deployments) is deleted
            # retried; if the group still is not deleted, the error carries its name so the ledger keeps it
            R.cleanup_failed_create(lambda: self.op_destroy({"id": rg}), rg, e, sleep=self.sleep)
            raise e from None
        return rg

    def deny_out(self, rg: str, nsg: str) -> None:
        """network none: deny outbound to the Internet service tag and to Azure's DNS resolver."""
        for rule, prio, dest in (
            ("no-dns-out", "3990", "AzurePlatformDNS"),
            ("no-internet-out", "4000", "Internet"),
        ):
            self.az(
                "network",
                "nsg",
                "rule",
                "create",
                "-g",
                rg,
                "--nsg-name",
                nsg,
                "-n",
                rule,
                "--priority",
                prio,
                "--direction",
                "Outbound",
                "--destination-address-prefixes",
                dest,
                "--destination-port-ranges",
                "*",
                "--access",
                "Deny",
                "--protocol",
                "*",
                json_out=False,
            )

    def win_password(self, rg: str) -> str:
        """A random admin password for a Windows box (Azure needs one), kept only in the box's key folder."""
        pw = "Ab1!" + secrets.token_urlsafe(24)
        d = R.box_key(self.name, rg).parent
        f = d / "admin_password"
        f.write_text(pw)
        f.chmod(0o600)
        return pw

    def win_setup(self, rg: str, key: Path) -> None:
        """WIN_SETUP through az run-command: OpenSSH + Git Bash + the box key + /work. Fails the create unless
        the script printed WIN_READY."""
        git_url, git_sha = self.git_pin()
        pub = R.pub_key(key).strip()
        if "'" in pub or "\n" in pub:
            raise ProviderError("azure: a quote or newline in the box key", "bad_request")
        script = WIN_SETUP.format(key=pub, git_url=git_url, git_sha256=git_sha, ready=WIN_READY)
        out = self.az(
            "vm",
            "run-command",
            "invoke",
            "-g",
            rg,
            "-n",
            rg,
            "--command-id",
            "RunPowerShellScript",
            "--scripts",
            script,
            timeout=float(self.config.get("win_setup_s") or 1800),
        )
        msgs = {str(v.get("code") or ""): str(v.get("message") or "") for v in (out or {}).get("value") or []}
        stdout = "".join(m for c, m in msgs.items() if "StdOut" in c)
        if WIN_READY not in stdout:
            err = "".join(m for c, m in msgs.items() if "StdErr" in c).strip() or stdout.strip()
            raise ProviderError(keys.scrub(f"azure {rg}: Windows setup failed: {err[-600:]}"), "other")

    def work_cmd(self, rg: str = "") -> str:
        """Shell that makes /work: on the local NVMe (work_disk local: the box's own record when rg is given),
        else a folder (R.MKWORK)."""
        local = (self._info(rg).get("work_disk") if rg else self.work_disk()) == "local"
        return MOUNT_LOCAL_WORK if local else R.MKWORK

    def disk_args(self) -> list[str]:
        """az vm create's OS disk flags: a managed disk of options.storage, or (os_disk ephemeral) the disk on the
        size's local NVMe, which needs ReadOnly caching."""
        if self.os_disk() == "ephemeral":
            return [
                "--ephemeral-os-disk",
                "true",
                "--ephemeral-os-disk-placement",
                "NvmeDisk",
                "--os-disk-caching",
                "ReadOnly",
            ]
        return ["--storage-sku", str(self.config.get("storage") or "StandardSSD_LRS")]

    def deploy_details(self, rg: str) -> str | None:
        """The failed operations of the group's failed deployments ('QuotaExceeded: ...'), None when none can
        be read. Best effort: any az or parse failure is None."""
        try:
            names = self.az(
                "deployment",
                "group",
                "list",
                "-g",
                rg,
                "--query",
                "[?properties.provisioningState=='Failed'].name",
                timeout=120,
                check=False,
            )
            errs: list[str] = []
            for name in names if isinstance(names, list) else []:
                ops = self.az(
                    "deployment", "operation", "group", "list", "-g", rg, "-n", str(name), timeout=120, check=False
                )
                for op in ops if isinstance(ops, list) else []:
                    props = (op or {}).get("properties") or {}
                    if props.get("provisioningState") != "Failed":
                        continue
                    sm = props.get("statusMessage")
                    if isinstance(sm, str):
                        try:
                            sm = json.loads(sm)
                        except ValueError:
                            sm = {"message": sm}
                    if isinstance(sm, dict):
                        _op_errors(sm.get("error") if isinstance(sm.get("error"), dict) else sm, errs)
        except (ValueError, TypeError, AttributeError):
            return None
        seen = [x for i, x in enumerate(errs) if x and x not in errs[:i]]
        return keys.scrub(" | ".join(seen))[:900] if seen else None

    def with_deploy_details(self, rg: str, e: AzError) -> AzError:
        """e with the deployment's inner errors added (message, kind and inner); e itself when unreadable."""
        inner = self.deploy_details(rg)
        if not inner:
            return e
        kind = az_kind(inner)
        out = AzError(f"{e} [inner: {inner}]", kind if kind != "other" else e.kind)
        out.inner = inner
        return out

    def grant_cleaner(self, rg: str) -> None:
        """options.cleaner: the install record (JSON with principal_id, role_id, subscription) of an
        Azure-side cleaner that deletes expired box groups even when this machine is off. Its role is
        assigned on this one group only. "" = STATE/providers/azure/cleaner.json when it is there, "off" =
        none. Best effort: a failed grant only means the reaper is the one to delete the group."""
        c = str(self.config.get("cleaner") or "")
        if c == "off":
            return
        path = Path(os.path.expanduser(c)) if c else R.state(self.name) / "cleaner.json"
        try:
            info = json.loads(path.read_text())
        except (OSError, ValueError):
            return
        if not isinstance(info, dict) or not all(
            isinstance(info.get(k), str) and info.get(k) for k in ("principal_id", "role_id", "subscription")
        ):
            return
        sub = self.subscription() or info["subscription"]
        if sub != info["subscription"]:
            return
        out = self.az(
            "role",
            "assignment",
            "create",
            "--assignee-object-id",
            info["principal_id"],
            "--assignee-principal-type",
            "ServicePrincipal",
            "--role",
            info["role_id"],
            "--scope",
            f"/subscriptions/{sub}/resourceGroups/{rg}",
            json_out=False,
            check=False,
        )
        if out is None:
            print(f"azure {rg}: the Azure-side cleaner could not be granted this group", file=sys.stderr)

    def set_shutdown(self, rg: str, life_s: int, create: bool = False) -> None:
        """Auto-shutdown (deallocate) at now + life_s when that is within a day (Azure's schedule is a daily
        UTC clock time, rounded up to the minute). A longer or no TTL: no schedule (turned off on extend),
        since a daily one would deallocate a long run every day. An ephemeral OS disk VM cannot be deallocated:
        no schedule (the reaper or an Azure-side cleaner ends it)."""
        if self._info(rg).get("os_disk") == "ephemeral":
            return
        if 0 < life_s <= DAY_S - 300:
            at = datetime.now(timezone.utc) + timedelta(seconds=max(300, life_s) + 60)
            self.az("vm", "auto-shutdown", "-g", rg, "-n", rg, "--time", at.strftime("%H%M"), json_out=False)
        elif not create:
            self.az("vm", "auto-shutdown", "-g", rg, "-n", rg, "--off", json_out=False)

    def power(self, rg: str) -> str:
        return str(self.az("vm", "show", "-d", "-g", rg, "-n", rg, "--query", "powerState", json_out=False) or "")

    def start_if_stopped(self, rg: str) -> bool:
        """Start the VM when it is deallocated or stopped (auto-shutdown at the TTL, or by hand). True if
        it was started; False when it is running (the failure was something else). A work_disk local box found
        deallocated is gone (kind "gone"): the deallocate wiped its local NVMe, so /work (the workspace, built
        trees) is lost and a start would only hand back an empty one."""
        st = self.power(rg).lower()
        if not any(w in st for w in ("deallocat", "stopp")):
            return False
        if "deallocat" in st and self._info(rg).get("work_disk") == "local":
            raise ProviderError(f"box {rg} was deallocated: its local /work disk was wiped, make a new box", "gone")
        try:
            self.az("vm", "start", "-g", rg, "-n", rg, json_out=False)
        except ProviderError as e:
            raise ProviderError(f"box {rg} is {st or 'stopped'} and could not be started: {e}", e.kind) from None
        deadline = time.time() + float(self.config.get("ready_wait_s") or 420)
        # a stop that kept the VM allocated kept the local NVMe: /work is mounted again
        R.wait_ssh(self.ssh(rg), deadline, self.work_cmd(rg), sleep=self.sleep)
        return True

    def on_box(self, rg: str, fn):
        """fn(ssh); when ssh could not reach the box and the VM is found deallocated, start it, then once more.
        A box checked lately (checked) is reached with no az call; when that ssh fails, the full check runs
        before anything else: a group gone or no longer ours raises as with no cache, and fn runs once more
        only when the VM was started or the SSH rule had to move (ssh could not have connected)."""
        fast = self.checked(rg)
        rule = self._info(rg).get("ssh_ip")
        try:
            return fn(self.ready(rg, fast=True))
        except ProviderError as e:
            if e.kind not in ("outage", "transfer"):
                raise
            err = e
        if fast:
            self._save(rg, live_at=None)
            self.ready(rg)  # live check (gone, refused), SSH rule moved to this machine's IP
        if not self.start_if_stopped(rg) and not (fast and self._info(rg).get("ssh_ip") != rule):
            raise err
        return fn(self.ssh(rg, guard=True))

    # ------------------------------------------------------------ ops

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        return self.on_box(str(req["id"]), lambda s: s.exec(req, on_output))

    def op_put(self, req: dict) -> dict:
        if not os.path.exists(str(req["local"])):
            raise ProviderError(f"no such local path: {req['local']}", "bad_request")
        return self.on_box(str(req["id"]), lambda s: s.put(req, self.config))

    def op_get(self, req: dict) -> dict:
        return self.on_box(str(req["id"]), lambda s: s.get(req))

    def op_extend(self, req: dict) -> dict:
        rg = str(req["id"])
        self.live(rg)
        life_s = int(req.get("life_s") or 0)
        self.set_shutdown(rg, life_s)
        at = iso(datetime.now(timezone.utc) + timedelta(seconds=life_s)) if life_s > 0 else ""
        self.az("group", "update", "-n", rg, "--set", f"tags.{EXPIRES_TAG}={at}", json_out=False)
        return {}

    def op_destroy(self, req: dict) -> dict:
        rg = str(req["id"])
        g = self.group(rg)  # refuses a group that is not ours
        if g is not None:
            self.az("group", "delete", "-n", rg, "--yes", "--no-wait", json_out=False)
        shutil.rmtree(self._box_dir(rg), ignore_errors=True)
        return {}

    def op_list(self, req: dict) -> dict:
        if req.get("snapshots"):
            return self.list_snapshots(io.labels_of(req))
        want = {str(k): str(v) for k, v in (req.get("labels") or {}).items()}
        args = ["group", "list"]
        ref = want.get(f"{LABEL}-ref")
        args += ["--tag", f"{LABEL}-ref={ref}"] if ref else ["--tag", f"{MARK_LABEL}=1"]
        boxes = []
        groups = self.az(*args) or []
        for g in groups:
            if not ours(g) or is_snap(g) or (g.get("properties") or {}).get("provisioningState") == "Deleting":
                continue
            tags = g.get("tags") or {}
            if all(tags.get(k) == v for k, v in want.items()):
                boxes.append(
                    {"id": g["name"], "labels": tags, "created": tags.get(f"{LABEL}-created", ""), "state": "ready"}
                )
        if boxes:  # a deallocated or stopped VM (auto-shutdown at the TTL): state stopped, with its stop time
            # check=False: az fails the whole -d list when one VM's instance view cannot be read (a VM in a group
            # being deleted, seen 2026-12-15): power unknown then, the boxes read ready
            rows = self.az("vm", "list", "-d", "--query", "[].{rg:resourceGroup, power:powerState}", check=False) or []
            power = {str(x.get("rg", "")).lower(): str(x.get("power") or "").lower() for x in rows}
            now = iso(datetime.now(timezone.utc))
            for b in boxes:
                if any(w in power.get(b["id"].lower(), "") for w in ("deallocat", "stopp")):
                    b["state"] = "stopped"
                    b["stopped"] = min(b["labels"].get(EXPIRES_TAG) or now, now)
        if not want:  # every VM the login can see: the rest are foreign (read only)
            mine = {str(g.get("name", "")).lower() for g in groups if ours(g)}  # deleting ones too
            for v in self.az("vm", "list", "--query", "[].{rg:resourceGroup, name:name}") or []:
                if str(v.get("rg", "")).lower() not in mine:
                    boxes.append({"id": f"{v.get('rg')}/{v.get('name')}", "labels": {}, "created": "", "state": ""})
        return {"boxes": boxes}

    # ------------------------------------------------------------ snapshots

    def snap_image(self, name: str, kind: str = "image") -> dict:
        """The snapshot's gallery image version, checked ready (Succeeded); kind image when gone or not ready."""
        g = self.snap_group(name, kind)
        if g is None:
            raise ProviderError(f"snapshot {name} not found", "image")
        img = self.az(*GALLERY_VERSION, "show", "-g", name, *GALLERY_IDS, check=False)
        if not img:
            raise ProviderError(f"snapshot {name} has no image (its save failed or is still running)", "image")
        st = str(img.get("provisioningState") or "")
        if st != "Succeeded":
            raise ProviderError(f"snapshot {name} is {st.lower() or 'unknown'}, not ready", "image")
        return {**img, "tags": g.get("tags") or {}}

    def snap_source(self, name: str) -> dict:
        """A create's "from": the image version id, its region, the snapshotted OS disk size and security type."""
        img = self.snap_image(name)
        osd = (img.get("storageProfile") or {}).get("osDiskImage") or {}
        return {
            "image": str(img["id"]),
            "region": str(img.get("location") or ""),
            "disk_gib": int(osd.get("sizeInGb") or MIN_DISK),
            "security": str(img["tags"].get(SECURITY_TAG) or ""),
        }

    def snap_state(self, name: str) -> str:
        """active (the image version made: the group is tagged ready from then on), saving, failed or gone."""
        g = self.snap_group(name, "image")
        if g is None:
            return "gone"
        if (g.get("tags") or {}).get(STATE_TAG) == "ready":
            return "active"
        img = self.az(*GALLERY_VERSION, "show", "-g", name, *GALLERY_IDS, check=False)
        st = str((img or {}).get("provisioningState") or "")
        if st == "Succeeded":
            self.az("group", "update", "-n", name, "--set", f"tags.{STATE_TAG}=ready", json_out=False, check=False)
            return "active"
        return "failed" if st in ("Failed", "Canceled") else "saving"

    def wait_snapshot(self, name: str) -> dict:
        """The wait form: until the image version is made (options.snapshot_wait_s, 3600), else an error."""
        deadline = time.time() + float(self.config.get("snapshot_wait_s") or 3600)
        while True:
            st = self.snap_state(name)
            if st == "active":
                return {"snapshot": name, "ready": True}
            if st != "saving":
                raise ProviderError(f"snapshot {name} is {st}: it never got saved", "image")
            if time.time() > deadline:
                raise ProviderError(f"snapshot {name} is still saving after snapshot_wait_s", "outage")
            self.sleep(10)

    def op_snapshot(self, req: dict) -> dict:
        """Pack /work, incremental OS disk snapshot, gallery image version. The one-call shape waits for the image;
        start answers once the disk snapshot is taken (the box may then go) with ready false while the image
        version is made; the wait form ({"id","snapshot"}) waits for it."""
        if req.get("snapshot") and not req.get("start"):
            return self.wait_snapshot(str(req["snapshot"]))
        rg = str(req["id"])
        if self._info(rg).get("os") == "windows":
            raise ProviderError(f"azure: box {rg} is a Windows box; snapshots are Linux only", "unsupported")
        self.live(rg)
        vm = self.az("vm", "show", "-g", rg, "-n", rg) or {}
        osd = (vm.get("storageProfile") or {}).get("osDisk") or {}
        if osd.get("diffDiskSettings"):
            raise ProviderError(
                f"azure: box {rg} has an ephemeral OS disk (os_disk ephemeral), which cannot be snapshotted; "
                "snapshots need a managed OS disk (work_disk local keeps /work on the fast disk)",
                "unsupported",
            )
        disk_id = str((osd.get("managedDisk") or {}).get("id") or "")
        if not disk_id:
            raise ProviderError(f"azure: box {rg} has no managed OS disk to snapshot", "other")
        disk = self.az("disk", "show", "--ids", disk_id) or {}
        if str((disk.get("supportedCapabilities") or {}).get("architecture") or "x64").lower() == "arm64":
            raise ProviderError("azure: snapshots of arm64 boxes are not supported here", "unsupported")
        region = str(vm.get("location") or disk.get("location") or "")
        security = str((vm.get("securityProfile") or {}).get("securityType") or "")
        name = io.snap_name(io.labels_of(req), req.get("tail"))
        code, so, err = self.on_box(rg, lambda s: s.run(PACK_WORK, float(self.config.get("pack_wait_s") or 3600)))
        if code != 0:
            raise ProviderError(
                keys.scrub(f"azure {rg}: packing /work for the snapshot failed (exit {code}): {err.decode()[-300:]}"),
                "other",
            )
        packed = b"packed" in so
        lab = io.labels_of(req)
        extra = {str(k): str(v) for k, v in (self.config.get("tags") or {}).items()}
        tags = [
            f"{tag_key(k)}={tag_value(v)}"
            for k, v in {
                **extra,
                MARK_LABEL: "1",
                KIND_TAG: "snapshot",
                "install": lab.get("install", ""),
                "folder": lab.get("folder", ""),
                "tail": name.rsplit("-", 1)[-1],
                f"{LABEL}-box": rg,
                SECURITY_TAG: security,
            }.items()
        ]
        tags.append(f"{LABEL}-created={iso(datetime.now(timezone.utc))}")
        # v7 sizes boot from NVMe only: the image must say its OS takes NVMe (a gallery feature; a plain managed
        # image cannot, and such a size refuses it). A Trusted Launch box's image must allow Trusted Launch.
        features = ["DiskControllerTypes=SCSI,NVMe"]
        if security == "TrustedLaunch":
            features.append("SecurityType=TrustedLaunchSupported")
        try:
            self.az("group", "create", "-n", name, "-l", region, "--tags", *tags, json_out=False)
            try:
                snap = self.az(
                    "snapshot", "create", "-g", name, "-n", "disk", "-l", region, "--source", disk_id,
                    "--incremental", "true", "--tags", *tags,
                )  # fmt: skip
                if packed:  # the tar is in the snapshot now (point in time): free the OS disk (best effort)
                    packed = False
                    self.ssh(rg).run(f"sudo -n rm -f {WORK_TAR}", 120)
                self.az("sig", "create", "-g", name, "-r", GALLERY_IDS[1], "-l", region, "--tags", *tags)
                self.az(
                    "sig", "image-definition", "create", "-g", name, "-r", GALLERY_IDS[1], "-i", GALLERY_IDS[3],
                    "-l", region, "--os-type", "Linux", "--os-state", "Generalized",
                    "--hyper-v-generation", str(disk.get("hyperVGeneration") or "V2"),
                    "-p", LABEL, "-f", "snapshot", "-s", name.rsplit("-", 1)[-1], "--features", " ".join(features),
                    "--tags", *tags,
                )  # fmt: skip
                self.az(
                    *GALLERY_VERSION, "create", "-g", name, *GALLERY_IDS, "-l", region, "--os-snapshot",
                    str(snap["id"]), "--target-regions", region, "--replica-count", "1",
                    "--storage-account-type", str(self.config.get("snapshot_storage") or "Premium_LRS"),
                    "--replication-mode", str(self.config.get("snapshot_replication") or "Shallow"),
                    "--tags", *tags, *(["--no-wait"] if req.get("start") else []),
                    timeout=float(self.config.get("snapshot_wait_s") or 3600),
                )  # fmt: skip
                if req.get("start"):
                    return {"snapshot": name, "ready": False}
                self.az("group", "update", "-n", name, "--set", f"tags.{STATE_TAG}=ready", json_out=False)
            except BaseException as e:
                R.cleanup_failed_create(lambda: self.op_drop_snapshot({"snapshot": name}), name, e, sleep=self.sleep)
                raise
        finally:
            if packed:  # the save failed before the disk snapshot: free the OS disk (best effort)
                self.ssh(rg).run(f"sudo -n rm -f {WORK_TAR}", 120)
        return {"snapshot": name, "ready": True}

    def op_drop_snapshot(self, req: dict) -> dict:
        name = str(req["snapshot"])
        if self.snap_group(name) is not None:  # refuses a group that is not one of our snapshots
            self.az("group", "delete", "-n", name, "--yes", "--no-wait", json_out=False)
        return {}

    def list_snapshots(self, want: dict) -> dict:
        """Our snapshot groups, filtered on the install and folder labels asked for (8 characters ride in the
        name). active once the image version is made (the group is then tagged ready), else saving or failed."""
        groups = [
            g
            for g in self.az("group", "list", "--tag", f"{KIND_TAG}=snapshot") or []
            if ours(g) and is_snap(g) and (g.get("properties") or {}).get("provisioningState") != "Deleting"
        ]
        if not groups:
            return {"snapshots": []}
        out = []
        for g in groups:
            labels, created = io.snap_labels(str(g["name"]))
            if not labels or any(want.get(k) and io._id8(want[k]) != labels[k] for k in ("install", "folder")):
                continue
            st = "active" if (g.get("tags") or {}).get(STATE_TAG) == "ready" else self.snap_state(str(g["name"]))
            out.append(
                {
                    "name": g["name"],
                    "created": (g.get("tags") or {}).get(f"{LABEL}-created") or created,
                    "state": st,
                    "labels": labels,
                }
            )
        return {"snapshots": out}


def _last_error(text: str) -> str:
    """az can hide the real create error behind 'content already consumed': dig out its messages."""
    msgs = re.findall(r'"message":\s*"([^"]{10,400})"', text) + re.findall(r"Message: (.{10,400})", text)
    seen = []
    for m in msgs:
        if m not in seen and "already consumed" not in m and "was not found" not in m:
            seen.append(m)
    if seen:
        return " | ".join(seen[-3:])
    lines = [x for x in text.strip().splitlines() if x.strip() and not x.startswith(("DEBUG", "INFO", "urllib3"))]
    return (lines[-1] if lines else text.strip())[-600:]
