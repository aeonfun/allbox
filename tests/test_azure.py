"""Offline tests for the azure provider: the az CLI and ssh are faked."""

from __future__ import annotations

import json
import os

import pytest

from allbox import keys
from allbox.contract import ProviderError
from allbox.core import Client
from allbox.guard import CostRefused
from allbox.ledger import Ledger
from allbox.providers import azure as A
from allbox.registry import Registry

LABELS = {"allbox": "1", "allbox-owner": "0123456789abcdef", "allbox-ref": "fedcba9876543210", "team": "x"}
SECRET = "azure-leaked-token-abcdefgh123"


def _opt(args: list[str], name: str) -> str:
    return args[args.index(name) + 1]


def _tags(args: list[str]) -> dict:
    out = {}
    if "--tags" not in args:
        return out
    for t in args[args.index("--tags") + 1 :]:
        if t.startswith("--"):
            break
        k, _, v = t.partition("=")
        out[k] = v
    return out


class FakeAz:
    """A tiny Azure: resource groups with tags, NSG rules, VMs. Records every argv in order."""

    def __init__(self):
        self.groups: dict[str, dict] = {}
        self.rules: dict[str, list[dict]] = {}
        self.vms: dict[str, dict] = {}
        self.calls: list[list[str]] = []
        self.refuse_regions: set[str] = set()
        self.fail_ssh_ready = False
        self.fail_delete = 0
        self.stderr_extra = ""
        self.envs: list = []
        self.deploy_fail: dict[str, list | None] = {}
        self.images: dict[str, dict] = {}
        self.disk_arch = "x64"
        self.fail_image = False
        self.packed = True
        self.fail_vm_list_d = False
        self.win_setup_out = None  # vm run-command stdout (None: WIN_READY)
        self.win_setup_err = ""  # region -> failed operations' statusMessage (None: unreadable)

    def add_group(self, name, tags=None, state="Succeeded"):
        self.groups[name] = {"name": name, "tags": tags or {}, "properties": {"provisioningState": state}}

    def cmds(self, *prefix):
        return [c for c in self.calls if c[: len(prefix)] == list(prefix)]

    def __call__(self, argv, timeout, env=None):
        assert argv[0] == "az" and "--only-show-errors" in argv
        self.envs.append(env)
        args = argv[1 : argv.index("--only-show-errors")]
        self.calls.append(args)
        head = " ".join(args[:3])

        def ok(obj=None, tsv=None):
            return 0, (tsv if tsv is not None else json.dumps(obj) if obj is not None else ""), ""

        def nf(what):
            return (
                3,
                "",
                f"ERROR: (ResourceGroupNotFound) Resource group '{what}' could not be found. {self.stderr_extra}",
            )

        if head.startswith("group create"):
            self.add_group(_opt(args, "-n"), _tags(args))
            self.groups[_opt(args, "-n")]["location"] = _opt(args, "-l")
            return ok(tsv="")
        if head.startswith("group show"):
            g = self.groups.get(_opt(args, "-n"))
            return ok(g) if g else nf(_opt(args, "-n"))
        if head.startswith("group exists"):
            return ok(tsv="true" if _opt(args, "-n") in self.groups else "false")
        if head.startswith("group delete"):
            if self.fail_delete:
                self.fail_delete -= 1
                return 1, "", "ERROR: (InternalServerError) try later"
            self.groups[_opt(args, "-n")]["properties"]["provisioningState"] = "Deleting"
            return ok(tsv="")
        if head.startswith("group update"):
            k, _, v = _opt(args, "--set").partition("=")
            self.groups[_opt(args, "-n")]["tags"][k.removeprefix("tags.")] = v
            return ok(tsv="")
        if head.startswith("role assignment create"):
            return ok(tsv="")
        if head.startswith("group list"):
            k, _, v = _opt(args, "--tag").partition("=")
            return ok([g for g in self.groups.values() if g["tags"].get(k) == v])
        if head == "deployment group list":
            ops = self.groups[_opt(args, "-g")].get("deploy_ops")
            if ops is None:
                return 1, "", "ERROR: (AuthorizationFailed) no read on deployments"
            return ok(["vm_deploy_x"])
        if head == "deployment operation group":
            ops = self.groups[_opt(args, "-g")]["deploy_ops"]
            return ok(
                [{"properties": {"provisioningState": "Succeeded", "statusMessage": None}}]
                + [{"properties": {"provisioningState": "Failed", "statusMessage": m}} for m in ops]
            )
        if head == "network nsg create":
            self.rules[_opt(args, "-n")] = []
            return ok(tsv="")
        if head == "network nsg rule":
            nsg = _opt(args, "--nsg-name")
            rs = [r for r in self.rules[nsg] if r["name"] != _opt(args, "-n")]
            rs.append({"name": _opt(args, "-n"), "args": args})
            self.rules[nsg] = rs
            return ok(tsv="")
        if head.startswith("vm create"):
            region = _opt(args, "-l")
            if region in self.deploy_fail:
                rg = _opt(args, "-g")
                self.groups[rg]["deploy_ops"] = self.deploy_fail[region]
                return (
                    1,
                    "",
                    'ERROR: {"status":"Failed","error":{"code":"DeploymentFailed","message":'
                    '"At least one resource deployment operation failed. Please list deployment operations for '
                    'details."}}',
                )
            if region in self.refuse_regions:
                return 1, "", "ERROR: (SkuNotAvailable) The requested size is not available in location " + region
            rg = _opt(args, "-g")
            assert self.groups[rg]["location"] == region
            self.vms[rg] = {"rg": rg, "name": _opt(args, "-n"), "args": args}
            return ok({"publicIpAddress": "203.0.113.5"})
        if head.startswith("vm show"):
            if "--query" not in args:  # the whole VM (snapshot reads its OS disk)
                v = self.vms[_opt(args, "-g")]
                osd = {"managedDisk": {"id": f"/sub/rg/{v['rg']}/disks/osdisk"}}
                if "--ephemeral-os-disk" in v["args"]:
                    osd = {"diffDiskSettings": {"option": "Local"}}
                sec = {"securityType": "TrustedLaunch"} if "--security-type" not in v["args"] else {}
                return ok(
                    {
                        "location": self.groups[v["rg"]]["location"],
                        "storageProfile": {"osDisk": osd},
                        "securityProfile": sec,
                    }
                )
            if "powerState" in args:
                return ok(tsv=self.vms[_opt(args, "-g")].get("power", "VM running"))
            return ok(tsv="203.0.113.5")
        if head == "vm run-command invoke":
            self.vms[_opt(args, "-g")]["setup"] = _opt(args, "--scripts")
            out = self.win_setup_out if self.win_setup_out is not None else A.WIN_READY + "\n"
            return ok(
                {
                    "value": [
                        {"code": "ComponentStatus/StdOut/succeeded", "message": out},
                        {"code": "ComponentStatus/StdErr/succeeded", "message": self.win_setup_err},
                    ]
                }
            )
        if head.startswith("vm start"):
            self.vms[_opt(args, "-g")]["power"] = "VM running"
            return ok(tsv="")
        if head.startswith("vm auto-shutdown"):
            self.vms[_opt(args, "-g")]["shutdown"] = None if "--off" in args else _opt(args, "--time")
            return ok(tsv="")
        if head == "disk show --ids":
            return ok({"hyperVGeneration": "V2", "supportedCapabilities": {"architecture": self.disk_arch}})
        if head == "snapshot create -g":
            self.groups[_opt(args, "-g")]["snapshot"] = args
            return ok({"id": f"/sub/rg/{_opt(args, '-g')}/snapshots/disk"})
        if head in ("sig create -g", "sig image-definition create"):
            self.groups[_opt(args, "-g")][args[1]] = args
            return ok({})
        if head == "sig image-version create":
            if self.fail_image:
                return 1, "", "ERROR: (InternalServerError) image failed"
            rg = _opt(args, "-g")
            self.images[rg] = {
                "id": f"/sub/rg/{rg}/galleries/allbox_snap/images/image/versions/1.0.0",
                "location": _opt(args, "-l"),
                "provisioningState": "Succeeded",
                "storageProfile": {"osDiskImage": {"sizeInGb": 128}},
                "args": args,
            }
            return ok(self.images[rg])
        if head == "sig image-version show":
            img = self.images.get(_opt(args, "-g"))
            return ok(img) if img else (3, "", "ERROR: (ResourceNotFound) image was not found")
        if head.startswith("vm list"):
            if "-d" in args and self.fail_vm_list_d:
                return 1, "", "ERROR: Target: resourceId"
            if "-d" in args:
                return ok([{"rg": v["rg"], "power": v.get("power", "VM running")} for v in self.vms.values()])
            return ok([{"rg": v["rg"], "name": v["name"]} for v in self.vms.values()])
        return 2, "", f"fake az: no route for {args}"


