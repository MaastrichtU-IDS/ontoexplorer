"""Federation catalogues overview: probe parsing, health, counts, cache, gating."""

from __future__ import annotations

import asyncio

import pytest

from ontoexplorer.modules.federation import catalogues, client
from ontoexplorer.modules.federation.client import FederationFetchError
from ontoexplorer.modules.federation.config import Peer


def _peer(pid: str, adapter: str = "mod", ui: str | None = None) -> Peer:
    return Peer(id=pid, label=pid.upper(), base_url=f"https://{pid}.example.org",
                mod_path="/mod", adapter=adapter, ui_url=ui)


class FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}

    def get(self, key):
        return self.store.get(key)

    def setex(self, key, ttl, value):
        self.store[key] = value


class FakeSettings:
    federation_enabled = True
    federation_fanout_timeout_ms = 8000
    federation_cache_ttl_s = 300
    federation_overview_cache_ttl_s = 900


@pytest.fixture
def env(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(catalogues, "_redis", lambda: r)
    monkeypatch.setattr(catalogues, "get_settings", lambda: FakeSettings())
    return r


def _patch_probe(monkeypatch, handlers):
    """handlers: peer_id -> async (peer, url) -> doc | raises."""
    calls: list[str] = []

    async def fake_fetch(peer, url, *, transport=None):
        calls.append(peer.id)
        return await handlers[peer.id](peer, url)
    monkeypatch.setattr(client, "fetch_mod_json", fake_fetch)
    return calls


# ---------------------------------------------------------------- _parse_total

def test_parse_total_nested_in_graph():
    doc = {
        "@context": {"hydra": "http://www.w3.org/ns/hydra/core#"},
        "@graph": [
            {"@id": "x", "@type": "mod:SemanticArtefact"},
            {"@id": "_:c", "@type": "hydra:Collection", "hydra:totalItems": 137},
        ],
    }
    assert catalogues._parse_total(doc) == 137


def test_parse_total_top_level_value_object():
    doc = {"@context": {"hydra": "http://www.w3.org/ns/hydra/core#"},
           "hydra:totalItems": {"@value": "42", "@type": "xsd:integer"}}
    assert catalogues._parse_total(doc) == 42


def test_parse_total_absent_is_none():
    assert catalogues._parse_total({"@graph": [{"@id": "x"}]}) is None
    assert catalogues._parse_total("not a dict") is None


# ---------------------------------------------------------------- overview

async def test_overview_ok_and_unauthorized(env, monkeypatch):
    good, authed = _peer("good"), _peer("authed", adapter="dcat2")

    async def good_h(peer, url):
        return {"@context": {"hydra": "http://www.w3.org/ns/hydra/core#"},
                "@graph": [{"@type": "hydra:Collection", "hydra:totalItems": 64}]}

    async def authed_h(peer, url):
        raise FederationFetchError("unauthorized")

    _patch_probe(monkeypatch, {"good": good_h, "authed": authed_h})
    out = await catalogues.catalogues_overview(1913, peers=[good, authed])

    cats = out["catalogues"]
    assert cats[0]["kind"] == "local" and cats[0]["status"] == "local" and cats[0]["total"] == 1913
    by_id = {c["id"]: c for c in cats}
    assert by_id["good"]["status"] == "ok" and by_id["good"]["total"] == 64
    assert by_id["good"]["type_label"] == "MOD-API"
    assert by_id["authed"]["status"] == "unauthorized" and by_id["authed"]["total"] is None
    assert by_id["authed"]["type_label"] == "MOD-API · DCAT2"
    # only the healthy peer responds; reachable = local + its count
    assert out["peers_total"] == 2
    assert out["peers_responding"] == 1
    assert out["reachable_total"] == 1913 + 64
    assert out["federation_enabled"] is True


async def test_overview_slow_peer_times_out(env, monkeypatch):
    env  # redis fixture
    FakeSettings.federation_fanout_timeout_ms = 60
    try:
        fast, slow = _peer("fast"), _peer("slow")

        async def fast_h(peer, url):
            return {"@context": {"hydra": "http://www.w3.org/ns/hydra/core#"},
                    "@graph": [{"@type": "hydra:Collection", "hydra:totalItems": 5}]}

        async def slow_h(peer, url):
            await asyncio.sleep(1.0)
            return {}

        _patch_probe(monkeypatch, {"fast": fast_h, "slow": slow_h})
        out = await catalogues.catalogues_overview(10, peers=[fast, slow])
        by_id = {c["id"]: c for c in out["catalogues"]}
        assert by_id["fast"]["status"] == "ok"
        assert by_id["slow"]["status"] == "timeout" and by_id["slow"]["total"] is None
        assert out["peers_responding"] == 1
        assert out["reachable_total"] == 10 + 5
    finally:
        FakeSettings.federation_fanout_timeout_ms = 8000


async def test_overview_federation_disabled_local_only(env, monkeypatch):
    monkeypatch.setattr(FakeSettings, "federation_enabled", False, raising=False)
    try:
        calls = _patch_probe(monkeypatch, {})  # must not be called
        out = await catalogues.catalogues_overview(7, peers=[_peer("p")])
        assert [c["id"] for c in out["catalogues"]] == ["local"]
        assert out["peers_total"] == 0 and out["peers_responding"] == 0
        assert out["reachable_total"] == 7
        assert out["federation_enabled"] is False
        assert calls == []
    finally:
        FakeSettings.federation_enabled = True


async def test_overview_caches_probe(env, monkeypatch):
    peer = _peer("c")
    n = {"hits": 0}

    async def h(p, url):
        n["hits"] += 1
        return {"@context": {"hydra": "http://www.w3.org/ns/hydra/core#"},
                "@graph": [{"@type": "hydra:Collection", "hydra:totalItems": 3}]}

    _patch_probe(monkeypatch, {"c": h})
    out1 = await catalogues.catalogues_overview(0, peers=[peer])
    out2 = await catalogues.catalogues_overview(0, peers=[peer])
    assert n["hits"] == 1  # second call served from the Redis cache
    assert out1["catalogues"][1]["total"] == out2["catalogues"][1]["total"] == 3


async def test_overview_managed_lists_disabled_without_probing(env, monkeypatch):
    from ontoexplorer.modules.federation.config import ManagedPeer
    good, off = _peer("good"), _peer("off", adapter="dcat2")

    async def good_h(peer, url):
        return {"@context": {"hydra": "http://www.w3.org/ns/hydra/core#"},
                "@graph": [{"@type": "hydra:Collection", "hydra:totalItems": 9}]}

    _patch_probe(monkeypatch, {"good": good_h})  # 'off' must never be probed
    managed = [ManagedPeer(good, enabled=True, managed_by="config"),
               ManagedPeer(off, enabled=False, managed_by="db")]
    out = await catalogues.catalogues_overview(100, managed=managed)

    by = {c["id"]: c for c in out["catalogues"]}
    assert by["good"]["status"] == "ok" and by["good"]["total"] == 9 and by["good"]["managed_by"] == "config"
    assert by["off"]["status"] == "disabled" and by["off"]["enabled"] is False
    assert by["off"]["total"] is None and by["off"]["managed_by"] == "db"
    # only enabled peers are probed/counted; disabled ones are listed, not counted
    assert out["peers_total"] == 1
    assert out["peers_responding"] == 1
    assert out["reachable_total"] == 100 + 9
