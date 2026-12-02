"""Federation API: the catalogues overview + admin peer management.

``GET /api/v1/federation/catalogues`` returns a directory of the local catalogue
plus every configured federated peer, each with a cached health probe and artefact
count (see :mod:`ontoexplorer.modules.federation.catalogues`). The local artefact
count reuses the MOD-API "ready ontologies" count so every card means the same
thing — the published artefacts a catalogue exposes to federation.

The admin-only peer CRUD (``/peers``) manages the *DB* peers of the hybrid roster
(config peers stay in ``FEDERATION_PEERS_JSON`` and are not editable here). Secrets
are never stored: ``auth_secret_ref`` is the NAME of an env var (Vault→VSO).
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ontoexplorer.api.admin._common import _require_admin
from ontoexplorer.api.mod import _ready_ontologies_with_latest
from ontoexplorer.clients.fetch_guard import _default_resolver, is_forbidden_ip
from ontoexplorer.database import get_db
from ontoexplorer.models.db import FederationPeer, FederationPeerOverride, User
from ontoexplorer.modules.federation.catalogues import (
    browse_peer_artefacts,
    catalogues_overview,
    peer_health,
)
from ontoexplorer.modules.federation.config import get_federation_peers
from ontoexplorer.modules.federation.registry import get_managed_peers

router = APIRouter(prefix="/api/v1/federation", tags=["federation"])

# Adapters the client knows (unknown names fall back to "mod", but we reject them
# at create so the admin gets immediate feedback).
_ADAPTERS = {"mod", "ontoexplorer", "generic", "dcat2"}
_AUTH_KINDS = {"apikey_header", "apikey_param"}
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


@router.get(
    "/catalogues",
    summary="Federated catalogues overview (local + peers, with health and counts)",
)
async def federation_catalogues(db: AsyncSession = Depends(get_db)):
    """Directory of the local catalogue and every configured federated peer.

    The local card's ``total`` is this instance's published-artefact count (the
    same set its own MOD-API exposes). Each peer card carries a cached health probe
    (``status``/``took_ms``/``checked_at``) and the peer's ``hydra:totalItems``.
    Never fails on a peer — an unreachable peer is reported, not an error.
    """
    _pairs, local_total = await _ready_ontologies_with_latest(db, page=1, page_size=1)
    managed = await get_managed_peers(db)
    return await catalogues_overview(local_total, managed=managed)


@router.get(
    "/peers/{peer_id}/health",
    summary="Live health + count probe for one federated peer (cached)",
)
async def peer_health_endpoint(peer_id: str, db: AsyncSession = Depends(get_db)):
    """Probe one peer (cache-then-live) and cache the result. The Sources/Federation
    tab calls this for each ``pending`` peer so the overview can render instantly and
    fill in per-peer health asynchronously, instead of blocking on the slowest peer."""
    mp = next((m for m in await get_managed_peers(db) if m.peer.id == peer_id and m.enabled), None)
    if mp is None:
        raise HTTPException(status_code=404, detail="peer not found or disabled")
    d = await peer_health(mp.peer)
    return {
        "id": peer_id, "status": d["status"], "took_ms": d["took_ms"],
        "total": d["total"], "checked_at": d["checked_at"],
    }


@router.get(
    "/peers/{peer_id}/artefacts",
    summary="Browse one federated peer's catalogue in-app (paged)",
)
async def browse_peer(
    peer_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    q: str | None = Query(None, description="Optional keyword filter (passed to the peer)"),
    db: AsyncSession = Depends(get_db),
):
    """Page through a single federated peer's artefacts without a cross-source
    search. Proxies the peer's public MOD-API collection (SSRF-guarded, authed)
    and normalises the members to the same shape as federated search results."""
    mp = next((m for m in await get_managed_peers(db) if m.peer.id == peer_id and m.enabled), None)
    if mp is None:
        raise HTTPException(status_code=404, detail="peer not found or disabled")
    out = await browse_peer_artefacts(mp.peer, page, page_size, q)
    return {
        "peer": {"id": mp.peer.id, "label": mp.peer.label},
        "results": [r.model_dump(mode="json") for r in out["results"]],
        "total": out["total"],
        "status": out["status"],
        "page": page,
        "page_size": page_size,
    }


# ----------------------------------------------------------------- admin peer CRUD


class PeerIn(BaseModel):
    peer_id: str
    label: str
    base_url: str
    mod_path: str = "/mod"
    adapter: str = "mod"
    ui_url: str | None = None
    timeout_ms: int = 8000
    enabled: bool = True
    auth_kind: str | None = None
    auth_secret_ref: str | None = None   # env-var NAME, never the secret itself
    auth_name: str | None = None


class PeerPatch(BaseModel):
    label: str | None = None
    base_url: str | None = None
    mod_path: str | None = None
    adapter: str | None = None
    ui_url: str | None = None
    timeout_ms: int | None = None
    enabled: bool | None = None
    auth_kind: str | None = None
    auth_secret_ref: str | None = None
    auth_name: str | None = None


def _peer_out(r: FederationPeer) -> dict:
    """Admin view of a DB peer. Exposes the auth env-var NAME, never a secret."""
    return {
        "peer_id": r.peer_id, "label": r.label, "base_url": r.base_url,
        "mod_path": r.mod_path, "adapter": r.adapter, "ui_url": r.ui_url,
        "timeout_ms": r.timeout_ms, "enabled": r.enabled,
        "auth_kind": r.auth_kind, "auth_secret_ref": r.auth_secret_ref, "auth_name": r.auth_name,
        "managed_by": "db",
        "created_by": r.created_by,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def _bad(msg: str) -> HTTPException:
    return HTTPException(status_code=422, detail=msg)


def _validate_base_url(base_url: str) -> None:
    """https-only, a hostname, and no DNS resolution to a private/internal address."""
    parts = urlsplit(base_url)
    if parts.scheme != "https":
        raise _bad("base_url must be https")
    if not parts.hostname:
        raise _bad("base_url must have a hostname")
    if parts.username or parts.password:
        raise _bad("base_url must not contain credentials")
    # SSRF guard: a federated peer must be a public host. Resolve and reject any
    # private/internal target (same policy the request transport enforces at call time).
    ips = _default_resolver(parts.hostname, parts.port or 443)
    if not ips:
        raise _bad(f"base_url host does not resolve: {parts.hostname}")
    if any(is_forbidden_ip(ip) for ip in ips):
        raise _bad("base_url resolves to a private/internal address")


def _validate_fields(data: dict) -> None:
    """Validate the mutable fields present in ``data`` (used for create and patch)."""
    if "peer_id" in data:
        if not _SLUG.match(data["peer_id"] or ""):
            raise _bad("peer_id must be a lowercase slug (a-z 0-9 -, ≤63 chars)")
    if "base_url" in data and data["base_url"] is not None:
        _validate_base_url(data["base_url"])
    if "adapter" in data and data["adapter"] is not None and data["adapter"] not in _ADAPTERS:
        raise _bad(f"adapter must be one of {sorted(_ADAPTERS)}")
    if "mod_path" in data and data["mod_path"] is not None:
        mp = data["mod_path"]
        if mp and not mp.startswith("/"):
            raise _bad("mod_path must start with '/' (or be empty)")
    if "timeout_ms" in data and data["timeout_ms"] is not None:
        t = data["timeout_ms"]
        if not isinstance(t, int) or isinstance(t, bool) or not (0 < t <= 60000):
            raise _bad("timeout_ms must be an int in (0, 60000]")
    # Auth: Vault-reference only. A kind implies a secret_ref; apikey_param needs a name.
    kind = data.get("auth_kind")
    if kind is not None:
        if kind not in _AUTH_KINDS:
            raise _bad(f"auth_kind must be one of {sorted(_AUTH_KINDS)}")
        if not (data.get("auth_secret_ref") or "").strip():
            raise _bad("auth_secret_ref (env-var name) is required when auth_kind is set")
        if kind == "apikey_param" and not (data.get("auth_name") or "").strip():
            raise _bad("auth_name (query-param name) is required for apikey_param")


async def _get_row(db: AsyncSession, peer_id: str) -> FederationPeer:
    row = (await db.execute(
        select(FederationPeer).where(FederationPeer.peer_id == peer_id)
    )).scalar_one_or_none()
    if row is None:
        # A config peer id reaching here is a 409, not a 404: it exists but isn't editable.
        if any(p.id == peer_id for p in get_federation_peers()):
            raise HTTPException(status_code=409, detail="config peer — manage it in FEDERATION_PEERS_JSON, not here")
        raise HTTPException(status_code=404, detail="peer not found")
    return row


@router.get("/peers", summary="List admin-managed (DB) federated peers")
async def list_peers(_: User = Depends(_require_admin), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(FederationPeer).order_by(FederationPeer.created_at))).scalars().all()
    return {"peers": [_peer_out(r) for r in rows]}


@router.post("/peers", status_code=201, summary="Add a federated peer (admin)")
async def create_peer(
    body: PeerIn, user: User = Depends(_require_admin), db: AsyncSession = Depends(get_db)
):
    data = body.model_dump()
    _validate_fields(data)
    # Uniqueness: not an existing DB peer and not shadowing a config peer id.
    if any(p.id == body.peer_id for p in get_federation_peers()):
        raise HTTPException(status_code=409, detail="peer_id collides with a config peer")
    if (await db.execute(select(FederationPeer).where(FederationPeer.peer_id == body.peer_id))).scalar_one_or_none():
        raise HTTPException(status_code=409, detail="peer_id already exists")
    row = FederationPeer(
        peer_id=body.peer_id, label=body.label, base_url=body.base_url,
        mod_path=body.mod_path or "/mod", adapter=body.adapter or "mod", ui_url=body.ui_url,
        timeout_ms=body.timeout_ms, enabled=body.enabled,
        auth_kind=body.auth_kind, auth_secret_ref=body.auth_secret_ref, auth_name=body.auth_name,
        created_by=user.id,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _peer_out(row)


async def _set_config_disabled(db: AsyncSession, peer_id: str, *, disabled: bool, user_id: str) -> None:
    row = (await db.execute(
        select(FederationPeerOverride).where(FederationPeerOverride.peer_id == peer_id)
    )).scalar_one_or_none()
    if row is None:
        db.add(FederationPeerOverride(peer_id=peer_id, disabled=disabled, updated_by=user_id))
    else:
        row.disabled = disabled
        row.updated_by = user_id
    await db.commit()


@router.patch("/peers/{peer_id}", summary="Edit a DB peer, or toggle a config peer's enabled (admin)")
async def update_peer(
    peer_id: str, body: PeerPatch, user: User = Depends(_require_admin), db: AsyncSession = Depends(get_db)
):
    changes = body.model_dump(exclude_unset=True)
    # Config peers are immutable except for an admin enable/disable, stored as an override.
    if any(p.id == peer_id for p in get_federation_peers()):
        extra = set(changes) - {"enabled"}
        if extra:
            raise _bad(f"only 'enabled' can be changed on a config peer (not {sorted(extra)})")
        if "enabled" not in changes:
            raise _bad("nothing to change")
        await _set_config_disabled(db, peer_id, disabled=not changes["enabled"], user_id=user.id)
        return {"peer_id": peer_id, "managed_by": "config", "enabled": bool(changes["enabled"])}
    row = await _get_row(db, peer_id)
    _validate_fields(changes)
    for k, v in changes.items():
        setattr(row, k, v)
    await db.commit()
    await db.refresh(row)
    return _peer_out(row)


@router.delete("/peers/{peer_id}", status_code=204, summary="Remove a federated peer (admin)")
async def delete_peer(
    peer_id: str, _: User = Depends(_require_admin), db: AsyncSession = Depends(get_db)
):
    row = await _get_row(db, peer_id)
    await db.delete(row)
    await db.commit()
