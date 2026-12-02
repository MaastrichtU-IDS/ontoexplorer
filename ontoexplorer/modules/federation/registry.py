"""Effective peer registry: config peers ∪ admin-added DB peers (Phase 2).

The federation peer set is hybrid. Config peers come from ``FEDERATION_PEERS_JSON``
(immutable, GitOps) and are always enabled; DB peers come from the
``federation_peers`` table (admin-managed, each with its own ``enabled`` flag). A
config peer id always wins — a DB peer may not shadow it (enforced at create).

:func:`get_managed_peers` returns the full roster (for the Sources-tab directory,
which shows disabled peers too); :func:`effective_peers` narrows it to the enabled
``Peer`` objects the search fan-out should actually query.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ontoexplorer.models.db import FederationPeer, FederationPeerOverride
from ontoexplorer.modules.federation.config import (
    ManagedPeer,
    Peer,
    PeerAuth,
    get_federation_peers,
)


def row_to_peer(r: FederationPeer) -> Peer:
    """Build a federation :class:`Peer` from a DB row (no secret — ``auth_secret_ref``
    is the env-var name resolved at call time by ``auth.resolve_secret``)."""
    auth = None
    if r.auth_kind and r.auth_secret_ref:
        auth = PeerAuth(kind=r.auth_kind, secret_ref=r.auth_secret_ref, name=r.auth_name)  # type: ignore[arg-type]
    return Peer(
        id=r.peer_id, label=r.label, base_url=r.base_url,
        mod_path=r.mod_path or "/mod", adapter=r.adapter or "mod",
        timeout_ms=r.timeout_ms or 8000, auth=auth, ui_url=r.ui_url,
    )


async def get_managed_peers(db: AsyncSession) -> list[ManagedPeer]:
    """Config peers (enabled) followed by DB peers (by creation order).

    A DB row whose ``peer_id`` collides with a config peer is skipped — config
    wins (create-time validation normally prevents this, but a config peer added
    after a DB peer could collide, so the merge is defensive)."""
    # A config peer is enabled unless an admin disabled it (override row).
    disabled_cfg = {
        o.peer_id for o in (
            await db.execute(select(FederationPeerOverride).where(FederationPeerOverride.disabled.is_(True)))
        ).scalars().all()
    }
    config = [
        ManagedPeer(p, enabled=p.id not in disabled_cfg, managed_by="config")
        for p in get_federation_peers()
    ]
    config_ids = {mp.peer.id for mp in config}
    rows = (
        await db.execute(select(FederationPeer).order_by(FederationPeer.created_at))
    ).scalars().all()
    db_peers = [
        ManagedPeer(row_to_peer(r), enabled=r.enabled, managed_by="db")
        for r in rows
        if r.peer_id not in config_ids
    ]
    return config + db_peers


def effective_peers(managed: list[ManagedPeer]) -> list[Peer]:
    """The enabled peers the search fan-out should query."""
    return [m.peer for m in managed if m.enabled]
