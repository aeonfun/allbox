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
  cleaned up and the next one tried.
- Life: an Azure auto-shutdown (deallocate) at create + life_s as a daily UTC time (so at most 24 h
  ahead) stops compute billing even when this machine is off; deletion at TTL is the allbox reaper.
- Per box SSH key under STATE/providers/azure/keys/<group>/; the box's IP is cached beside it.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone

from .. import LABEL, keys
from ..contract import Capabilities, OutputFn, Price, Provider, ProviderError, need_mode
from ..guard import MARK_LABEL
from . import _remote as R

PREFIX = f"{LABEL}-"
USER = "azureuser"
IMAGES = {
    "x64": "Canonical:ubuntu-24_04-lts:server:latest",
    "arm64": "Canonical:ubuntu-24_04-lts:server-arm64:latest",
}
MIN_DISK = 32  # the Ubuntu image's own disk is 30 GiB
DAY_S = 24 * 3600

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

# A region that refuses for one of these is skipped, not the whole create.
REGION_REFUSED = re.compile(
    r"(?i)SkuNotAvailable|AllocationFailed|OverconstrainedAllocation|ZonalAllocation|QuotaExceeded|"
    r"exceeding approved|results in exceeding|not available in location|capacity|LocationNotAvailable|"
    r"NotAvailableForSubscription"
)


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
        ("credit", ("readonlydisabledsubscription", "subscription is disabled", "spending limit")),
        ("rate", ("toomanyrequests", "throttl", "429")),
        ("quota", ("quotaexceeded", "exceeding approved", "results in exceeding", "operationnotallowed")),
        ("image", ("imagenotfound", "invalid image", "platformimagenotfound")),
        ("size", ("skunotavailable", "notavailableforsubscription")),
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


def ours(group: dict) -> bool:
    return str(group.get("name", "")).startswith(PREFIX) and (group.get("tags") or {}).get(MARK_LABEL) == "1"


