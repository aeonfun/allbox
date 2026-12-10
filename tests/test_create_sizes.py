"""Every provider's create answer carries whole sizes as ints: a host decoding them into int fields (nimrod's Go
side) rejects 2.0."""

from __future__ import annotations

import json

import pytest

from allbox.contract import whole_sizes
from allbox.plugin import ExternalProvider
from allbox.registry import BUILTINS, builtin_class


@pytest.mark.parametrize("name", sorted(BUILTINS))
def test_builtin_create_answer_has_int_sizes(name, monkeypatch):
    cls = builtin_class(name)
    p = cls(secret="", config={"platform": "v1"} if name == "daytona" else {})
    answer = {"id": "b1", "cpu": 2.0, "mem_gib": 4.0, "disk_gib": 10.0, "host": "h"}
    monkeypatch.setattr(type(p), "op_create", lambda self, req: dict(answer))
    out = p.call("create", {})
    assert json.dumps(out) == '{"id": "b1", "cpu": 2, "mem_gib": 4, "disk_gib": 10, "host": "h"}'


def test_whole_sizes_keeps_part_sizes_and_other_keys():
    out = whole_sizes({"id": "b", "cpu": 0.5, "mem_gib": 1.5, "disk_gib": 0, "rate_usd_h": 2.0})
    assert out == {"id": "b", "cpu": 0.5, "mem_gib": 1.5, "disk_gib": 0, "rate_usd_h": 2.0}
    assert isinstance(out["rate_usd_h"], float)


def test_external_plugin_create_answer_has_int_sizes(monkeypatch):
    p = ExternalProvider.__new__(ExternalProvider)
    monkeypatch.setattr(ExternalProvider, "_run", lambda self, op, req: {"id": "x", "cpu": 1.0, "mem_gib": 0.5})
    assert json.dumps(p.call("create", {})) == '{"id": "x", "cpu": 1, "mem_gib": 0.5}'
    assert p.call("list", {}) == {"id": "x", "cpu": 1.0, "mem_gib": 0.5}