class SshLog:
    def __init__(self, az: FakeAz):
        self.az = az
        self.calls: list[list[str]] = []
        self.stdins: list = []

    def __call__(self, argv, timeout, on_output=None, stdin=None, stdout_file=None):
        self.calls.append(argv)
        self.stdins.append(stdin)
        if "cloud-init" in argv[-1] and self.az.fail_ssh_ready:
            return 1, b"", b"broken image"
        if "mountpoint -q /work; then t=" in argv[-1]:  # PACK_WORK
            return 0, (b"packed\n" if self.az.packed else b""), b""
        rg = next((v for v in self.az.vms if "deallocated" in str(self.az.vms[v].get("power"))), None)
        if rg:
            return 255, b"", b"ssh: connect to host 203.0.113.5 port 22: Connection timed out"
        return 0, b"hi\n", b""


def _fake_key(provider, box):
    from allbox.providers._remote import safe_name, state

    d = state(provider) / "keys" / safe_name(box)
    d.mkdir(parents=True, exist_ok=True)
    k = d / "id_ed25519"
    k.write_text("PRIVATE")
    (d / "id_ed25519.pub").write_text("ssh-ed25519 AAAA test")
    return k


@pytest.fixture
def az(monkeypatch):
    fake = FakeAz()
    monkeypatch.setattr(A.AzureProvider, "runner", staticmethod(fake))
    monkeypatch.setattr(A.AzureProvider, "ssh_runner", staticmethod(SshLog(fake)))
    monkeypatch.setattr(A.AzureProvider, "sleep", staticmethod(lambda s: None))
    monkeypatch.setattr(A.R, "my_ip", lambda urls=None: "198.51.100.7")
    monkeypatch.setattr(A.R, "box_key", _fake_key)
    monkeypatch.delenv("AZURE_SUBSCRIPTION_ID", raising=False)
    return fake


@pytest.fixture
def prov(az):
    return A.AzureProvider(config={})


def test_create_group_per_box_tags_nsg_before_vm_and_shutdown(prov, az):
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "network": "open", "life_s": 1800, "labels": LABELS})
    rg = out["id"]
    assert rg.startswith("allbox-") and len(rg) == len("allbox-") + 10
    assert out == {"id": rg, "cpu": 1, "mem_gib": 2, "disk_gib": 32, "host": "203.0.113.5", "rate_usd_h": 0.0605}
    g = az.groups[rg]
    assert g["tags"]["allbox"] == "1" and g["tags"]["allbox-ref"] == LABELS["allbox-ref"]
    assert g["tags"]["team"] == "x" and "allbox-created" in g["tags"]
    order = [" ".join(c[:4]) for c in az.calls]
    assert order.index("network nsg create -g") < order.index(f"vm create -g {rg}")
    vm = az.vms[rg]["args"]
    assert _opt(vm, "--size") == "Standard_F1als_v7"  # cheapest that fits
    assert _opt(vm, "--nsg") == rg + "NSG" and _tags(vm)["allbox"] == "1"
    # SSH only from this machine
    (ssh,) = az.rules[rg + "NSG"]
    assert _opt(ssh["args"], "--source-address-prefixes") == "198.51.100.7/32"
    assert _opt(ssh["args"], "--destination-port-ranges") == "22"
    assert "shutdown" in az.vms[rg]  # auto-shutdown set
    assert az.cmds("vm", "auto-shutdown")


def test_network_none_deny_rules_exist_before_vm(prov, az):
    out = prov.call("create", {"cpu": 2, "mem_gib": 4, "network": "none", "labels": LABELS})
    rg = out["id"]
    names = [c[c.index("-n") + 1] for c in az.calls if c[:4] == ["network", "nsg", "rule", "create"]]
    assert names == ["ssh-from-allbox", "no-dns-out", "no-internet-out"]
    rules = {r["name"]: r["args"] for r in az.rules[rg + "NSG"]}
    for name, dest in (("no-dns-out", "AzurePlatformDNS"), ("no-internet-out", "Internet")):
        a = rules[name]
        assert _opt(a, "--direction") == "Outbound" and _opt(a, "--access") == "Deny"
        assert _opt(a, "--destination-address-prefixes") == dest
    last_rule = max(i for i, c in enumerate(az.calls) if c[:3] == ["network", "nsg", "rule"])
    vm_at = next(i for i, c in enumerate(az.calls) if c[:2] == ["vm", "create"])
    assert last_rule < vm_at


def test_package_mode_and_bad_arch_refused(prov, az):
    for req in ({"network": "package"}, {"arch": "riscv"}):
        with pytest.raises(ProviderError) as ei:
            prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS, **req})
        assert ei.value.kind == "unsupported"
    with pytest.raises(ProviderError) as ei:  # not one of our snapshot names: refused before any box
        prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS, "from": "snap"})
    assert ei.value.kind == "image" and not az.cmds("group", "create")
    assert az.calls == []


def test_arm64_and_size_table(prov):
    assert prov.pick_size(2, 4, "arm64")["name"] == "Standard_D2pls_v6"
    assert prov.pick_size(64, 300, "x64")["name"] == "Standard_E64as_v7"
    with pytest.raises(ProviderError) as ei:
        prov.pick_size(128, 1, "x64")
    assert ei.value.kind == "size"


def test_region_fallback_cleans_up_refused_region(az):
    az.refuse_regions = {"eastus"}
    p = A.AzureProvider(config={"regions": ["eastus", "westus2"]})
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert az.groups[out["id"]]["location"] == "westus2"
    states = {n: g["properties"]["provisioningState"] for n, g in az.groups.items()}
    assert sorted(states.values()) == ["Deleting", "Succeeded"]  # the eastus group was deleted


def test_failed_create_deletes_its_group(prov, az):
    az.fail_ssh_ready = True
    with pytest.raises(ProviderError):
        prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    (g,) = az.groups.values()
    assert g["properties"]["provisioningState"] == "Deleting"


def test_refuses_foreign_and_untagged_groups(prov, az):
    az.add_group("prod-workloads", {"owner": "someone"})
    az.add_group("allbox-untagged", {})
    az.add_group("allbox-wrongtag", {"allbox": "0"})
    for rg in ("prod-workloads", "allbox-untagged", "allbox-wrongtag", "allbox-../x"):
        for op in ("destroy", "exec", "extend"):
            with pytest.raises(ProviderError) as ei:
                prov.call(op, {"id": rg, "cmd": "true", "life_s": 60})
            assert "refused" in str(ei.value)
    assert az.cmds("group", "delete") == []
    # a group not named allbox-* is refused before any az call
    assert all(c[3] != "prod-workloads" for c in az.calls if len(c) > 3)
    assert {g["properties"]["provisioningState"] for g in az.groups.values()} == {"Succeeded"}


