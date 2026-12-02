"""Admin federated-peer CRUD: validation, SSRF guard, config-collision, enable/disable."""

from __future__ import annotations

import pytest

from ontoexplorer.api import federation
from ontoexplorer.modules.federation.config import Peer

pytestmark = pytest.mark.anyio

# Deterministic DNS: a "public" host and a "private" one, no real network.
_FAKE_DNS = {"peer.example.org": ["93.184.216.34"], "evil.example.org": ["127.0.0.1"]}


@pytest.fixture(autouse=True)
def _fake_resolver(monkeypatch):
    monkeypatch.setattr(federation, "_default_resolver", lambda host, port: _FAKE_DNS.get(host, []))


@pytest.fixture(autouse=True)
async def _clean_peers(db_session):
    # The in-memory engine is session-scoped, so rows persist across tests; start clean.
    from sqlalchemy import delete

    from ontoexplorer.models.db import FederationPeer, FederationPeerOverride
    await db_session.execute(delete(FederationPeer))
    await db_session.execute(delete(FederationPeerOverride))
    await db_session.commit()
    yield


def _body(**over):
    b = {"peer_id": "iof", "label": "IOF", "base_url": "https://peer.example.org",
         "mod_path": "/mod", "adapter": "mod"}
    b.update(over)
    return b


async def test_create_lists_and_deletes(admin_client):
    r = await admin_client.post("/api/v1/federation/peers", json=_body())
    assert r.status_code == 201, r.text
    assert r.json()["peer_id"] == "iof" and r.json()["managed_by"] == "db"

    r = await admin_client.get("/api/v1/federation/peers")
    assert [p["peer_id"] for p in r.json()["peers"]] == ["iof"]

    r = await admin_client.delete("/api/v1/federation/peers/iof")
    assert r.status_code == 204
    r = await admin_client.get("/api/v1/federation/peers")
    assert r.json()["peers"] == []


