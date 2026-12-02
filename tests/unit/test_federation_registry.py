"""Federation registry: hybrid config ∪ DB peer merge (Phase 2)."""

from __future__ import annotations

import pytest

from ontoexplorer.models.db import FederationPeer
from ontoexplorer.modules.federation import registry
from ontoexplorer.modules.federation.config import Peer

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
async def _clean(db_session):
    # Session-scoped engine persists rows across tests; start each test clean.
    from sqlalchemy import delete

    from ontoexplorer.models.db import FederationPeer, FederationPeerOverride
    await db_session.execute(delete(FederationPeer))
    await db_session.execute(delete(FederationPeerOverride))
    await db_session.commit()
    yield


def _cfg(pid: str) -> Peer:
    return Peer(id=pid, label=pid.upper(), base_url=f"https://{pid}.example.org")


async def test_merge_config_then_db_in_order(db_session, monkeypatch):
    monkeypatch.setattr(registry, "get_federation_peers", lambda: [_cfg("agro")])
    db_session.add(FederationPeer(peer_id="iof", label="IOF", base_url="https://iof.example.org",
                                  mod_path="/mod", adapter="mod", enabled=True))
    db_session.add(FederationPeer(peer_id="off", label="Off", base_url="https://off.example.org",
                                  enabled=False))
    await db_session.commit()

    managed = await registry.get_managed_peers(db_session)
    assert [(m.peer.id, m.managed_by, m.enabled) for m in managed] == [
        ("agro", "config", True),
        ("iof", "db", True),
        ("off", "db", False),
    ]
    # effective_peers drops disabled ones
    assert [p.id for p in registry.effective_peers(managed)] == ["agro", "iof"]


async def test_db_peer_cannot_shadow_config_id(db_session, monkeypatch):
    monkeypatch.setattr(registry, "get_federation_peers", lambda: [_cfg("agro")])
    db_session.add(FederationPeer(peer_id="agro", label="Dup", base_url="https://dup.example.org",
                                  enabled=True))
    await db_session.commit()

    managed = await registry.get_managed_peers(db_session)
    agro = [m for m in managed if m.peer.id == "agro"]
    assert len(agro) == 1 and agro[0].managed_by == "config"  # config wins
    assert agro[0].peer.base_url == "https://agro.example.org"  # the config one, not the db dup


async def test_row_to_peer_builds_auth_from_secret_ref():
    r = FederationPeer(peer_id="a", label="A", base_url="https://a.example.org",
                       auth_kind="apikey_header", auth_secret_ref="A_KEY", auth_name=None)
    p = registry.row_to_peer(r)
    assert p.auth is not None
    assert p.auth.kind == "apikey_header" and p.auth.secret_ref == "A_KEY"
    # no secret value is stored on the peer — only the env-var name
    assert not hasattr(p.auth, "secret") or getattr(p.auth, "secret", None) is None


async def test_row_to_peer_no_auth_when_ref_missing():
    r = FederationPeer(peer_id="a", label="A", base_url="https://a.example.org")
    assert registry.row_to_peer(r).auth is None


async def test_config_peer_override_disables(db_session, monkeypatch):
    from ontoexplorer.models.db import FederationPeerOverride
    monkeypatch.setattr(registry, "get_federation_peers", lambda: [_cfg("agro"), _cfg("gh")])
    db_session.add(FederationPeerOverride(peer_id="agro", disabled=True))
    await db_session.commit()

    managed = await registry.get_managed_peers(db_session)
    by = {m.peer.id: m for m in managed}
    assert by["agro"].enabled is False and by["agro"].managed_by == "config"
    assert by["gh"].enabled is True
    # the disabled config peer is excluded from the fan-out set
    assert [p.id for p in registry.effective_peers(managed)] == ["gh"]
