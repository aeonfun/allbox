from __future__ import annotations

import itertools

import pytest

from allbox.contract import Capabilities, Price, Provider, ProviderError
from allbox.core import Client
from allbox.ledger import Ledger
from allbox.registry import Registry


class FakeProvider(Provider):
    """In-memory provider. BOXES is shared across instances (like a real account)."""

    name = "fake"
    BOXES: dict[str, dict] = {}
    CALLS: list[tuple[str, dict]] = []
    _ids = itertools.count(1)
    CAPS = Capabilities(
        name="fake",
        network=["none", "package", "open"],
        arch=["x64"],
        ops=["create", "exec", "put", "get", "destroy", "list", "extend"],
        labels=True,
        native_ttl=False,
        max_cpu=8,
        max_mem_gib=16,
        max_disk_gib=50,
        max_life_s=86400,
        price=Price(vcpu_hour=0.05, gib_hour=0.01),
        key_env=["FAKE_API_KEY"],
    )

    def capabilities(self):
        return self.CAPS

    def call(self, op, req, on_output=None):
        self.CALLS.append((op, req))
        return super().call(op, req, on_output)

    def op_create(self, req):
        if req.get("image") == "boom":
            raise ProviderError(f"create failed with key {self.secret}", "other")
        bid = f"fb-{next(self._ids)}"
        self.BOXES[bid] = {"labels": dict(req.get("labels") or {}), "created": "2026-01-01T00:00:00+00:00"}
        return {"id": bid, "cpu": req["cpu"], "mem_gib": req["mem_gib"], "disk_gib": req["disk_gib"]}

    def op_exec(self, req, on_output=None):
        if req["id"] not in self.BOXES and req["id"] != "any":
            raise ProviderError("gone", "gone")
        out = f"ran: {req['cmd']}\n"
        if on_output:
            on_output("stdout", out)
        return {"exit": 3 if "fail" in req["cmd"] else 0, "stdout": out, "stderr": ""}

    def op_put(self, req):
        return {}

    def op_get(self, req):
        return {}

    def op_destroy(self, req):
        self.BOXES.pop(req["id"], None)
        return {}

    def op_extend(self, req):
        return {}

    def op_list(self, req):
        want = req.get("labels") or {}
        return {
            "boxes": [
                {"id": k, "labels": v["labels"], "created": v["created"]}
                for k, v in self.BOXES.items()
                if all(v["labels"].get(a) == b for a, b in want.items())
            ]
        }


class FakeNoLabels(FakeProvider):
    name = "fakenl"
    CAPS = Capabilities(
        name="fakenl",
        network=["open"],
        labels=False,
        max_life_s=None,
        price=Price(vcpu_hour=1.0),
        key_env=["FAKE_API_KEY"],
    )


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLBOX_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ALLBOX_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("ALLBOX_NO_REAPER", "1")
    monkeypatch.delenv("ALLBOX_MAX_USD", raising=False)
    for k in (
        "E2B_API_KEY",
        "DAYTONA_API_KEY",
        "DEPOT_TOKEN",
        "LUXOR_API_KEY",
        "NIRVANA_API_KEY",
        "DEDALUS_API_KEY",
        "PHRON_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("FAKE_API_KEY", "fake-secret-value-123")
    FakeProvider.BOXES.clear()
    FakeProvider.CALLS.clear()
    yield


@pytest.fixture
def client(tmp_path):
    reg = Registry(cfg={}, extra={"fake": FakeProvider, "fakenl": FakeNoLabels}, scan_path=False)
    return Client(registry=reg, ledger=Ledger(tmp_path / "state" / "ledger.jsonl"))