def test_destroy_gone_and_deleting_are_success(prov, az):
    assert prov.call("destroy", {"id": "allbox-0000000000"}) == {}
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert prov.call("destroy", {"id": out["id"]}) == {}
    assert prov.call("destroy", {"id": out["id"]}) == {}  # Deleting counts as gone
    assert len(az.cmds("group", "delete")) == 1


def test_list_filters_on_tags_and_marks_foreign_vms(prov, az):
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    az.vms["prod-rg"] = {"rg": "prod-rg", "name": "prod-vm"}
    az.add_group("allbox-other", {"allbox": "1", "allbox-ref": "zzz"})
    mine = prov.call("list", {"labels": {"allbox-ref": LABELS["allbox-ref"]}})["boxes"]
    assert [b["id"] for b in mine] == [out["id"]] and mine[0]["labels"]["allbox-owner"] == LABELS["allbox-owner"]
    assert _opt(az.cmds("group", "list")[0], "--tag") == f"allbox-ref={LABELS['allbox-ref']}"
    every = prov.call("list", {})["boxes"]
    ids = {b["id"]: b["labels"] for b in every}
    assert ids["prod-rg/prod-vm"] == {}  # foreign: no labels, so the core shows it read-only
    assert out["id"] in ids and "allbox-other" in ids
    # a box being deleted is neither listed as ours nor as a foreign VM (az upper-cases its group)
    prov.call("destroy", {"id": out["id"]})
    az.vms[out["id"]]["rg"] = out["id"].upper()
    ids = {b["id"] for b in prov.call("list", {})["boxes"]}
    assert ids == {"allbox-other", "prod-rg/prod-vm"}


def test_exec_moves_ssh_rule_when_ip_changes(prov, az):
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    prov._ip = "192.0.2.44"
    r = prov.call("exec", {"id": out["id"], "cmd": "echo hi", "env": {"A": "b c"}, "timeout_s": 30})
    assert r["exit"] == 0 and r["stdout"] == "hi\n"
    (ssh,) = az.rules[out["id"] + "NSG"]
    assert _opt(ssh["args"], "--source-address-prefixes") == "192.0.2.44/32"
    remote = prov.ssh_runner.calls[-1]
    assert remote[-2] == "azureuser@203.0.113.5" and remote[-1].startswith("timeout -k 10 30 bash -lc ")


def test_extend_sets_new_shutdown(prov, az):
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    n = len(az.cmds("vm", "auto-shutdown"))
    assert prov.call("extend", {"id": out["id"], "life_s": 7200}) == {}
    assert len(az.cmds("vm", "auto-shutdown")) == n + 1 and az.vms[out["id"]]["shutdown"]
    # a longer window or a kept box: the daily schedule is turned off, never left to kill the run
    for life in (3 * 86400, 0):
        prov.call("extend", {"id": out["id"], "life_s": life})
        assert az.vms[out["id"]]["shutdown"] is None and "--off" in az.cmds("vm", "auto-shutdown")[-1]


def test_long_and_kept_boxes_get_no_auto_shutdown(prov, az):
    for life in (2 * 86400, 0):
        out = prov.call("create", {"cpu": 1, "mem_gib": 1, "life_s": life, "labels": LABELS})
        assert "shutdown" not in az.vms[out["id"]]
    assert az.cmds("vm", "auto-shutdown") == []


def test_exec_starts_a_deallocated_box(prov, az):
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    az.vms[out["id"]]["power"] = "VM deallocated"
    r = prov.call("exec", {"id": out["id"], "cmd": "echo hi", "env": {"TOKEN": "s3cret"}})
    assert r["exit"] == 0 and az.cmds("vm", "start")
    assert all("s3cret" not in " ".join(c) for c in prov.ssh_runner.calls)  # env only on stdin
    assert prov.ssh_runner.stdins[-1] == b"export TOKEN=s3cret\n"


def _unreachable(log):
    """An ssh runner that cannot connect (as a deallocated VM, a lost route or a moved IP), counting calls."""

    def run(argv, timeout, on_output=None, stdin=None, stdout_file=None):
        log.append(argv[-1])
        return 255, b"", b"ssh: connect to host 203.0.113.5 port 22: Connection timed out"

    return run


def test_ops_skip_az_while_the_live_check_is_fresh(prov, az, tmp_path):
    # nimrod runs thousands of execs per box: each one reading the group (az group show, ~0.7 s) was most of
    # an exec's time. The create's check counts; then az runs again only after LIVE_CHECK_S
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    rg = out["id"]
    az.calls.clear()
    (tmp_path / "in").write_text("x")
    for _ in range(3):
        assert prov.call("exec", {"id": rg, "cmd": "true"})["exit"] == 0
    prov.call("put", {"id": rg, "local": str(tmp_path / "in"), "remote": "/work/in"})
    with pytest.raises(ProviderError):  # the fake ssh writes no archive; the az calls are what counts
        prov.call("get", {"id": rg, "remote": "/work/in", "local": str(tmp_path / "back")})
    assert az.calls == []
    # a new process (no IP known yet) trusts the record too, with no IP lookup
    fresh = A.AzureProvider(config={})
    fresh.call("exec", {"id": rg, "cmd": "true"})
    assert az.calls == [] and fresh._ip is None
    # the window over: one live check, saved, then fast again
    prov._save(rg, live_at=prov._info(rg)["live_at"] - A.LIVE_CHECK_S - 1)
    prov.call("exec", {"id": rg, "cmd": "true"})
    prov.call("exec", {"id": rg, "cmd": "true"})
    assert [c[:2] for c in az.calls] == [["group", "show"]]
    # live_check_s 0: every op reads the group, as before
    every = A.AzureProvider(config={"live_check_s": 0})
    az.calls.clear()
    every.call("exec", {"id": rg, "cmd": "true"})
    every.call("exec", {"id": rg, "cmd": "true"})
    assert [c[:2] for c in az.calls] == [["group", "show"]] * 2


def test_cached_op_that_cannot_connect_checks_the_group_first(prov, az):
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    rg = out["id"]
    seen = []
    prov.ssh_runner = _unreachable(seen)
    # a group retagged as not ours: refused, never retried
    az.groups[rg]["tags"] = {"owner": "someone"}
    with pytest.raises(ProviderError) as ei:
        prov.call("exec", {"id": rg, "cmd": "true"})
    assert "refused" in str(ei.value) and len(seen) == 1 and az.cmds("vm", "start") == []
    # the refusal dropped the cached check: the next op reads the group before any ssh
    with pytest.raises(ProviderError) as ei:
        prov.call("exec", {"id": rg, "cmd": "true"})
    assert "refused" in str(ei.value) and len(seen) == 1
    # a group deleted (or being deleted): gone
    az.groups[rg]["tags"] = dict(LABELS)
    prov._save(rg, live_at=A.time.time())
    az.groups[rg]["properties"]["provisioningState"] = "Deleting"
    with pytest.raises(ProviderError) as ei:
        prov.call("exec", {"id": rg, "cmd": "true"})
    assert ei.value.kind == "gone" and len(seen) == 2
    # ours and running, ssh still down: the ssh error, and the command is not sent twice
    az.groups[rg]["properties"]["provisioningState"] = "Succeeded"
    prov._save(rg, live_at=A.time.time())
    with pytest.raises(ProviderError) as ei:
        prov.call("exec", {"id": rg, "cmd": "true"})
    assert ei.value.kind == "outage" and len(seen) == 3 and az.cmds("group", "show")


