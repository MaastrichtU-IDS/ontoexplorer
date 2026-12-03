"""Federation catalogues overview: probe parsing, health, counts, cache, gating."""

from __future__ import annotations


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

    def delete(self, *keys):
        n = 0
        for k in keys:
            n += 1 if self.store.pop(k, None) is not None else 0
        return n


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


# ---------------------------------------------------------------- overview (cache-only)

def _seed(env, peer, *, status="ok", total=None, took=10):
    import json
    env.store[catalogues._cache_key(peer)] = json.dumps(
        {"status": status, "took_ms": took, "total": total, "checked_at": "2026-12-02T00:00:00+00:00"})


async def test_overview_uses_cached_statuses(env, monkeypatch):
    good, authed = _peer("good"), _peer("authed", adapter="dcat2")
    _seed(env, good, status="ok", total=64)
    _seed(env, authed, status="unauthorized", total=None)
    calls = _patch_probe(monkeypatch, {})  # overview must NOT live-probe
    out = await catalogues.catalogues_overview(1913, peers=[good, authed])

    cats = out["catalogues"]
    assert cats[0]["kind"] == "local" and cats[0]["status"] == "local" and cats[0]["total"] == 1913
    by_id = {c["id"]: c for c in cats}
    assert by_id["good"]["status"] == "ok" and by_id["good"]["total"] == 64
    assert by_id["authed"]["status"] == "unauthorized" and by_id["authed"]["total"] is None
    assert out["peers_total"] == 2 and out["peers_responding"] == 1
    assert out["reachable_total"] == 1913 + 64
    assert calls == []  # cache-only: no probe from the overview


async def test_overview_uncached_is_pending_and_does_not_probe(env, monkeypatch):
    p, q = _peer("p"), _peer("q")
    calls = _patch_probe(monkeypatch, {})  # must not be called
    out = await catalogues.catalogues_overview(5, peers=[p, q])
    by_id = {c["id"]: c for c in out["catalogues"]}
    assert by_id["p"]["status"] == "pending" and by_id["p"]["total"] is None
    assert by_id["q"]["status"] == "pending"
    # pending peers are not counted as responding; reachable = local only (so far)
    assert out["peers_total"] == 2 and out["peers_responding"] == 0
    assert out["reachable_total"] == 5
    assert calls == []


async def test_overview_federation_disabled_local_only(env, monkeypatch):
    monkeypatch.setattr(FakeSettings, "federation_enabled", False, raising=False)
    try:
        out = await catalogues.catalogues_overview(7, peers=[_peer("p")])
        assert [c["id"] for c in out["catalogues"]] == ["local"]
        assert out["peers_total"] == 0 and out["peers_responding"] == 0
        assert out["reachable_total"] == 7 and out["federation_enabled"] is False
    finally:
        FakeSettings.federation_enabled = True


async def test_overview_managed_lists_disabled(env):
    from ontoexplorer.modules.federation.config import ManagedPeer
    good, off = _peer("good"), _peer("off", adapter="dcat2")
    _seed(env, good, status="ok", total=9)
    managed = [ManagedPeer(good, enabled=True, managed_by="config"),
               ManagedPeer(off, enabled=False, managed_by="db")]
    out = await catalogues.catalogues_overview(100, managed=managed)

    by = {c["id"]: c for c in out["catalogues"]}
    assert by["good"]["status"] == "ok" and by["good"]["total"] == 9 and by["good"]["managed_by"] == "config"
    assert by["off"]["status"] == "disabled" and by["off"]["enabled"] is False
    assert out["peers_total"] == 1 and out["peers_responding"] == 1
    assert out["reachable_total"] == 100 + 9


# ---------------------------------------------------------------- peer_health (probes)

async def test_peer_health_probes_then_caches(env, monkeypatch):
    peer = _peer("c")
    n = {"hits": 0}

    async def h(p, url):
        n["hits"] += 1
        return {"@context": {"hydra": "http://www.w3.org/ns/hydra/core#"},
                "@graph": [{"@type": "hydra:Collection", "hydra:totalItems": 3}]}

    _patch_probe(monkeypatch, {"c": h})
    d1 = await catalogues.peer_health(peer)
    d2 = await catalogues.peer_health(peer)
    assert n["hits"] == 1  # second call served from the Redis cache
    assert d1["status"] == "ok" and d1["total"] == 3 and d2["total"] == 3