async def test_patch_toggles_enabled(admin_client):
    await admin_client.post("/api/v1/federation/peers", json=_body())
    r = await admin_client.patch("/api/v1/federation/peers/iof", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False


async def test_https_only(admin_client):
    r = await admin_client.post("/api/v1/federation/peers", json=_body(base_url="http://peer.example.org"))
    assert r.status_code == 422 and "https" in r.text


async def test_ssrf_private_host_rejected(admin_client):
    r = await admin_client.post("/api/v1/federation/peers", json=_body(base_url="https://evil.example.org"))
    assert r.status_code == 422 and "private" in r.text.lower()


async def test_unknown_adapter_rejected(admin_client):
    r = await admin_client.post("/api/v1/federation/peers", json=_body(adapter="sparql"))
    assert r.status_code == 422 and "adapter" in r.text


async def test_auth_requires_secret_ref(admin_client):
    r = await admin_client.post("/api/v1/federation/peers", json=_body(auth_kind="apikey_header"))
    assert r.status_code == 422 and "secret_ref" in r.text


async def test_duplicate_peer_id_conflicts(admin_client):
    assert (await admin_client.post("/api/v1/federation/peers", json=_body())).status_code == 201
    r = await admin_client.post("/api/v1/federation/peers", json=_body())
    assert r.status_code == 409


async def test_config_id_collision_conflicts(admin_client, monkeypatch):
    monkeypatch.setattr(federation, "get_federation_peers",
                        lambda: [Peer(id="iof", label="IOF", base_url="https://cfg.example.org")])
    r = await admin_client.post("/api/v1/federation/peers", json=_body(peer_id="iof"))
    assert r.status_code == 409 and "config" in r.text


async def test_delete_config_peer_is_conflict(admin_client, monkeypatch):
    monkeypatch.setattr(federation, "get_federation_peers",
                        lambda: [Peer(id="agro", label="Agro", base_url="https://cfg.example.org")])
    r = await admin_client.delete("/api/v1/federation/peers/agro")
    assert r.status_code == 409


async def test_delete_missing_is_404(admin_client):
    assert (await admin_client.delete("/api/v1/federation/peers/nope")).status_code == 404


async def test_non_admin_cannot_create(client):
    r = await client.post("/api/v1/federation/peers", json=_body())
    assert r.status_code in (401, 403)


async def test_patch_config_peer_toggles_enabled(admin_client, monkeypatch):
    monkeypatch.setattr(federation, "get_federation_peers",
                        lambda: [Peer(id="agro", label="Agro", base_url="https://cfg.example.org")])
    r = await admin_client.patch("/api/v1/federation/peers/agro", json={"enabled": False})
    assert r.status_code == 200, r.text
    assert r.json() == {"peer_id": "agro", "managed_by": "config", "enabled": False}
    # re-enable
    r = await admin_client.patch("/api/v1/federation/peers/agro", json={"enabled": True})
    assert r.status_code == 200 and r.json()["enabled"] is True


async def test_patch_config_peer_rejects_other_fields(admin_client, monkeypatch):
    monkeypatch.setattr(federation, "get_federation_peers",
                        lambda: [Peer(id="agro", label="Agro", base_url="https://cfg.example.org")])
    r = await admin_client.patch("/api/v1/federation/peers/agro", json={"label": "Renamed"})
    assert r.status_code == 422 and "config peer" in r.text


_BROWSE_DOC = {
    "@context": {"hydra": "http://www.w3.org/ns/hydra/core#",
                 "dcterms": "http://purl.org/dc/terms/", "mod": "https://w3id.org/mod#"},
    "@graph": [
        {"@id": "https://iof.example.org/onto/CROP", "@type": "mod:SemanticArtefact",
         "dcterms:title": "Crop Ontology", "mod:acronym": "CROP"},
        {"@type": "hydra:Collection",
         "hydra:member": [{"@id": "https://iof.example.org/onto/CROP"}],
         "hydra:totalItems": 42},
    ],
}


async def _add_db_peer(db_session, enabled=True):
    from ontoexplorer.models.db import FederationPeer
    db_session.add(FederationPeer(peer_id="iof", label="IOF", base_url="https://iof.example.org",
                                  mod_path="/mod", adapter="mod", enabled=enabled))
    await db_session.commit()


async def test_browse_peer_returns_paged_artefacts(client, db_session, monkeypatch):
    from ontoexplorer.modules.federation import catalogues
    await _add_db_peer(db_session)

    async def fake_fetch(peer, url, *, transport=None):
        assert "page=2" in str(url) and "page_size=10" in str(url)
        return _BROWSE_DOC
    monkeypatch.setattr(catalogues.client, "fetch_mod_json", fake_fetch)

    r = await client.get("/api/v1/federation/peers/iof/artefacts?page=2&page_size=10")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["peer"] == {"id": "iof", "label": "IOF"}
    assert body["total"] == 42 and body["page"] == 2 and body["page_size"] == 10
    assert [a["acronym"] for a in body["results"]] == ["CROP"]
    assert body["results"][0]["title"] == "Crop Ontology"


async def test_browse_unknown_peer_404(client):
    assert (await client.get("/api/v1/federation/peers/nope/artefacts")).status_code == 404


async def test_browse_disabled_peer_404(client, db_session):
    await _add_db_peer(db_session, enabled=False)
    assert (await client.get("/api/v1/federation/peers/iof/artefacts")).status_code == 404


async def test_browse_peer_failure_is_empty_not_error(client, db_session, monkeypatch):
    from ontoexplorer.modules.federation import catalogues
    from ontoexplorer.modules.federation.client import FederationFetchError
    await _add_db_peer(db_session)

    async def boom(peer, url, *, transport=None):
        raise FederationFetchError("timeout")
    monkeypatch.setattr(catalogues.client, "fetch_mod_json", boom)

    r = await client.get("/api/v1/federation/peers/iof/artefacts")
    assert r.status_code == 200 and r.json()["results"] == [] and r.json()["status"] == "timeout"


async def test_peer_health_endpoint(client, db_session, monkeypatch):
    from ontoexplorer.modules.federation import catalogues
    await _add_db_peer(db_session)

    async def fake_fetch(peer, url, *, transport=None):
        return {"@context": {"hydra": "http://www.w3.org/ns/hydra/core#"},
                "@graph": [{"@type": "hydra:Collection", "hydra:totalItems": 7}]}
    monkeypatch.setattr(catalogues.client, "fetch_mod_json", fake_fetch)

    r = await client.get("/api/v1/federation/peers/iof/health")
    assert r.status_code == 200, r.text
    assert r.json()["id"] == "iof" and r.json()["status"] == "ok" and r.json()["total"] == 7


async def test_peer_health_unknown_404(client):
    assert (await client.get("/api/v1/federation/peers/nope/health")).status_code == 404