def test_cached_op_moves_the_ssh_rule_when_it_cannot_connect(az, monkeypatch):
    # this machine's IP moved since the last check: the NSG drops ssh. The fallback check moves the rule and
    # runs the op once more (the first ssh never connected)
    p = A.AzureProvider(config={})
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    rg = out["id"]
    q = A.AzureProvider(config={})  # a later process: its IP is not known until the fallback looks it up
    seen = []
    ok = q.ssh_runner

    def moved(argv, timeout, on_output=None, stdin=None, stdout_file=None):
        rules = az.rules[rg + "NSG"]
        if any(_opt(r["args"], "--source-address-prefixes") == "192.0.2.44/32" for r in rules):
            return ok(argv, timeout, on_output, stdin, stdout_file)
        seen.append(argv[-1])
        return 255, b"", b"ssh: connect to host 203.0.113.5 port 22: Connection timed out"

    q.ssh_runner = moved
    monkeypatch.setattr(A.R, "my_ip", lambda urls=None: "192.0.2.44")
    assert q.call("exec", {"id": rg, "cmd": "echo hi"})["stdout"] == "hi\n"
    assert len(seen) == 1 and q._info(rg)["ssh_ip"] == "192.0.2.44"


def test_cached_work_disk_local_box_found_deallocated_is_gone(az):
    p = A.AzureProvider(config={"work_disk": "local"})
    out = p.call("create", {"cpu": 4, "mem_gib": 8, "disk_gib": 64, "life_s": 1800, "labels": LABELS})
    assert p.checked(out["id"])
    az.vms[out["id"]]["power"] = "VM deallocated"
    az.calls.clear()
    with pytest.raises(ProviderError) as ei:
        p.call("exec", {"id": out["id"], "cmd": "echo hi"})
    assert ei.value.kind == "gone" and "wiped" in str(ei.value) and az.cmds("vm", "start") == []
    assert az.cmds("group", "show")  # the live check ran before the power check


def test_failed_create_cleanup_failing_raises_with_group(prov, az):
    az.fail_ssh_ready = True
    az.fail_delete = 99
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    (rg,) = az.groups
    assert ei.value.box_id == rg and len(az.cmds("group", "delete")) == 3  # tried again before giving up


def test_refused_region_cleanup_failing_stops_with_group(az):
    az.refuse_regions = {"eastus"}
    az.fail_delete = 99
    p = A.AzureProvider(config={"regions": ["eastus", "westus2"]})
    with pytest.raises(ProviderError) as ei:
        p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    (rg,) = az.groups  # westus2 never tried: the eastus group is the one to delete later
    assert ei.value.box_id == rg


def test_put_get_5mb_through_local_ssh(prov, az, tmp_path, monkeypatch):
    import hashlib

    from tests.test_remote_ssh import install_fake_ssh

    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    install_fake_ssh(tmp_path, monkeypatch)
    prov.ssh_runner = None
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "big.bin").write_bytes(os.urandom(5_300_000))
    box = tmp_path / "box" / "in"
    prov.call("put", {"id": out["id"], "local": str(tmp_path / "in"), "remote": str(box)})
    prov.call("get", {"id": out["id"], "remote": str(box), "local": str(tmp_path / "back")})
    a, b = (hashlib.sha256((d / "big.bin").read_bytes()).digest() for d in (tmp_path / "in", tmp_path / "back"))
    assert a == b


def test_errors_scrubbed_and_kinded(prov, az):
    keys.remember(SECRET)
    az.stderr_extra = f"token {SECRET}"

    # group show fails while group exists says true (a race): the error is az's own words, scrubbed
    def lying(argv, timeout):
        args = argv[1 : argv.index("--only-show-errors")]
        if args[:2] == ["group", "exists"]:
            return 0, "true", ""
        return az(argv, timeout)

    prov.runner = lying
    with pytest.raises(ProviderError) as ei:
        prov.call("destroy", {"id": "allbox-1111111111"})
    assert SECRET not in str(ei.value) and ei.value.kind == "gone"
    assert A.az_kind("Please run 'az login' to setup account.") == "auth"
    assert A.az_kind("(QuotaExceeded) Operation results in exceeding approved Total Regional Cores quota") == "quota"
    assert A.az_kind("(AllocationFailed) no capacity") == "outage"


def test_subscription_option_passed(az):
    p = A.AzureProvider(config={"subscription": "sub-123"})
    argv = []
    p.runner = lambda a, t: (argv.append(a), (0, "[]", ""))[1]
    p.call("list", {"labels": {"allbox-ref": "r"}})
    assert argv[0][-2:] == ["--subscription", "sub-123"]


def test_cost_cap_refuses_before_any_az_call(az, tmp_path):
    c = Client(registry=Registry(cfg={}, scan_path=False), ledger=Ledger(tmp_path / "state" / "ledger.jsonl"))
    with pytest.raises(CostRefused) as ei:
        c.create(provider="azure", cpu=64, mem_gib=512, ttl_min=600)
    assert "--max-usd" in str(ei.value)
    assert az.calls == []


# ---- myapp adapter parity


def test_az_kind_parity_words():
    assert A.az_kind("ERROR: (SubscriptionNotFound) x") == "credit"
    assert A.az_kind("this is a disabled subscription") == "credit"
    assert A.az_kind("(InvalidParameter) bad size") == "size"
    assert A.az_kind("connection reset by peer") == "outage"
    text = '"message": "The Resource x was not found here" "message": "Real create error: SkuNotAvailable"'
    assert A._last_error(text) == "Real create error: SkuNotAvailable"


def test_prebuilt_maps_to_image_unless_image_or_from(az):
    p = A.AzureProvider(config={"prebuilt": {"lean": "/subscriptions/s/images/lean"}})
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS, "prebuilt": "lean"})
    assert _opt(az.vms[out["id"]]["args"], "--image") == "/subscriptions/s/images/lean"
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS, "prebuilt": "other"})
    assert _opt(az.vms[out["id"]]["args"], "--image") == A.IMAGES["x64"]  # not mapped: plain box
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS, "prebuilt": "lean", "image": "Img:x:y:z"})
    assert _opt(az.vms[out["id"]]["args"], "--image") == "Img:x:y:z"


def test_plugin_create_without_mark_label_still_passes_the_guard(prov, az):
    # allbox.plugin callers send their own labels, not core's owner labels: the provider marks the box itself
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "network": "open", "labels": {"team": "x", "allbox": "0"}})
    rg = out["id"]
    assert az.groups[rg]["tags"]["allbox"] == "1" and _tags(az.vms[rg]["args"])["allbox"] == "1"
    assert A.ours(az.groups[rg]) and prov.group(rg)["name"] == rg
    assert prov.call("exec", {"id": rg, "cmd": "true"})["exit"] == 0


def test_extra_tags_expiry_and_cleaner_grant(az, tmp_path):
    rec = tmp_path / "cleaner.json"
    rec.write_text(json.dumps({"principal_id": "pid", "role_id": "rid", "subscription": "sub1"}))
    p = A.AzureProvider(config={"tags": {"created-by": "tool-azure"}, "cleaner": str(rec), "subscription": "sub1"})
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS, "life_s": 600})
    tags = az.groups[out["id"]]["tags"]
    assert tags["created-by"] == "tool-azure" and tags["allbox-expires"].endswith("Z")
    (grant,) = az.cmds("role", "assignment", "create")
    assert _opt(grant, "--scope") == f"/subscriptions/sub1/resourceGroups/{out['id']}"
    assert _opt(grant, "--role") == "rid" and _opt(grant, "--assignee-object-id") == "pid"
    # a group order: grant right after the group, before the VM
    order = [" ".join(c[:3]) for c in az.calls]
    assert order.index("role assignment create") < order.index("vm create -g")
    # another subscription, "off", or no record: no grant
    for cfg in ({"cleaner": str(rec), "subscription": "sub2"}, {"cleaner": "off"}, {}):
        az.calls.clear()
        A.AzureProvider(config=cfg).call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
        assert not az.cmds("role", "assignment", "create")


