"""warm_federation_browse Celery task: gating + per-peer warm fan-out (no real DB)."""

from __future__ import annotations

from types import SimpleNamespace

from ontoexplorer.modules.jobs import tasks


def _settings(enabled: bool):
    return SimpleNamespace(federation_enabled=enabled)


def test_warm_task_noop_when_federation_disabled(monkeypatch):
    monkeypatch.setattr(tasks, "get_settings", lambda: _settings(False))
    # Must not touch the DB or any peer when federation is off.
    out = tasks.warm_federation_browse()
    assert out == {"status": "disabled"}


def test_warm_task_warms_each_enabled_peer(monkeypatch):
    monkeypatch.setattr(tasks, "get_settings", lambda: _settings(True))

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(
        "ontoexplorer.database.make_celery_db_session", lambda: (lambda: _Session())
    )

    peers = [SimpleNamespace(id="github-catalogue"), SimpleNamespace(id="agroportal")]
    import ontoexplorer.modules.federation.registry as registry

    async def _managed(db):
        return peers  # effective_peers passes these straight through below

    monkeypatch.setattr(registry, "get_managed_peers", _managed)
    monkeypatch.setattr(registry, "effective_peers", lambda managed: managed)

    warmed_ids: list[str] = []

    async def _warm(peer, *a, **k):
        warmed_ids.append(peer.id)
        return {"browse_status": "ok", "browse_total": 1, "health_status": "ok"}

    import ontoexplorer.modules.federation.catalogues as catalogues
    monkeypatch.setattr(catalogues, "warm_peer_browse", _warm)

    out = tasks.warm_federation_browse()
    assert out["status"] == "done"
    assert out["peers"] == {"github-catalogue": "ok", "agroportal": "ok"}
    assert warmed_ids == ["github-catalogue", "agroportal"]


def test_warm_task_one_peer_failure_does_not_break_sweep(monkeypatch):
    monkeypatch.setattr(tasks, "get_settings", lambda: _settings(True))

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(
        "ontoexplorer.database.make_celery_db_session", lambda: (lambda: _Session())
    )

    peers = [SimpleNamespace(id="ok-peer"), SimpleNamespace(id="bad-peer")]
    import ontoexplorer.modules.federation.registry as registry
    monkeypatch.setattr(registry, "get_managed_peers", lambda db: _peers_coro(peers))
    monkeypatch.setattr(registry, "effective_peers", lambda managed: managed)

    async def _warm(peer, *a, **k):
        if peer.id == "bad-peer":
            raise RuntimeError("peer exploded")
        return {"browse_status": "ok", "browse_total": 1, "health_status": "ok"}

    import ontoexplorer.modules.federation.catalogues as catalogues
    monkeypatch.setattr(catalogues, "warm_peer_browse", _warm)

    out = tasks.warm_federation_browse()
    assert out["status"] == "done"
    assert out["peers"] == {"ok-peer": "ok", "bad-peer": "error"}


def _peers_coro(peers):
    async def _c():
        return peers
    return _c()
