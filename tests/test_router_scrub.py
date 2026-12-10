from __future__ import annotations

import pytest

from allbox import keys
from allbox.contract import Capabilities, Price, ProviderError, classify
from allbox.registry import BUILTINS, Registry
from allbox.router import Candidate, Requirements, route


def caps(name, **kw):
    base = dict(
        network=["none", "package", "open"],
        arch=["x64"],
        max_cpu=8,
        max_mem_gib=8,
        max_life_s=86400,
        price=Price(vcpu_hour=0.05, gib_hour=0.01),
    )
    base.update(kw)
    return Capabilities(name=name, **base)


def builtin_cands():
    reg = Registry(cfg={}, scan_path=False)
    return [Candidate(n, reg.capabilities(n)) for n in BUILTINS]


def test_route_default_small_box_is_e2b():
    out = route(builtin_cands(), Requirements(cpu=2, mem_gib=2, network="none"))
    assert out["pick"] == "e2b"


def test_route_follows_order_and_reasons():
    out = route(builtin_cands(), Requirements(cpu=16, mem_gib=48, network="open", max_usd=100))
    names = [r["name"] for r in out["ranked"]]
    assert names[:4] == ["luxor", "nirvana", "azure", "depot"]
    why = {x["name"]: x["why"] for x in out["excluded"]}
    assert any("over its max" in w for w in why["e2b"])
    assert any("not a general box" in w for w in why["blacksmith"])
    assert "local" in why


def test_route_arm64_prefers_depot_early():
    out = route(builtin_cands(), Requirements(cpu=4, mem_gib=8, arch="arm64", max_usd=100))
    assert out["pick"] == "depot"


def test_route_over_24h_and_persistent():
    out = route(builtin_cands(), Requirements(cpu=4, mem_gib=8, ttl_min=48 * 60, max_usd=1000))
    assert out["pick"] == "nirvana"
    out = route(builtin_cands(), Requirements(cpu=2, mem_gib=4, persistent=True, max_usd=100))
    assert out["pick"] == "dedalus"


def test_route_excludes_missing_key_off_and_cost():
    cands = [
        Candidate("e2b", caps("e2b"), key_present=False),
        Candidate("daytona", caps("daytona"), off=True),
        Candidate("luxor", caps("luxor", price=Price(vcpu_hour=100))),
    ]
    out = route(cands, Requirements(cpu=1, mem_gib=1, max_usd=5))
    assert out["pick"] is None
    why = {x["name"]: " ".join(x["why"]) for x in out["excluded"]}
    assert "no key" in why["e2b"] and "off" in why["daytona"] and "cap" in why["luxor"]


def test_route_network_mode_enforcement():
    cands = [Candidate("a", caps("a", network=["open"])), Candidate("b", caps("b"))]
    assert route(cands, Requirements(network="none"), order=["a", "b"])["pick"] == "b"


def test_route_blacksmith_only_when_allowed():
    out = route(builtin_cands(), Requirements(cpu=2, mem_gib=4, allow=["blacksmith"], network="open"))
    assert "blacksmith" in [r["name"] for r in out["ranked"]]


def test_config_max_lowers_caps():
    reg = Registry(cfg={"providers": {"e2b": {"max": {"cpu": 2}}}}, scan_path=False)
    assert reg.capabilities("e2b").max_cpu == 2


def test_scrub_known_and_patterns():
    keys.remember("supersecretvalue42")
    text = "failed: key supersecretvalue42 Authorization: Bearer abcdefghijklmnop api_key=zzzzzzzzzzzz e2b_0123456789abcdef"
    out = keys.scrub(text)
    assert "supersecretvalue42" not in out
    assert "abcdefghijklmnop" not in out
    assert "zzzzzzzzzzzz" not in out
    assert "e2b_0123456789abcdef" not in out
    assert out.count("<secret>") >= 4


def test_key_sources(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_KEY", "k-from-env-1")
    assert keys.resolve(["NOPE", "MY_KEY"]) == "k-from-env-1"
    f = tmp_path / "k"
    f.write_text("k-from-file-2\nextra\n")
    assert keys.resolve([], {"key": f"file:{f}"}) == "k-from-file-2"
    assert keys.resolve([], {"key": "cmd:echo k-from-cmd-3"}) == "k-from-cmd-3"
    assert keys.present([], {"key": "pass:some/entry"})
    with pytest.raises(keys.SecretError) as e:
        keys.resolve([], {"key": "cmd:exit 3"})
    assert "exit" in str(e.value)
    assert "k-from-cmd-3" not in keys.scrub("x k-from-cmd-3 y")


def test_classify():
    assert classify(Exception("HTTP 401 Unauthorized")) == "auth"
    assert classify(Exception("429 Too Many Requests")) == "rate"
    assert classify(Exception("sandbox 1a2b3c4d-4032-88fd-aaaa-123456789abc timed out")) == "outage"
    assert classify(ProviderError("x", "gone")) == "gone"


def test_stub_providers_unsupported():
    reg = Registry(cfg={}, scan_path=False)
    for n in BUILTINS:
        if n == "local":
            continue
        p = reg.provider(n)
        assert p.capabilities().name == n
        if not getattr(p, "stub", False):
            continue  # built providers are tested in their own files
        with pytest.raises(ProviderError) as e:
            p.call("create", {})
        assert e.value.kind == "unsupported"


def test_classify_myapp_words():
    class InvalidAuthException(Exception):
        pass

    class TemplateException(Exception):
        pass

    class CapacityUnavailableError(Exception):
        pass

    assert classify(InvalidAuthException("bad key")) == "auth"
    assert classify(Exception("Invalid auth header")) == "auth"
    assert classify(TemplateException("build failed")) == "image"
    assert classify(CapacityUnavailableError("no hosts left")) == "outage"  # myapp's mapping: try again later


def test_classify_missing_image():
    class DaytonaError(Exception):
        pass

    # Daytona's BUILD_FAILED for a tag that does not exist: an image fault, never a gone box
    build_failed = (
        "Failed to create sandbox: Failure during waiting for sandbox to start: Sandbox "
        "5bad0786-6055-443e-9b6c-adf16226c9ab entered error state: SandboxState.BUILD_FAILED, error reason: "
        "elixir:1: failed to resolve source metadata for docker.io/library/elixir:1: "
        "docker.io/library/elixir:1: not found"
    )
    assert classify(DaytonaError(build_failed)) == "image"
    assert classify(Exception("manifest unknown: manifest unknown")) == "image"
    assert classify(Exception("pull access denied for nope/x, repository does not exist")) == "image"
    assert classify(Exception("Back-off pulling image: ImagePullBackOff")) == "image"
    # still gone: a box or path that is not there, and a timed out pull is an outage
    assert classify(Exception("sandbox not found")) == "gone"
    assert classify(Exception("failed to resolve source metadata for x:1: i/o timeout")) == "outage"


def test_default_package_hosts_match_myapp():
    from allbox.contract import DEFAULT_PACKAGE_HOSTS

    for h in (
        "gitlab.com",
        "api.osv.dev",
        "vuln.go.dev",
        "binaries.soliditylang.org",
        "foundry.paradigm.xyz",
        "bitcoincore.org",
    ):
        assert h in DEFAULT_PACKAGE_HOSTS
    assert "storage.googleapis.com" in DEFAULT_PACKAGE_HOSTS
    assert len(DEFAULT_PACKAGE_HOSTS) == len(set(DEFAULT_PACKAGE_HOSTS)) == 56