def test_config_dir_sets_azure_config_dir(az, tmp_path):
    p = A.AzureProvider(config={"config_dir": str(tmp_path / "azcfg")})
    p.call("list", {"labels": {"allbox-ref": "nope"}})
    assert az.envs[-1]["AZURE_CONFIG_DIR"] == str(tmp_path / "azcfg")
    A.AzureProvider(config={}).call("list", {"labels": {"allbox-ref": "nope"}})
    assert az.envs[-1] is None


def test_list_marks_deallocated_box_stopped_and_snapshots_empty(prov, az):
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS, "life_s": 600})
    (b,) = prov.call("list", {"labels": {"team": "x"}})["boxes"]
    assert b["state"] == "ready" and "stopped" not in b
    az.vms[out["id"]]["power"] = "VM deallocated"
    (b,) = prov.call("list", {"labels": {"team": "x"}})["boxes"]
    assert b["state"] == "stopped" and b["stopped"] < b["labels"]["allbox-expires"]  # now: before the expiry
    az.groups[out["id"]]["tags"]["allbox-expires"] = "2020-01-01T00:00:00Z"
    (b,) = prov.call("list", {"labels": {"team": "x"}})["boxes"]
    assert b["stopped"] == "2020-01-01T00:00:00Z"  # stopped at its expiry (auto-shutdown), not now
    assert prov.call("list", {"snapshots": True, "labels": {"team": "x"}}) == {"snapshots": []}  # none made yet


def test_extend_moves_expiry_tag(prov, az):
    out = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS, "life_s": 600})
    before = az.groups[out["id"]]["tags"]["allbox-expires"]
    prov.call("extend", {"id": out["id"], "life_s": 7200})
    assert az.groups[out["id"]]["tags"]["allbox-expires"] > before
    prov.call("extend", {"id": out["id"], "life_s": 0})
    assert az.groups[out["id"]]["tags"]["allbox-expires"] == ""


def test_ready_cmd_matches_whole_hostname(prov, az):
    prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    ready = next(c[-1] for c in A.AzureProvider.ssh_runner.calls if "cloud-init" in c[-1])
    assert "awk -v h=" in ready and "grep -qw" not in ready


QUOTA_OP = {
    "status": "Failed",
    "error": {
        "code": "QuotaExceeded",
        "message": "Operation could not be completed as it results in exceeding approved standardDASv7Family "
        "Cores quota. Current Limit: 200, Current Usage: 200",
    },
}


def test_deployment_failed_reads_inner_quota_and_tries_next_region(az):
    az.deploy_fail = {"eastus": [QUOTA_OP]}
    p = A.AzureProvider(config={"regions": ["eastus", "eastus2"]})
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert az.groups[out["id"]]["location"] == "eastus2"
    (failed,) = [g for g in az.groups.values() if g["location"] == "eastus"]
    assert failed["properties"]["provisioningState"] == "Deleting"  # the eastus attempt was cleaned up
    # the inner details were read before the group was deleted
    order = [" ".join(c[:3]) for c in az.calls]
    assert order.index("deployment operation group") < order.index("group delete -n")


def test_deployment_failed_inner_string_status_message_and_nested_details(az):
    nested = {"error": {"code": "DeploymentFailed", "details": [{"code": "SkuNotAvailable", "message": "no D2als"}]}}
    az.deploy_fail = {"eastus": [json.dumps(nested)]}
    p = A.AzureProvider(config={"regions": ["eastus", "centralus"]})
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert az.groups[out["id"]]["location"] == "centralus"


def test_deployment_failed_all_regions_reports_inner_quota(az):
    az.deploy_fail = {"eastus": [QUOTA_OP], "eastus2": [QUOTA_OP]}
    p = A.AzureProvider(config={"regions": ["eastus", "eastus2"]})
    with pytest.raises(ProviderError) as ei:
        p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert ei.value.kind == "quota" and "QuotaExceeded" in str(ei.value)
    assert all(g["properties"]["provisioningState"] == "Deleting" for g in az.groups.values())


def test_deployment_failed_inner_not_regional_raises_at_once(az):
    bad = {"error": {"code": "InvalidParameter", "message": "The value of parameter imageReference is invalid"}}
    az.deploy_fail = {"eastus": [bad]}
    p = A.AzureProvider(config={"regions": ["eastus", "eastus2"]})
    with pytest.raises(ProviderError) as ei:
        p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert "InvalidParameter" in str(ei.value) and ei.value.kind == "size"
    (g,) = az.groups.values()  # eastus2 never tried, the eastus group cleaned up
    assert g["location"] == "eastus" and g["properties"]["provisioningState"] == "Deleting"


def test_deployment_failed_unreadable_details_falls_back_to_next_region(az):
    az.deploy_fail = {"eastus": None}
    p = A.AzureProvider(config={"regions": ["eastus", "eastus2"]})
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert az.groups[out["id"]]["location"] == "eastus2"
    assert len(az.cmds("group", "delete")) == 1


def test_deployment_failed_cleanup_failing_stops_with_group(az):
    az.deploy_fail = {"eastus": [QUOTA_OP]}
    az.fail_delete = 99
    p = A.AzureProvider(config={"regions": ["eastus", "eastus2"]})
    with pytest.raises(ProviderError) as ei:
        p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    (rg,) = az.groups
    assert ei.value.box_id == rg and "QuotaExceeded" in str(ei.value)


def test_deployment_failed_inner_cores_quota_wording_tries_next_region(az):
    # feedback #591: a cores quota worded without "QuotaExceeded" still counts as region refused
    op = {
        "error": {
            "code": "OperationNotAllowed",
            "message": "Operation could not be completed: cores limit 200 of 200 reached for Total Regional quota",
        }
    }
    az.deploy_fail = {"eastus": [op]}
    p = A.AzureProvider(config={"regions": ["eastus", "eastus2", "centralus"]})
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert az.groups[out["id"]]["location"] == "eastus2"


def test_every_region_refused_says_no_box_left(az):
    az.refuse_regions = {"eastus", "westus2"}
    p = A.AzureProvider(config={"regions": ["eastus", "westus2"]})
    with pytest.raises(ProviderError) as ei:
        p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert ei.value.no_box and not ei.value.box_id  # so a routed create may try the next provider


def test_default_os_disk_is_managed_storage_sku(prov, az):
    out = prov.call("create", {"cpu": 4, "mem_gib": 16, "labels": LABELS})
    vm = az.vms[out["id"]]["args"]
    assert _opt(vm, "--storage-sku") == "StandardSSD_LRS" and "--ephemeral-os-disk" not in vm
    assert _opt(vm, "--size") == "Standard_D4as_v7"


def test_ephemeral_os_disk_on_local_nvme_no_auto_shutdown(az):
    p = A.AzureProvider(config={"os_disk": "ephemeral"})
    out = p.call("create", {"cpu": 4, "mem_gib": 16, "disk_gib": 100, "life_s": 1800, "labels": LABELS})
    vm = az.vms[out["id"]]["args"]
    assert _opt(vm, "--size") == "Standard_D4ads_v7" and out["rate_usd_h"] == 0.228
    assert _opt(vm, "--ephemeral-os-disk") == "true" and _opt(vm, "--ephemeral-os-disk-placement") == "NvmeDisk"
    assert _opt(vm, "--os-disk-caching") == "ReadOnly" and "--storage-sku" not in vm
    assert _opt(vm, "--os-disk-size-gb") == "100"
    # cannot be deallocated: no schedule at create or extend (the reaper ends it)
    assert az.cmds("vm", "auto-shutdown") == []
    p.call("extend", {"id": out["id"], "life_s": 3600})
    assert az.cmds("vm", "auto-shutdown") == []