def run_az(argv: list[str], timeout: float) -> tuple[int, str, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return 124, "", f"az timed out after {timeout:g}s"
    except FileNotFoundError:
        return 127, "", "the az CLI is not on PATH (install azure-cli, then az login)"
    return p.returncode, p.stdout, p.stderr


class AzError(ProviderError):
    pass


class AzureProvider(Provider):
    name = "azure"
    CAPS = Capabilities(
        name="azure",
        network=["none", "open"],
        arch=["x64", "arm64"],
        ops=["create", "exec", "put", "get", "destroy", "list", "extend"],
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
        notes="Uses your az login; subscription core quota per region applies. Auto-shutdown stops compute "
        "within a day even if the reaper never runs.",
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

    def ssh(self, rg: str) -> R.Ssh:
        info = self._info(rg)
        ip = info.get("ip")
        if not ip:
            ip = self.az("vm", "show", "-d", "-g", rg, "-n", rg, "--query", "publicIps", json_out=False)
            if not ip:
                raise ProviderError(f"box {rg} has no public IP", "outage")
            self._save(rg, ip=ip)
        d = self._box_dir(rg)
        return R.Ssh(USER, ip, R.box_key(self.name, rg), d / "known_hosts", runner=self.ssh_runner)

    def ready(self, rg: str) -> R.Ssh:
        """The box's ssh, with the SSH rule moved first when this machine's IP changed."""
        self.live(rg)
        ip = self.my_ip()
        if self._info(rg).get("ssh_ip") != ip:
            self.ssh_rule(rg, ip)
        return self.ssh(rg)

    # ------------------------------------------------------------ create

    def pick_size(self, cpu: float, mem: float, arch: str) -> dict:
        sizes = self.config.get("sizes") or SIZES
        fits = [s for s in sizes if s.get("arch", "x64") == arch and s["cpu"] >= cpu and s["mem_gib"] >= mem]
        if not fits:
            raise ProviderError(f"no Azure size in the table fits {cpu:g} vCPU / {mem:g} GiB ({arch})", "size")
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
        if req.get("from"):
            raise ProviderError("azure: snapshots are not supported here", "unsupported")
        size = self.pick_size(float(req.get("cpu") or 1), float(req.get("mem_gib") or 1), arch)
        disk = max(MIN_DISK, int(-(-float(req.get("disk_gib") or 0) // 1)))
        life_s = int(req.get("life_s") or 3600)
        ip = self.my_ip()
        labels = {str(k): str(v) for k, v in (req.get("labels") or {}).items()}
        image = req.get("image") or self.config.get("image") or IMAGES[arch]
        refused = []
        for region in self.config.get("regions") or ["eastus"]:
            try:
                rg = self._create_in(region, size, disk, image, ip, life_s, mode, labels)
            except AzError as e:
                if REGION_REFUSED.search(str(e)):
                    refused.append(f"{region}: {str(e)[:900]}")
                    continue
                raise
            return {
                "id": rg,
                "cpu": size["cpu"],
                "mem_gib": size["mem_gib"],
                "disk_gib": disk,
                "host": self._info(rg)["ip"],
            }
        kinds = [az_kind(r) for r in refused]
        kind = "quota" if "quota" in kinds else "size" if kinds and all(k == "size" for k in kinds) else "outage"
        raise ProviderError(f"no region could make a {size['name']}: " + "; ".join(refused)[-1500:], kind)

    def _create_in(self, region, size, disk, image, ip, life_s, mode, labels) -> str:
        rg = PREFIX + secrets.token_hex(5)
        created = datetime.now(timezone.utc)
        tags = [f"{tag_key(k)}={tag_value(v)}" for k, v in labels.items()]
        tags.append(f"{LABEL}-created={created.isoformat(timespec='seconds')}")
        key = R.box_key(self.name, rg)
        self.az("group", "create", "-n", rg, "-l", region, "--tags", *tags, json_out=False)
        try:
            nsg = rg + "NSG"
            # The VM is made on an NSG that already holds its rules: a none box never boots with a way out.
            self.az("network", "nsg", "create", "-g", rg, "-n", nsg, "-l", region, "--tags", *tags, json_out=False)
            self.ssh_rule(rg, ip)
            if mode == "none":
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
                "--ssh-key-values",
                str(key) + ".pub",
                "--os-disk-size-gb",
                str(disk),
                "--storage-sku",
                str(self.config.get("storage") or "StandardSSD_LRS"),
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
            self.set_shutdown(rg, life_s)
            ready = (
                # the box's own name in /etc/hosts, so sudo never waits on a DNS lookup a none box cannot make
                '{ h=$(hostname); grep -qw "$h" /etc/hosts || echo "127.0.1.1 $h" | sudo -n tee -a /etc/hosts '
                ">/dev/null; }; cloud-init status --wait >/dev/null 2>&1; "
                "sudo -n systemctl stop unattended-upgrades >/dev/null 2>&1; " + R.MKWORK
            )
            deadline = time.time() + float(self.config.get("ready_wait_s") or 420)
            R.wait_ssh(self.ssh(rg), deadline, ready, sleep=self.sleep)
        except BaseException:
            try:
                self.op_destroy({"id": rg})
            except Exception:  # noqa: BLE001 - `allbox ls` / reap find it by its ref tag
                pass
            raise
        return rg

    def set_shutdown(self, rg: str, life_s: int) -> None:
        """Daily auto-shutdown (deallocate) at create + life_s, UTC clock time, so at most a day ahead."""
        at = datetime.now(timezone.utc) + timedelta(seconds=max(300, min(life_s or DAY_S, DAY_S - 300)))
        self.az("vm", "auto-shutdown", "-g", rg, "-n", rg, "--time", at.strftime("%H%M"), json_out=False)

    # ------------------------------------------------------------ ops

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        return self.ready(str(req["id"])).exec(req, on_output)

    def op_put(self, req: dict) -> dict:
        if not os.path.exists(str(req["local"])):
            raise ProviderError(f"no such local path: {req['local']}", "bad_request")
        return self.ready(str(req["id"])).put(req)

    def op_get(self, req: dict) -> dict:
        return self.ready(str(req["id"])).get(req)

    def op_extend(self, req: dict) -> dict:
        rg = str(req["id"])
        self.live(rg)
        self.set_shutdown(rg, int(req.get("life_s") or 0))
        return {}

    def op_destroy(self, req: dict) -> dict:
        rg = str(req["id"])
        g = self.group(rg)  # refuses a group that is not ours
        if g is not None:
            self.az("group", "delete", "-n", rg, "--yes", "--no-wait", json_out=False)
        shutil.rmtree(self._box_dir(rg), ignore_errors=True)
        return {}

    def op_list(self, req: dict) -> dict:
        want = {str(k): str(v) for k, v in (req.get("labels") or {}).items()}
        args = ["group", "list"]
        ref = want.get(f"{LABEL}-ref")
        args += ["--tag", f"{LABEL}-ref={ref}"] if ref else ["--tag", f"{MARK_LABEL}=1"]
        boxes = []
        groups = self.az(*args) or []
        for g in groups:
            if not ours(g) or (g.get("properties") or {}).get("provisioningState") == "Deleting":
                continue
            tags = g.get("tags") or {}
            if all(tags.get(k) == v for k, v in want.items()):
                boxes.append(
                    {"id": g["name"], "labels": tags, "created": tags.get(f"{LABEL}-created", ""), "state": "ready"}
                )
        if not want:  # every VM the login can see: the rest are foreign (read only)
            mine = {str(g.get("name", "")).lower() for g in groups if ours(g)}  # deleting ones too
            for v in self.az("vm", "list", "--query", "[].{rg:resourceGroup, name:name}") or []:
                if str(v.get("rg", "")).lower() not in mine:
                    boxes.append({"id": f"{v.get('rg')}/{v.get('name')}", "labels": {}, "created": "", "state": ""})
        return {"boxes": boxes}


def _last_error(text: str) -> str:
    """az can hide the real create error behind 'content already consumed': dig out its messages."""
    msgs = re.findall(r'"message":\s*"([^"]{10,400})"', text) + re.findall(r"Message: (.{10,400})", text)
    seen = []
    for m in msgs:
        if m not in seen and "already consumed" not in m:
            seen.append(m)
    if seen:
        return " | ".join(seen[-3:])
    lines = [x for x in text.strip().splitlines() if x.strip() and not x.startswith(("DEBUG", "INFO", "urllib3"))]
    return (lines[-1] if lines else text.strip())[-600:]