async def test_peer_health_maps_errors(env, monkeypatch):
    unauth, broke = _peer("unauth"), _peer("broke")

    async def unauth_h(p, url):
        raise FederationFetchError("unauthorized")

    async def broke_h(p, url):
        raise FederationFetchError("timeout")

    _patch_probe(monkeypatch, {"unauth": unauth_h, "broke": broke_h})
    assert (await catalogues.peer_health(unauth))["status"] == "unauthorized"
    assert (await catalogues.peer_health(broke))["status"] == "timeout"


# ---------------------------------------------------------------- browse (cache-then-live)

def _stub_adapter(monkeypatch):
    """Make the browse adapter return one row per call, independent of the doc shape."""
    from ontoexplorer.modules.federation.models import ArtefactRow, SourceRef

    def adapter_for(_name):
        def parse(_doc, peer):
            return [ArtefactRow(
                iri=f"https://{peer.id}.example.org/onto/x", acronym="X", title="X onto",
                source_landing_url=f"https://{peer.id}.example.org/x",
                source=SourceRef(id=peer.id, label=peer.label))]
        return parse
    monkeypatch.setattr(catalogues._ad, "adapter_for", adapter_for)


def _doc_total(n):
    return {"@context": {"hydra": "http://www.w3.org/ns/hydra/core#"},
            "@graph": [{"@type": "hydra:Collection", "hydra:totalItems": n}]}


async def test_browse_caches_then_serves_from_cache(env, monkeypatch):
    peer = _peer("ap")
    _stub_adapter(monkeypatch)
    calls = _patch_probe(monkeypatch, {"ap": lambda p, u: _coro(_doc_total(347))})

    out1 = await catalogues.browse_peer_artefacts(peer, 1, 50, None)
    out2 = await catalogues.browse_peer_artefacts(peer, 1, 50, None)
    assert out1["status"] == "ok" and out1["total"] == 347 and len(out1["results"]) == 1
    assert out2["total"] == 347
    assert calls == ["ap"]  # second call served from the Redis cache, no live fetch


async def test_browse_page_and_query_are_separate_cache_keys(env, monkeypatch):
    peer = _peer("ap")
    _stub_adapter(monkeypatch)
    calls = _patch_probe(monkeypatch, {"ap": lambda p, u: _coro(_doc_total(347))})

    await catalogues.browse_peer_artefacts(peer, 1, 50, None)
    await catalogues.browse_peer_artefacts(peer, 2, 50, None)       # different page
    await catalogues.browse_peer_artefacts(peer, 1, 50, "bio")      # different q
    await catalogues.browse_peer_artefacts(peer, 1, 50, None)       # repeat of page 1 → cached
    assert calls == ["ap", "ap", "ap"]  # three distinct keys fetched once each


async def test_browse_does_not_cache_failures(env, monkeypatch):
    peer = _peer("down")

    async def boom(p, url):
        raise FederationFetchError("timeout")

    calls = _patch_probe(monkeypatch, {"down": boom})
    out1 = await catalogues.browse_peer_artefacts(peer, 1, 50, None)
    await catalogues.browse_peer_artefacts(peer, 1, 50, None)  # second call: must re-fetch
    assert out1["status"] == "timeout" and out1["results"] == []
    assert calls == ["down", "down"]  # a failure is never pinned → re-fetched each time


async def test_warm_peer_browse_refreshes_browse_and_health(env, monkeypatch):
    peer = _peer("ap")
    _stub_adapter(monkeypatch)
    hits = {"n": 0}

    async def h(p, url):
        hits["n"] += 1
        return _doc_total(347)

    _patch_probe(monkeypatch, {"ap": h})
    # Prime the cache, then warm: warm must force a live refetch (use_cache=False) for
    # both the browse page and the health probe — so two more live fetches.
    await catalogues.browse_peer_artefacts(peer, 1, 50, None)   # 1 fetch (then cached)
    await catalogues.peer_health(peer)                          # 1 fetch (then cached)
    before = hits["n"]
    res = await catalogues.warm_peer_browse(peer)
    assert res["browse_status"] == "ok" and res["health_status"] == "ok"
    assert hits["n"] == before + 2  # browse refetch + health refetch, both bypassing cache
    # And page-1 is now a cache hit again.
    await catalogues.browse_peer_artefacts(peer, 1, 50, None)
    assert hits["n"] == before + 2


def _coro(value):
    async def _c():
        return value
    return _c()