def test_ephemeral_needs_a_local_disk_big_enough(az):
    p = A.AzureProvider(config={"os_disk": "ephemeral"})
    assert p.pick_size(4, 16, "x64", 300)["name"] == "Standard_D8ads_v7"  # D4ads has 220 GiB of NVMe
    own = A.AzureProvider(config={"os_disk": "ephemeral", "sizes": A.SIZES})  # no local_gib: none fit
    with pytest.raises(ProviderError) as ei:
        own.pick_size(4, 16, "x64")
    assert ei.value.kind == "size" and "local disk" in str(ei.value)
    with pytest.raises(ProviderError) as ei:
        p.call("create", {"cpu": 4, "mem_gib": 16, "disk_gib": 5000, "labels": LABELS})
    assert ei.value.kind == "size" and az.calls == []


def test_bad_os_disk_refused_before_any_call(az):
    p = A.AzureProvider(config={"os_disk": "ramdisk"})
    with pytest.raises(ProviderError) as ei:
        p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert ei.value.kind == "bad_request" and az.calls == []


def test_work_disk_local_mounts_nvme_at_work_and_keeps_managed_os(az):
    p = A.AzureProvider(config={"work_disk": "local", "storage": "Premium_LRS"})
    out = p.call("create", {"cpu": 4, "mem_gib": 8, "disk_gib": 64, "life_s": 1800, "labels": LABELS})
    vm = az.vms[out["id"]]["args"]
    assert _opt(vm, "--size") == "Standard_D4ads_v7" and _opt(vm, "--storage-sku") == "Premium_LRS"
    assert "--ephemeral-os-disk" not in vm
    ready = p.ssh_runner.calls[-1][-1]
    assert "NVMe Direct Disk" in ready and "mkfs.ext4" in ready and "mount -o noatime" in ready
    assert A.R.MKWORK not in ready
    assert az.cmds("vm", "auto-shutdown")  # a managed OS disk can still be deallocated at the TTL
    # a stop that keeps the VM allocated keeps the NVMe: the start mounts /work on it again
    az.vms[out["id"]]["power"] = "VM stopped"
    assert p.start_if_stopped(out["id"]) is True
    assert "NVMe Direct Disk" in p.ssh_runner.calls[-1][-1]


def test_work_disk_local_deallocated_box_is_gone(az):
    # a deallocate wiped the local NVMe (/work): exec raises kind gone so the caller makes a fresh box,
    # and the VM is not started again to hand back an empty /work
    p = A.AzureProvider(config={"work_disk": "local"})
    out = p.call("create", {"cpu": 4, "mem_gib": 8, "disk_gib": 64, "life_s": 1800, "labels": LABELS})
    az.vms[out["id"]]["power"] = "VM deallocated"
    az.calls.clear()
    with pytest.raises(ProviderError) as ei:
        p.call("exec", {"id": out["id"], "cmd": "echo hi"})
    assert ei.value.kind == "gone" and "wiped" in str(ei.value)
    assert az.cmds("vm", "start") == []
    with pytest.raises(ProviderError) as ei:
        p.start_if_stopped(out["id"])
    assert ei.value.kind == "gone"


def test_work_disk_local_ops_check_work_is_still_the_nvme_mount(az, tmp_path):
    # a VM moved to another host (service healing) boots with a blank NVMe: /work is a bare OS disk folder,
    # so every op checks the mount in the same ssh call and a lost one is kind gone, never a run on the OS disk
    p = A.AzureProvider(config={"work_disk": "local"})
    out = p.call("create", {"cpu": 4, "mem_gib": 8, "disk_gib": 64, "life_s": 1800, "labels": LABELS})
    assert A.WORK_GUARD not in p.ssh_runner.calls[-1][-1]  # the create's mount step is not guarded
    (tmp_path / "in").write_text("x")
    p.call("exec", {"id": out["id"], "cmd": "echo hi", "timeout_s": 30})
    p.call("put", {"id": out["id"], "local": str(tmp_path / "in"), "remote": "/work/in"})
    remotes = [c[-1] for c in p.ssh_runner.calls[-2:]]
    assert remotes[0][len(A.WORK_GUARD) :].startswith("timeout -k 10 30 bash -lc ")
    log, seen = p.ssh_runner, []
    lost = (A.R.GUARD_EXIT, b"", f"{A.R.GUARD_MARK} /work is no longer its local NVMe disk\n".encode())
    p.ssh_runner = lambda argv, timeout, on_output=None, stdin=None, stdout_file=None: seen.append(argv[-1]) or lost
    for op, req in (
        ("exec", {"cmd": "echo hi"}),
        ("put", {"local": str(tmp_path / "in"), "remote": "/work/in"}),
        ("get", {"remote": "/work/in", "local": str(tmp_path / "back2")}),
    ):
        with pytest.raises(ProviderError) as ei:
            p.call(op, {"id": out["id"], **req})
        assert ei.value.kind == "gone" and "no longer its local NVMe" in str(ei.value)
    assert len(seen) == 3 and az.cmds("vm", "start") == []
    assert all(r.startswith(A.WORK_GUARD) and "mountpoint -q /work" in r for r in remotes + seen)
    # the command's own exit 197 (no guard line on stderr) is just its exit code
    p.ssh_runner = lambda argv, timeout, on_output=None, stdin=None, stdout_file=None: (197, b"", b"boom\n")
    assert p.call("exec", {"id": out["id"], "cmd": "exit 197"})["exit"] == 197
    # a box with /work on the OS disk is not guarded
    p.ssh_runner = log
    q = A.AzureProvider(config={})
    b = q.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    q.call("exec", {"id": b["id"], "cmd": "echo hi"})
    assert "mountpoint" not in q.ssh_runner.calls[-1][-1]


def test_work_disk_default_is_a_folder_and_conflicts_refused(az):
    p = A.AzureProvider(config={})
    out = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
    assert A.R.MKWORK in p.ssh_runner.calls[-1][-1]
    az.vms[out["id"]]["power"] = "VM deallocated"
    p.start_if_stopped(out["id"])
    assert "NVMe Direct Disk" not in p.ssh_runner.calls[-1][-1]
    az.calls.clear()
    for cfg in ({"work_disk": "local", "os_disk": "ephemeral"}, {"work_disk": "tmpfs"}):
        with pytest.raises(ProviderError) as ei:
            A.AzureProvider(config=cfg).call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})
        assert ei.value.kind == "bad_request"
    assert az.calls == []


SNAP_LABELS = {"install": "0123456789abcdef", "folder": "allbox"}


def _snap(p, az, rg, tail="0badc0de"):
    return p.call("snapshot", {"id": rg, "labels": SNAP_LABELS, "tail": tail})["snapshot"]


def test_snapshot_packs_work_snapshots_disk_and_makes_image(az):
    p = A.AzureProvider(config={"work_disk": "local", "storage": "Premium_LRS", "tags": {"budget": "b"}})
    rg = p.call("create", {"cpu": 4, "mem_gib": 8, "labels": LABELS})["id"]
    p.ssh_runner.calls.clear()
    out = p.call("snapshot", {"id": rg, "labels": SNAP_LABELS, "tail": "0badc0de"})
    name = out["snapshot"]
    assert out["ready"] is True and name.startswith("allbox-snap-01234567-allbox00-") and name.endswith("-0badc0de")
    g = az.groups[name]
    assert g["location"] == "eastus" and g["tags"]["allbox-kind"] == "snapshot" and g["tags"]["allbox"] == "1"
    assert g["tags"]["budget"] == "b" and g["tags"]["allbox-box"] == rg
    snap = g["snapshot"]
    assert _opt(snap, "--source") == f"/sub/rg/{rg}/disks/osdisk" and _opt(snap, "--incremental") == "true"
    img = az.images[name]["args"]
    assert _opt(img, "--os-snapshot").endswith("/snapshots/disk") and _opt(img, "-e") == "1.0.0"
    assert _opt(img, "--storage-account-type") == "Premium_LRS" and _opt(img, "--replication-mode") == "Shallow"
    d = g["image-definition"]
    assert _opt(d, "--hyper-v-generation") == "V2" and _opt(d, "--os-state") == "Generalized"
    # v7 sizes boot from NVMe only; the box was Trusted Launch
    assert _opt(d, "--features") == "DiskControllerTypes=SCSI,NVMe SecurityType=TrustedLaunchSupported"
    assert g["tags"]["allbox-state"] == "ready" and g["tags"]["allbox-security"] == "TrustedLaunch"
    # /work packed (and synced) before the disk is captured, the tar removed after
    cmds = [c[-1] for c in p.ssh_runner.calls]
    # (the pack runs as an op: behind the /work mount guard; the cleanup after is plain)
    assert cmds[0] == A.WORK_GUARD + A.PACK_WORK and "sync" in A.PACK_WORK
    assert cmds[-1] == f"sudo -n rm -f {A.WORK_TAR}"
    order = [" ".join(c[:3]) for c in az.calls]
    assert order.index("snapshot create -g") < order.index("sig image-definition create")
    assert order.index("sig image-definition create") < order.index("sig image-version create")
    # the wait form reads the image back
    assert p.call("snapshot", {"id": rg, "snapshot": name}) == {"snapshot": name, "ready": True}


