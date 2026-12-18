"""Nirvana Labs VMs (cheapest big CPU boxes, SSH, own public IP). See docs/providers/nirvana.md.

Plain REST (stdlib urllib, no SDK) at https://api.nirvanalabs.io, key NIRVANA_API_KEY in an
`Authorization: Bearer` header (never on argv). `ssh`, `scp` and `ssh-keygen` on PATH.

- One Ubuntu VM per box, reached over SSH on its public IP as `ubuntu` (passwordless sudo).
- Size: Nirvana sells instance types (n1-highcpu-N 2 GB/vCPU, n1-standard-N 4 GB, n1-highmem-N 8 GB).
  create reads the region's types live and takes the cheapest on sale with at least the asked vCPU and
  memory; the response is the size really given. Boot disk is ABS block storage, 64 to 512 GB.
- Regions: options.regions (a list, tried in order; default [options.region], us-sva-2). A create that
  finds no type on sale that fits, or whose VM POST is refused for capacity or quota, tries the next
  region. list covers every region; destroy uses the VM's own region.
- Labels = VM tags: a marker tag `allbox`, then one tag per label `al:KEY:VALUE` (tags take letters,
  digits, - _ :, at most 63 chars), else `alx:<hex of KEY=VALUE>`. Only VMs named `allbox-*` with the
  marker tag are ever touched; destroy refuses any other VM.
- Network: open only. Nirvana firewall rules are ingress allow rules (no egress control a user can set),
  so none and package are not enforced and not declared.
- Inbound: one VPC `allbox-vpc` made on first use (it took 1 to 10 min live) and reused; per VM one
  firewall rule `<vm>-ssh`: TCP 22 from this machine's public IPv4 /32 to the VM's private IP /32.
  exec/put/get re-point that rule when this machine's IP changed. The VPC is deleted when the last VM
  in it goes (unless keep_vpc); other VPCs and rules are never touched. A file lock (STATE/providers/nirvana/vpc.lock)
  covers `VPC ready` to `VM POSTed` in create and the re-check plus delete in destroy, so two allbox
  processes on one machine never drop a VPC a create is using (not across machines sharing a project).
- A failed create deletes its VM (tried again); if that fails too, the error carries the VM id so the
  ledger keeps the row and `allbox rm` / reap delete it. A VM POST whose answer was lost is looked up by
  name for about a minute and deleted.
- Per box SSH key under STATE/providers/nirvana/keys/<vm name>/, dropped at destroy.
- No provider-side lifetime (a VM bills until deleted): the allbox reaper deletes at TTL.
- get with "file": true copies the one file with scp (SFTP; no shell or tar in the box).
- Options: region, regions, project_id, image, user, api_url, ip_urls, ready_s, vpc_wait_s, keep_vpc, prebuilt (name -> OS
  image name for a create's "prebuilt"), put_never, reaper (true: create also starts a detached local
  process that deletes the box at create start + life_s, for a caller without the allbox reaper).
- Price (cost quote API): $0.016 per vCPU hour + $0.004 per GB hour + $0.004 per public IP hour,
  $0.00013 per GB hour of ABS disk; the VPC itself about $0.0068 per hour while it exists.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.parse

from .. import LABEL
from ..contract import Capabilities, OutputFn, Price, Provider, ProviderError, need_mode
from . import _remote as R

API = "https://api.nirvanalabs.io"
PREFIX = f"{LABEL}-"
MARK = LABEL  # marker tag on every VM, rule and VPC this provider makes
TAG, TAG_HEX, MAX_TAG = "al:", "alx:", 63
VPC_NAME = f"{LABEL}-vpc"
MIN_DISK, MAX_DISK = 64, 512
GONE = ("deleted", "deleting")
REAP_OP = "_reap"


def label_tags(labels: dict) -> list[str]:
    out = []
    for k in sorted(labels):
        v = str(labels[k])
        t = f"{TAG}{k}:{v}"
        if len(t) <= MAX_TAG and re.fullmatch(r"[A-Za-z0-9_-]+", k) and re.fullmatch(r"[A-Za-z0-9_:-]*", v):
            out.append(t)
            continue
        t = TAG_HEX + f"{k}={v}".encode().hex()
        if len(t) > MAX_TAG:
            raise ProviderError(f"label {k}={v!r} is too long for a Nirvana tag", "bad_request")
        out.append(t)
    return out


def labels_of(tags: list | None) -> dict:
    out = {}
    for t in tags or []:
        t = str(t)
        if t.startswith(TAG):
            k, _, v = t[len(TAG) :].partition(":")
            out[k] = v
        elif t.startswith(TAG_HEX):
            try:
                k, _, v = bytes.fromhex(t[len(TAG_HEX) :]).decode().partition("=")
                out[k] = v
            except ValueError:
                pass
    return out


ROOM = re.compile(r"capacity|insufficient|quota|exhausted|sold out|out of stock|not available|unavailable", re.I)


def no_room(e: BaseException) -> bool:
    """A VM POST refused because the region has no room (capacity or quota), so another region may."""
    if not isinstance(e, ProviderError):
        return False
    if e.kind in ("size", "quota"):
        return True
    return e.kind in ("bad_request", "other") and bool(ROOM.search(str(e)))


def owned(v: dict) -> bool:
    return str(v.get("name", "")).startswith(PREFIX) and MARK in (v.get("tags") or [])


class NirvanaProvider(Provider):
    name = "nirvana"
    CAPS = Capabilities(
        name="nirvana",
        network=["open"],
        arch=["x64"],
        ops=["create", "exec", "put", "get", "destroy", "list", "extend"],
        docker=True,
        labels=True,
        native_ttl=False,
        # biggest on sale in us-sva-2 (2026-12-17): n1-highcpu-64 (64/128), n1-standard-64 (64/256),
        # n1-highmem-48 (48/384); the 96 and 128 vCPU types are listed but not on sale. What is on sale changes:
        # create still takes only a type on sale now (pick_type reads them live)
        max_cpu=64,
        max_mem_gib=384,
        max_disk_gib=512,
        max_life_s=None,
        key_env=["NIRVANA_API_KEY"],
        needs=["bin:ssh", "bin:ssh-keygen"],
        extra="nirvana",
        notes="No provider-side lifetime: the reaper ends boxes. SSH from this machine's IP only. "
        "Org quota is shared with your other VMs.",
        price=Price(vcpu_hour=0.016, gib_hour=0.004, disk_gib_hour=0.00013, flat_hour=0.0108),
    )

    # tests swap these
    opener = None
    sleep = staticmethod(time.sleep)
    ssh_runner = None
    POLL = 3.0

    def __init__(self, secret: str = "", config: dict | None = None):
        super().__init__(secret, config)
        self._ip: str | None = None
        self._proj: str | None = None
        self._locked = False

    def capabilities(self) -> Capabilities:
        return self.CAPS

    def call(self, op: str, req: dict, on_output: OutputFn | None = None) -> dict:
        try:
            if op == REAP_OP:  # the detached life reaper (options.reaper), not a public op
                return self._reap(req)
            return super().call(op, req, on_output)
        except Exception as e:  # noqa: BLE001 - every failure leaves with a kind and scrubbed text
            raise R.as_provider_error(e, op) from None

    # ------------------------------------------------------------ REST

    def regions(self) -> list[str]:
        """options.regions in order (create tries each), else [options.region], else [us-sva-2]."""
        rs = self.config.get("regions")
        if isinstance(rs, str):
            rs = [rs]
        out = [str(r) for r in (rs or []) if str(r).strip()]
        return out or [str(self.config.get("region") or "us-sva-2")]

    def region(self) -> str:
        return self.regions()[0]

    def keep_vpc(self, region: str) -> bool:
        """options.keep_vpc: true keeps the VPC in every region, a list keeps it in those regions only."""
        k = self.config.get("keep_vpc")
        if isinstance(k, (list, tuple)):
            return region in [str(x) for x in k]
        if isinstance(k, str):
            return k == region or k.lower() in ("1", "true", "yes")
        return bool(k)

    def api(self, method: str, path: str, body: object = None, tries: int = 3) -> dict:
        if not self.secret:
            raise ProviderError("no Nirvana key: set NIRVANA_API_KEY", "auth")
        url = str(self.config.get("api_url") or API).rstrip("/") + path
        hdr = {"Authorization": "Bearer " + self.secret}
        what = f"nirvana {method} {path.split('?')[0]}"

        def once():
            return R.http_json(method, url, hdr, body, 60, what, opener=self.opener)

        if method == "GET":  # reads are safe to send again; writes are not (a lost answer may have landed)
            return R.retry(once, waits=(2, 5)[: tries - 1], sleep=self.sleep) or {}
        return once() or {}

    def wait_op(self, op: dict, limit: float) -> None:
        end = time.time() + limit
        while True:
            st = op.get("status")
            if st == "done":
                return
            if st == "failed":
                raise ProviderError(f"nirvana {op.get('kind')} {op.get('type')} of {op.get('resource_id')} failed")
            if time.time() > end:
                raise ProviderError(f"nirvana operation {op.get('id')} still {st!r} after {limit:g}s", "outage")
            self.sleep(self.POLL)
            op = self.api("GET", "/v1/operations/" + urllib.parse.quote(str(op["id"])))

    def project(self) -> str:
        if self.config.get("project_id"):
            return str(self.config["project_id"])
        if self._proj:
            return self._proj
        items = self.api("GET", "/v1/projects?limit=100").get("items") or []
        for it in items:
            if len(items) == 1 or it.get("name") == "Default":
                self._proj = str(it["id"])
                return self._proj
        raise ProviderError(f"the key sees {len(items)} projects and none is named Default: set options.project_id")

    def paged(self, path: str, params: list[tuple]) -> list[dict]:
        out, cursor = [], ""
        for _ in range(200):
            q = list(params) + [("limit", 100)] + ([("cursor", cursor)] if cursor else [])
            page = self.api("GET", path + "?" + urllib.parse.urlencode(q))
            out += page.get("items") or []
            nxt = (page.get("pagination") or {}).get("next_cursor") or ""
            if not nxt or nxt == cursor:
                return out
            cursor = nxt
        raise ProviderError(f"nirvana list {path}: too many pages", "outage")

    def vms(self, region: str | None = None) -> list[dict]:
        """VMs of the project in region (every configured region when None)."""
        out = []
        for r in [region] if region else self.regions():
            out += [
                v
                for v in self.paged("/v1/compute/vms", [("project_id", self.project()), ("region", r)])
                if v.get("status") != "deleted"
            ]
        return out

    def get_vm(self, vid: str) -> dict:
        try:
            v = self.api("GET", "/v1/compute/vms/" + urllib.parse.quote(vid))
        except ProviderError as e:
            if getattr(e, "status", 0) in (404, 400) or e.kind == "gone":
                raise ProviderError(f"box {vid} is gone", "gone") from None
            raise
        if v.get("status") in GONE:
            raise ProviderError(f"box {vid} is gone ({v.get('status')})", "gone")
        return v

    def own_vm(self, vid: str) -> dict:
        v = self.get_vm(vid)
        if not owned(v):
            raise ProviderError(f"VM {vid} was not made by {LABEL} (name {v.get('name')!r}): not touched", "other")
        return v

    def image(self, req: dict) -> str:
        pre = R.prebuilt_ref(self.config, req)  # options.prebuilt: name -> OS image name
        if req.get("image") or pre or self.config.get("image"):
            return str(req.get("image") or pre or self.config["image"])
        items = self.api("GET", "/v1/compute/vms/os_images?limit=100").get("items") or []
        noble = sorted(str(i.get("name", "")) for i in items if str(i.get("name", "")).startswith("ubuntu-noble-"))
        if not noble:
            raise ProviderError("no ubuntu-noble OS image listed: set options.image", "image")
        return noble[-1]  # ubuntu-noble-YYYY-MM-DD, newest last

    def pick_type(self, cpu: float, mem: float, region: str | None = None) -> dict:
        region = region or self.region()
        q = urllib.parse.urlencode(
            {
                "region": region,
                "limit": 100,
                "vcpu_min": max(int(-(-cpu // 1)), 1),
                "memory_gb_min": max(int(-(-mem // 1)), 1),
            }
        )
        rows = [
            t
            for t in self.api("GET", "/v1/instance_types?" + q).get("items") or []
            if t.get("available", True) and t.get("vcpu", 0) >= cpu and t.get("memory_gb", 0) >= mem
        ]
        if not rows:
            raise ProviderError(f"no Nirvana instance type on sale in {region} has {cpu:g} vCPU and {mem:g} GB", "size")
        p = self.CAPS.price
        return min(rows, key=lambda t: (t["vcpu"] * p.vcpu_hour + t["memory_gb"] * p.gib_hour, t["name"]))

    # ------------------------------------------------------------ VPC + firewall

    def our_vpcs(self, region: str | None = None) -> list[dict]:
        q = [("project_id", self.project()), ("region", region or self.region())]
        return [
            v
            for v in self.paged("/v1/networking/vpcs", q)
            if v.get("name") == VPC_NAME and MARK in (v.get("tags") or []) and v.get("status") not in GONE
        ]

    def ensure_vpc(self, region: str | None = None) -> dict:
        """The one VPC `allbox-vpc` (tagged allbox) of the region, made on first use and reused. Never another VPC."""
        region = region or self.region()
        end = time.time() + float(self.config.get("vpc_wait_s") or 900)
        made = False
        while True:
            vs = self.our_vpcs(region)
            ready = sorted(
                (v for v in vs if v.get("status") == "ready" and (v.get("subnet") or {}).get("id")),
                key=lambda v: str(v.get("created_at", "")),
            )
            if ready:
                return ready[0]
            if not vs and not made:
                body = {
                    "name": VPC_NAME,
                    "project_id": self.project(),
                    "region": region,
                    "subnet_name": f"{LABEL}-subnet",
                    "tags": [MARK],
                }
                self.api("POST", "/v1/networking/vpcs", body)
                made = True
            elif not vs:
                raise ProviderError(f"VPC {VPC_NAME} was not made (failed or deleted)", "outage")
            if time.time() > end:
                raise ProviderError(f"VPC {VPC_NAME} still being made after the wait", "outage")
            self.sleep(self.POLL * 3)

    @contextlib.contextmanager
    def vpc_lock(self):
        """One allbox process at a time between `VPC exists` and `VM is in it` (create) or `VPC deleted`
        (destroy), so a destroy never drops the VPC a create on this machine is about to use."""
        if self._locked:  # already held by this process (a cleanup inside create): flock is not reentrant
            yield
            return
        with open(R.state(self.name) / "vpc.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self._locked = True
            try:
                yield
            finally:
                self._locked = False
                fcntl.flock(f, fcntl.LOCK_UN)

    def busy(self, vpc_id: str, region: str | None = None) -> bool:
        """A VM (of anyone) is in the VPC, or one of ours is still being made and not placed yet."""
        for v in self.vms(region or self.region()):
            if v.get("status") in GONE:
                continue
            if v.get("vpc_id") == vpc_id or (not v.get("vpc_id") and str(v.get("name", "")).startswith(PREFIX)):
                return True
        return False

    def maybe_drop_vpc(self, regions: list[str] | None = None) -> None:
        """Delete allbox-vpc once no VM (of anyone) is left in it, checked again under the VPC lock. Other
        VPCs are never touched. Option keep_vpc (true, or a list of regions): never delete it there, so the
        next create skips the 1 to 10 min VPC build (about $5 a month while it stands)."""
        regions = [r for r in (regions or self.regions()) if not self.keep_vpc(r)]
        if not regions:
            return
        ops = []
        with self.vpc_lock():
            for v in [(r, v) for r in regions for v in self.our_vpcs(r)]:
                region, v = v
                if self.busy(str(v["id"]), region):
                    continue
                path = "/v1/networking/vpcs/" + urllib.parse.quote(str(v["id"]))
                try:
                    for r in self.rules(str(v["id"])):
                        if MARK in (r.get("tags") or []) and str(r.get("name", "")).startswith(PREFIX):
                            self.wait_op(self.api("DELETE", path + "/firewall_rules/" + str(r["id"])), 300)
                    ops.append(self.api("DELETE", path))
                except ProviderError as e:
                    if e.kind == "gone":
                        continue
                    if getattr(e, "status", 0) == 409:  # in use or busy: the next destroy tries again
                        continue
                    raise
        for op in ops:  # outside the lock: a create meanwhile makes a new VPC (this one is deleting)
            self.wait_op(op, float(self.config.get("vpc_wait_s") or 900))

    def rules(self, vpc_id: str) -> list[dict]:
        path = "/v1/networking/vpcs/" + urllib.parse.quote(vpc_id) + "/firewall_rules"
        return [r for r in self.paged(path, []) if r.get("status") not in GONE]

    def my_ip(self) -> str:
        if self._ip is None:
            self._ip = R.my_ip(self.config.get("ip_urls"), opener=self.opener)
        return self._ip

    def ensure_ssh_rule(self, v: dict) -> None:
        """TCP 22 from this machine's IP to the VM's private IP; re-pointed when this machine's IP moved."""
        src = self.my_ip() + "/32"
        vpc_id = str(v.get("vpc_id") or "")
        if not vpc_id or not v.get("private_ip"):
            raise ProviderError(f"VM {v.get('id')} has no VPC or private IP yet", "outage")
        path = "/v1/networking/vpcs/" + urllib.parse.quote(vpc_id) + "/firewall_rules"
        name = f"{v['name']}-ssh"[:60]
        mine = [r for r in self.rules(vpc_id) if r.get("name") == name and MARK in (r.get("tags") or [])]
        for r in mine:
            if r.get("source_address") == src:
                return
        if mine:
            op = self.api("PATCH", f"{path}/{mine[0]['id']}", {"source_address": src})
        else:
            op = self.api(
                "POST",
                path,
                {
                    "name": name,
                    "protocol": "tcp",
                    "source_address": src,
                    "destination_address": f"{v['private_ip']}/32",
                    "destination_ports": ["22"],
                    "tags": [MARK],
                },
            )
        self.wait_op(op, 300)

    def drop_rules(self, v: dict) -> None:
        vpc_id = str(v.get("vpc_id") or "")
        if not vpc_id:
            return
        name = f"{v['name']}-ssh"[:60]
        path = "/v1/networking/vpcs/" + urllib.parse.quote(vpc_id) + "/firewall_rules/"
        try:
            for r in self.rules(vpc_id):
                if r.get("name") == name and MARK in (r.get("tags") or []):
                    self.wait_op(self.api("DELETE", path + str(r["id"])), 300)
        except ProviderError as e:
            if e.kind != "gone":
                raise

    # ------------------------------------------------------------ ssh

    def ssh(self, v: dict) -> R.Ssh:
        if not v.get("public_ip"):
            raise ProviderError(f"box {v.get('id')} has no public IP ({v.get('status')})", "outage")
        d = R.state(self.name) / "keys" / R.safe_name(v["name"])
        return R.Ssh(
            str(self.config.get("user") or "ubuntu"),
            str(v["public_ip"]),
            R.box_key(self.name, v["name"]),
            d / "known_hosts",
            runner=self.ssh_runner,
        )

    def ready_ssh(self, vid: str) -> R.Ssh:
        v = self.own_vm(vid)
        self.ensure_ssh_rule(v)
        return self.ssh(v)

    # ------------------------------------------------------------ ops

    def op_create(self, req: dict) -> dict:
        need_mode(self.CAPS, req.get("network") or "open")
        if req.get("arch") not in (None, "", "x64"):
            raise ProviderError("nirvana has x64 boxes only", "unsupported")
        if req.get("from"):
            raise ProviderError("nirvana: snapshots are not supported here", "unsupported")
        t0 = time.time()
        labels = {str(k): str(v) for k, v in (req.get("labels") or {}).items()}
        tags = [MARK] + label_tags(labels)
        if len(tags) > 50:
            raise ProviderError("too many labels for Nirvana's 50 tags", "bad_request")
        cpu, mem = float(req.get("cpu") or 1), float(req.get("mem_gib") or 1)
        disk = min(max(int(-(-float(req.get("disk_gib") or 0) // 1)), MIN_DISK), MAX_DISK)
        image = self.image(req)
        name = PREFIX + secrets.token_hex(6)
        body = {
            "name": name,
            "project_id": self.project(),
            "os_image_name": image,
            "boot_volume": {"size": disk, "type": "abs"},
            "public_ip_enabled": True,
            "tags": tags,
        }
        try:
            t, op = self.place(body, cpu, mem)
        except BaseException:
            R.drop_box_key(self.name, name)
            raise
        vid = str(op.get("resource_id") or "")
        if not vid:
            err = ProviderError("nirvana create answered no resource_id", "outage")
            self._drop_named(name, err)
            raise err
        limit = float(self.config.get("ready_s") or 600)
        end = time.time() + limit
        try:
            self.wait_op(op, limit)
            while True:
                v = self.get_vm(vid)
                if v.get("status") == "ready" and v.get("public_ip") and v.get("private_ip"):
                    break
                if v.get("status") == "error":
                    raise ProviderError(f"VM {vid} is in error after create", "outage")
                if time.time() > end:
                    raise ProviderError(f"VM {vid} not ready with a public IP in {limit:g}s", "outage")
                self.sleep(self.POLL)
            self.ensure_ssh_rule(v)
            # cloud-init first so the first command does not race apt; then /work for the login user
            ready = (
                "cloud-init status --wait >/dev/null 2>&1; "
                "sudo -n systemctl stop unattended-upgrades >/dev/null 2>&1; " + R.MKWORK
            )
            R.wait_ssh(self.ssh(v), end, ready, sleep=self.sleep, retry_timeout=True)
            life_s = int(req.get("life_s") or 0)
            if self.config.get("reaper") and life_s > 0:
                self.start_reaper(vid, t0 + life_s)
        except BaseException as e:
            # retried; if the VM still is not deleted, the error carries its id so the ledger keeps it
            R.cleanup_failed_create(lambda: self.op_destroy({"id": vid}), vid, e, sleep=self.sleep)
            raise
        return {"id": vid, "cpu": t["vcpu"], "mem_gib": t["memory_gb"], "disk_gib": disk, "host": v["public_ip"]}

    def place(self, body: dict, cpu: float, mem: float) -> tuple[dict, dict]:
        """POST the VM in the first region (options.regions, in order) with a type on sale that fits and
        room for it. No fitting type, or a POST refused for capacity or quota: the next region. A lost
        answer (outage, rate) never moves on: the VM is looked up by name and deleted, the error raised."""
        regions, missed = self.regions(), []
        key = R.box_key(self.name, body["name"])
        for i, region in enumerate(regions):
            last = i == len(regions) - 1
            try:
                t = self.pick_type(cpu, mem, region)
            except ProviderError as e:
                if e.kind != "size":
                    raise
                missed.append(str(e))
                if last:
                    raise ProviderError("; ".join(missed), "size") from None
                continue
            body.update(region=region, instance_type=t["name"], ssh_key={"public_key": R.pub_key(key)})
            with self.vpc_lock():  # a destroy here can not drop the VPC between ensure_vpc and the VM POST
                try:
                    body["subnet_id"] = self.ensure_vpc(region)["subnet"]["id"]
                    return t, self.api("POST", "/v1/compute/vms", body)
                except BaseException as e:
                    if isinstance(e, ProviderError) and e.kind in ("outage", "rate"):
                        self._drop_named(body["name"], e)  # the answer may be lost after the VM was made
                        raise
                    if last or not no_room(e):
                        raise
                    missed.append(f"{region}: {e}")
                    body.pop("subnet_id", None)
        raise ProviderError("; ".join(missed) or "no region to try", "size")

    def _drop_named(self, name: str, err: BaseException) -> None:
        """After a VM POST whose answer was lost: look for the VM by its name for a while (it can show up
        late) and delete it. Not found: nothing was made. Found but not deleted: an error with its id."""
        waits = self.config.get("lost_waits_s") or (5, 10, 20, 30)
        for i in range(len(waits) + 1):
            try:
                found = [v for v in self.vms() if v.get("name") == name and owned(v)]
            except ProviderError:
                found = []
            if found:
                for v in found:
                    vid = str(v["id"])
                    R.cleanup_failed_create(lambda vid=vid: self.op_destroy({"id": vid}), vid, err, sleep=self.sleep)
                return
            if i < len(waits):
                self.sleep(float(waits[i]))

    spawn = staticmethod(subprocess.Popen)  # tests swap this

    def start_reaper(self, vid: str, at: float) -> None:
        """options.reaper: a detached local process (`python -m allbox.plugin nirvana _reap`, same key and
        options in its env, output to /dev/null) that deletes the box at `at` (wall clock, so a sleeping
        machine still counts). For a caller with no reaper of its own; it dies with this machine."""
        env = {**os.environ, "ALLBOX_SECRET": self.secret or "", "ALLBOX_CONFIG_JSON": json.dumps(self.config)}
        p = self.spawn(
            [sys.executable, "-m", "allbox.plugin", self.name, REAP_OP],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
        p.stdin.write(json.dumps({"id": vid, "at": at}).encode())
        p.stdin.close()

    def _reap(self, req: dict) -> dict:
        while (left := float(req["at"]) - time.time()) > 0:
            self.sleep(min(left, 60))  # short sleeps: time spent asleep (laptop lid) counts too
        try:
            self.op_destroy({"id": str(req["id"])})
        except ProviderError:
            pass  # the caller's own sweep is the backstop
        return {}

    def op_exec(self, req: dict, on_output: OutputFn | None = None) -> dict:
        return self.ready_ssh(str(req["id"])).exec(req, on_output)

    def op_put(self, req: dict) -> dict:
        if not os.path.exists(str(req["local"])):
            raise ProviderError(f"no such local path: {req['local']}", "bad_request")
        return self.ready_ssh(str(req["id"])).put(req, self.config)

    def op_get(self, req: dict) -> dict:
        s = self.ready_ssh(str(req["id"]))
        return s.get_file(req) if req.get("file") else s.get(req)

    def op_extend(self, req: dict) -> dict:
        self.own_vm(str(req["id"]))  # no native TTL: the ledger holds the new expiry, the reaper acts
        return {}

    def op_destroy(self, req: dict) -> dict:
        vid = str(req["id"])
        try:
            v = self.get_vm(vid)
        except ProviderError as e:
            if e.kind != "gone":
                raise
            self.maybe_drop_vpc()
            return {}
        here = [str(v["region"])] if v.get("region") else None  # the VM's own region (else every one)
        if not owned(v):
            raise ProviderError(f"VM {vid} was not made by {LABEL} (name {v.get('name')!r}): not deleting it")
        try:
            self.api("DELETE", "/v1/compute/vms/" + urllib.parse.quote(vid))
        except ProviderError as e:
            if e.kind != "gone" and getattr(e, "status", 0) != 409:  # 409: a delete already under way
                raise
        end = time.time() + 300
        while True:  # until the API says deleted (or 404), not just deleting: the VPC can go only then
            try:
                if self.api("GET", "/v1/compute/vms/" + urllib.parse.quote(vid)).get("status") == "deleted":
                    break
            except ProviderError as e:
                if e.kind != "gone":
                    raise
                break
            if time.time() > end:
                raise ProviderError(f"VM {vid} still being deleted after 5 minutes", "outage")
            self.sleep(self.POLL)
        self.drop_rules(v)
        R.drop_box_key(self.name, v["name"])
        self.maybe_drop_vpc(here)
        return {}

    def op_list(self, req: dict) -> dict:
        if req.get("snapshots"):
            return {"snapshots": []}  # no snapshots here
        want = {str(k): str(v) for k, v in (req.get("labels") or {}).items()}
        boxes = []
        for v in self.vms():
            if v.get("status") in GONE:
                continue
            lab = labels_of(v.get("tags")) if owned(v) else {}
            if all(lab.get(k) == x for k, x in want.items()):
                boxes.append(
                    {"id": str(v["id"]), "labels": lab, "created": v.get("created_at", ""), "state": v.get("status")}
                )
        return {"boxes": boxes}