def test_snapshot_group_is_not_a_box_and_is_listed_as_snapshot(prov, az):
    rg = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    name = _snap(prov, az, rg)
    assert [b["id"] for b in prov.call("list", {})["boxes"]] == [rg]
    (s,) = prov.call("list", {"snapshots": True, "labels": {"install": SNAP_LABELS["install"]}})["snapshots"]
    assert s["name"] == name and s["state"] == "active" and s["labels"]["tail"] == "0badc0de"
    assert prov.call("list", {"snapshots": True, "labels": {"install": "ffffffffffff"}})["snapshots"] == []
    az.groups[name]["tags"].pop("allbox-state")  # the image version is still being made
    az.images[name]["provisioningState"] = "Creating"
    (s,) = prov.call("list", {"snapshots": True, "labels": {}})["snapshots"]
    assert s["state"] == "saving"
    for op in ("exec", "destroy"):  # box ops refuse a snapshot group
        with pytest.raises(ProviderError, match="snapshot, not a box"):
            prov.call(op, {"id": name, "cmd": "true"})


def test_snapshot_refuses_ephemeral_os_disk_and_arm64(az):
    p = A.AzureProvider(config={"os_disk": "ephemeral"})
    rg = p.call("create", {"cpu": 4, "mem_gib": 8, "labels": LABELS})["id"]
    with pytest.raises(ProviderError, match="ephemeral OS disk") as ei:
        _snap(p, az, rg)
    assert ei.value.kind == "unsupported" and not az.cmds("snapshot", "create")
    p = A.AzureProvider(config={})
    rg = p.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    az.disk_arch = "Arm64"
    with pytest.raises(ProviderError, match="arm64") as ei:
        _snap(p, az, rg)
    assert ei.value.kind == "unsupported"


def test_snapshot_failed_image_drops_its_group_and_tar(prov, az):
    rg = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    az.fail_image = True
    with pytest.raises(ProviderError, match="image failed"):
        _snap(prov, az, rg)
    (name,) = [n for n in az.groups if n.startswith("allbox-snap-")]
    assert az.groups[name]["properties"]["provisioningState"] == "Deleting"
    assert prov.ssh_runner.calls[-1][-1] == f"sudo -n rm -f {A.WORK_TAR}"


def test_create_from_snapshot_new_key_only_work_restored_in_its_region(az):
    p = A.AzureProvider(config={"work_disk": "local", "regions": ["westus", "eastus"]})
    rg = p.call("create", {"cpu": 4, "mem_gib": 8, "labels": LABELS})["id"]
    assert az.groups[rg]["location"] == "westus"
    name = _snap(p, az, rg)
    az.calls.clear()
    out = p.call("create", {"cpu": 4, "mem_gib": 8, "disk_gib": 40, "labels": LABELS, "from": name})
    new = out["id"]
    vm = az.vms[new]["args"]
    assert _opt(vm, "--image") == f"/sub/rg/{name}/galleries/allbox_snap/images/image/versions/1.0.0"
    assert _opt(vm, "-l") == "westus" and _opt(vm, "--security-type") == "TrustedLaunch"
    assert out["disk_gib"] == 128  # at least the snapshotted disk
    assert az.groups[new]["tags"]["allbox-from"] == name
    ready = p.ssh_runner.calls[-1][-1]
    assert ready.startswith("printf '%s\\n' 'ssh-ed25519 AAAA test' > ~/.ssh/authorized_keys.new")
    assert "mv ~/.ssh/authorized_keys.new ~/.ssh/authorized_keys" in ready
    assert ready.index("NVMe Direct Disk") < ready.index(A.UNPACK_WORK)
    # the restored /work is the new NVMe mount: the ready step (not guarded) mounts it, then ops pass the guard
    assert A.WORK_GUARD not in ready and ready.index(A.MOUNT_LOCAL_WORK) < ready.index(A.UNPACK_WORK)
    assert p.call("exec", {"id": new, "cmd": "ls /work"})["exit"] == 0
    assert p.ssh_runner.calls[-1][-1].startswith(A.WORK_GUARD)
    # gone or not ready: kind image, no box made
    az.images[name]["provisioningState"] = "Creating"
    az.calls.clear()
    with pytest.raises(ProviderError, match="not ready") as ei:
        p.call("create", {"cpu": 4, "mem_gib": 8, "labels": LABELS, "from": name})
    assert ei.value.kind == "image" and not az.cmds("group", "create")


def test_restore_of_a_plain_work_folder_onto_a_local_nvme_box_keeps_its_files(az, tmp_path):
    # a snapshot of a work_disk "" box keeps /work as a folder on the OS disk (PACK_WORK packs only a mount).
    # Restored on a work_disk local box, the NVMe mount would hide it: the folder is moved aside before the
    # mount and copied onto it after
    src = A.AzureProvider(config={})
    rg = src.call("create", {"cpu": 4, "mem_gib": 8, "labels": LABELS})["id"]
    name = _snap(src, az, rg)
    p = A.AzureProvider(config={"work_disk": "local"})
    p.call("create", {"cpu": 4, "mem_gib": 8, "disk_gib": 40, "labels": LABELS, "from": name})
    ready = p.ssh_runner.calls[-1][-1]
    i = ready.index(A.SAVE_WORK_FOLDER)
    assert i < ready.index(A.MOUNT_LOCAL_WORK) < ready.index(A.UNPACK_WORK)
    # a plain create and a restore onto a folder /work do not move /work
    plain = A.AzureProvider(config={"work_disk": "local"})
    plain.call("create", {"cpu": 4, "mem_gib": 8, "labels": LABELS})
    assert A.SAVE_WORK_FOLDER not in plain.ssh_runner.calls[-1][-1]
    src.call("create", {"cpu": 4, "mem_gib": 8, "labels": LABELS, "from": name})
    assert A.SAVE_WORK_FOLDER not in src.ssh_runner.calls[-1][-1]
    # the shell itself, on local folders: sudo off, paths under tmp, the NVMe "mount" a fresh empty folder
    root = tmp_path / "root"
    work = root / "work"
    (work / "sub").mkdir(parents=True)
    (work / "sub" / "a.txt").write_text("kept")
    (work / ".hidden").write_text("dot")

    def local(cmd):
        cmd = cmd.replace("sudo -n ", "").replace(A.WORK_FOLDER, "@F@").replace(A.WORK_TAR, "@T@")
        cmd = cmd.replace("/var/lib/allbox", str(root / "var")).replace("/work", str(work))
        return cmd.replace("@F@", str(root / "var" / "work.folder")).replace("@T@", str(root / "var" / "work.tar"))

    mount = f"mkdir -p {work}; touch {root}/mounted; "
    stub = f'mountpoint() {{ [ -e {root}/mounted ] && [ "$2" = {work} ]; }}; '
    script = stub + local(A.SAVE_WORK_FOLDER) + mount + local(A.SAVE_WORK_FOLDER) + local(A.UNPACK_WORK)
    r = __import__("subprocess").run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert (work / "sub" / "a.txt").read_text() == "kept" and (work / ".hidden").read_text() == "dot"
    assert not (root / "var" / "work.folder").exists()


def test_drop_snapshot_guarded_and_gone_is_success(prov, az):
    rg = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    name = _snap(prov, az, rg)
    for bad in (rg, "allbox-snap-foreign"):
        if bad == "allbox-snap-foreign":
            az.add_group(bad, {"allbox": "1"})  # ours by mark but not a snapshot
        with pytest.raises(ProviderError, match="refused"):
            prov.call("drop_snapshot", {"snapshot": bad})
    assert prov.call("drop_snapshot", {"snapshot": name}) == {}
    assert az.groups[name]["properties"]["provisioningState"] == "Deleting"
    assert prov.call("drop_snapshot", {"snapshot": name}) == {}  # already going: success
    assert prov.call("drop_snapshot", {"snapshot": "allbox-snap-01234567-allbox00-00000000-00000000"}) == {}


def test_snapshot_start_answers_after_the_disk_snapshot_and_wait_form_polls(prov, az):
    rg = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    prov.ssh_runner.calls.clear()
    out = prov.call("snapshot", {"id": rg, "labels": SNAP_LABELS, "tail": "0badc0de", "start": True})
    name = out["snapshot"]
    assert out["ready"] is False and "--no-wait" in az.images[name]["args"]
    assert "allbox-state" not in az.groups[name]["tags"]
    # the tar went right after the disk snapshot, before the gallery steps
    rm_at = next(i for i, c in enumerate(prov.ssh_runner.calls) if c[-1] == f"sudo -n rm -f {A.WORK_TAR}")
    assert rm_at == 1
    az.images[name]["provisioningState"] = "Creating"
    (s,) = prov.call("list", {"snapshots": True, "labels": {}})["snapshots"]
    assert s["state"] == "saving"
    with pytest.raises(ProviderError, match="not ready") as ei:  # a create from it fails before any box
        prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS, "from": name})
    assert ei.value.kind == "image"
    seen = []

    def tick(_s):
        seen.append(1)
        az.images[name]["provisioningState"] = "Succeeded"

    prov.sleep = tick
    assert prov.call("snapshot", {"id": rg, "snapshot": name}) == {"snapshot": name, "ready": True}
    assert seen and az.groups[name]["tags"]["allbox-state"] == "ready"
    az.images[name]["provisioningState"] = "Failed"
    az.groups[name]["tags"].pop("allbox-state")
    with pytest.raises(ProviderError, match="failed") as ei:
        prov.call("snapshot", {"id": rg, "snapshot": name})
    assert ei.value.kind == "image"


def test_list_survives_vm_list_d_failing(prov, az):
    rg = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    az.fail_vm_list_d = True
    (b,) = prov.call("list", {"labels": {"team": "x"}})["boxes"]
    assert b["id"] == rg and b["state"] == "ready"


# ------------------------------------------------------------------ Windows (options.os = windows)


def test_windows_box_password_setup_then_ssh_ready(az):
    prov = A.AzureProvider(config={"os": "windows"})
    out = prov.call("create", {"cpu": 2, "mem_gib": 8, "network": "open", "life_s": 1800, "labels": LABELS})
    rg = out["id"]
    vm = az.vms[rg]["args"]
    assert _opt(vm, "--image") == A.WIN_IMAGE
    assert "--ssh-key-values" not in vm and len(_opt(vm, "--admin-password")) >= 24
    assert _opt(vm, "--computer-name") == "ab-" + rg[len("allbox-") :] and len(_opt(vm, "--computer-name")) <= 15
    assert _opt(vm, "--os-disk-size-gb") == str(A.WIN_MIN_DISK) and out["disk_gib"] == A.WIN_MIN_DISK
    pw = A.R.box_key("azure", rg).parent / "admin_password"
    assert pw.read_text() == _opt(vm, "--admin-password") and oct(pw.stat().st_mode)[-3:] == "600"
    script = az.vms[rg]["setup"]
    assert "ssh-ed25519 AAAA test" in script and A.GIT_SHA256.upper() in script and A.WIN_READY in script
    assert "DefaultShell" in script and "C:/work /work" in script
    # Linux price + the Windows license per vCPU
    assert out["rate_usd_h"] == round(0.0908 + 2 * A.WIN_USD_VCPU_H, 4)
    # ready over ssh is a plain /work check (no cloud-init, sudo or /etc/hosts on Windows)
    ready = A.AzureProvider.ssh_runner.calls[-1][-1]
    assert ready == A.R.MKWORK and "cloud-init" not in ready
    assert prov._info(rg)["os"] == "windows"


def test_windows_network_none_denies_after_setup_before_ready(az):
    prov = A.AzureProvider(config={"os": "windows"})
    rg = prov.call("create", {"cpu": 2, "mem_gib": 4, "network": "none", "labels": LABELS})["id"]
    at = lambda pred: next(i for i, c in enumerate(az.calls) if pred(c))  # noqa: E731
    setup = at(lambda c: c[:3] == ["vm", "run-command", "invoke"])
    deny = at(lambda c: c[:4] == ["network", "nsg", "rule", "create"] and "no-internet-out" in c)
    assert at(lambda c: c[:2] == ["vm", "create"]) < setup < deny
    rules = {r["name"] for r in az.rules[rg + "NSG"]}
    assert {"no-dns-out", "no-internet-out"} <= rules


def test_windows_setup_without_ready_mark_fails_and_cleans_up(az):
    az.win_setup_out = ""
    az.win_setup_err = "Git installer sha256 mismatch"
    prov = A.AzureProvider(config={"os": "windows"})
    with pytest.raises(ProviderError) as ei:
        prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS})
    assert "sha256 mismatch" in str(ei.value)
    (rg,) = az.groups
    assert az.groups[rg]["properties"]["provisioningState"] == "Deleting"


def test_windows_refusals_before_any_az_call(az):
    for cfg, req, kind in (
        ({"os": "windows"}, {"arch": "arm64"}, "unsupported"),
        ({"os": "windows", "os_disk": "ephemeral"}, {}, "bad_request"),
        ({"os": "windows", "work_disk": "local"}, {}, "bad_request"),
        ({"os": "windows"}, {"from": "snap"}, "unsupported"),
        ({"os": "macos"}, {}, "bad_request"),
        ({"os": "windows", "git_url": "https://example.test/git.exe"}, {}, "bad_request"),
    ):
        with pytest.raises(ProviderError) as ei:
            A.AzureProvider(config=cfg).call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS, **req})
        assert ei.value.kind == kind, (cfg, req)
    assert not az.cmds("vm", "create")


def test_windows_box_snapshot_refused(az):
    prov = A.AzureProvider(config={"os": "windows"})
    rg = prov.call("create", {"cpu": 2, "mem_gib": 4, "labels": LABELS})["id"]
    with pytest.raises(ProviderError) as ei:
        prov.call("snapshot", {"id": rg, "labels": LABELS})
    assert ei.value.kind == "unsupported"


def test_linux_default_unchanged_no_run_command(prov, az):
    rg = prov.call("create", {"cpu": 1, "mem_gib": 1, "labels": LABELS})["id"]
    assert not az.cmds("vm", "run-command") and "--ssh-key-values" in az.vms[rg]["args"]
    assert prov._info(rg)["os"] == "linux"
