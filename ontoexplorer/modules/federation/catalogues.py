"""Federated catalogues overview: a directory of the local catalogue plus every
configured federated peer, each with a cached health probe and artefact count.

Unlike the search fan-out (:mod:`ontoexplorer.modules.federation.service`), this
needs no query. It probes each peer's MOD-API collection
(``{base_url}{mod_path}/artefacts?page_size=1``) for its ``hydra:totalItems`` and
liveness, so the Sources tab can render a real overview the instant it opens.
Probes run concurrently under the fan-out budget, are cached in Redis
(best-effort), and never raise: a slow or broken peer becomes a ``status``, not an
error, and contributes no count.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone

from ontoexplorer.config import get_settings
from ontoexplorer.modules.federation import adapters as _ad
from ontoexplorer.modules.federation import client
from ontoexplorer.modules.federation.client import FederationFetchError
from ontoexplorer.modules.federation.config import ManagedPeer, Peer, get_federation_peers
from ontoexplorer.modules.federation.models import CatalogueOverview

logger = logging.getLogger(__name__)

_CACHE_PREFIX = "federation:overview"
_BROWSE_CACHE_PREFIX = "federation:browse"
# A hung Redis degrades to a cache miss, never eating the fan-out budget.
_CACHE_TIMEOUT_S = 0.25
_HYDRA_TOTAL = _ad._HYDRA + "totalItems"

# Page size the warm task pre-caches and the /ontologies list-browse requests.
# Kept in lock-step with the frontend's browse page size (Ontologies.tsx
# BROWSE_PAGE_SIZE) so a warmed page-1 is a cache HIT for the first list render.
BROWSE_WARM_PAGE_SIZE = 50

LOCAL_ID = "local"
LOCAL_LABEL = "OntoExplorer"
# Peer probe outcomes that count as "the peer answered".
_RESPONDING = frozenset({"ok", "empty"})


def _redis():
    from ontoexplorer.modules.search.indexer import _get_redis

    return _get_redis()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _coerce_int(v: object) -> int | None:
    """A non-negative int from a JSON-LD scalar (bare int, ``"137"``, or
    ``{"@value": 137}``); anything else (incl. bools) yields ``None``."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v >= 0 else None
    if isinstance(v, str):
        s = v.strip()
        return int(s) if s.isdigit() else None
    if isinstance(v, dict):
        return _coerce_int(v.get("@value"))
    return None


def _parse_total(doc: object) -> int | None:
    """``hydra:totalItems`` from a MOD-API collection document.

    The value may sit on the top-level node or on a ``hydra:Collection`` node
    inside ``@graph`` (our own MOD-API frames it the latter way). Predicate
    spelling is normalised through the document's ``@context`` so compact
    (``hydra:totalItems``) and expanded framings both parse.
    """
    if not isinstance(doc, dict):
        return None
    ctx = _ad._context_map(doc)
    nodes = [doc]
    nodes += [g for g in _ad._as_list(doc.get("@graph")) if isinstance(g, dict)]
    for n in nodes:
        norm = _ad._normalise(n, ctx)
        for v in _ad._as_list(norm.get(_HYDRA_TOTAL)):
            iv = _coerce_int(v)
            if iv is not None:
                return iv
    return None


def _mod_root(peer: Peer) -> str:
    return (peer.base_url.rstrip("/") + (peer.mod_path or "")).rstrip("/")


def _type_label(peer: Peer) -> str:
    return "MOD-API · DCAT2" if (peer.adapter or "").lower() == "dcat2" else "MOD-API"


async def _probe(peer: Peer) -> tuple[str, int, int | None]:
    """Live probe of one peer: ``(status, took_ms, total)``. Never raises.

    ``status`` is ``ok`` | ``unauthorized`` | ``timeout`` | ``error``; ``total`` is
    the peer's ``hydra:totalItems`` or ``None`` when it reports none.
    """
    t0 = time.monotonic()
    url = f"{_mod_root(peer)}/artefacts?page_size=1"
    try:
        doc = await client.fetch_mod_json(peer, url)
    except FederationFetchError as exc:
        took = int((time.monotonic() - t0) * 1000)
        status = {"timeout": "timeout", "unauthorized": "unauthorized"}.get(exc.reason, "error")
        return status, took, None
    except Exception:  # defensive: a probe must never break the overview
        return "error", int((time.monotonic() - t0) * 1000), None
    took = int((time.monotonic() - t0) * 1000)
    return "ok", took, _parse_total(doc)


def _cache_key(peer: Peer) -> str:
    return f"{_CACHE_PREFIX}:{peer.id}"


def _cache_get(key: str) -> dict | None:
    try:
        raw = _redis().get(key)
        return json.loads(raw) if raw else None
    except Exception as exc:  # best-effort: any cache problem is a miss
        logger.debug("overview cache read failed for %s: %s", key, exc)
        return None


def _cache_set(key: str, data: dict, ttl: int) -> None:
    try:
        _redis().setex(key, ttl, json.dumps(data))
    except Exception as exc:  # best-effort
        logger.debug("overview cache write failed for %s: %s", key, exc)


async def _cache_get_async(key: str) -> dict | None:
    """Cache read bounded by a short timeout (a hung Redis is a miss)."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(_cache_get, key), _CACHE_TIMEOUT_S)
    except asyncio.TimeoutError:
        return None


async def peer_health(peer: Peer) -> dict:
    """Cache-then-live health probe for one peer — the per-peer endpoint's worker.

    The overview itself never calls this (it reads cache only); the client calls
    ``GET /federation/peers/{id}/health`` for each ``pending`` peer, which runs this
    and caches the result for subsequent overview reads."""
    return await _cached_probe(peer)


async def _cached_probe(peer: Peer) -> dict:
    """Cache-then-live probe for one peer. Returns the probe dict."""
    key = _cache_key(peer)
    cached = await _cache_get_async(key)
    if cached is not None:
        return cached
    status, took_ms, total = await _probe(peer)
    data = {"status": status, "took_ms": took_ms, "total": total, "checked_at": _now_iso()}
    try:
        await asyncio.wait_for(
            asyncio.to_thread(_cache_set, key, data, get_settings().federation_overview_cache_ttl_s),
            _CACHE_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        pass
    return data


async def catalogues_overview(
    local_total: int,
    managed: list[ManagedPeer] | None = None,
    peers: list[Peer] | None = None,
) -> dict:
    """Directory of the local catalogue + each federated peer (health + counts).

    ``local_total`` is this instance's own artefact count (computed by the caller).
    ``managed`` is the hybrid roster (config ∪ DB; see
    :func:`ontoexplorer.modules.federation.registry.get_managed_peers`); the legacy
    ``peers`` arg (config peers only) is still accepted and wrapped as enabled config
    peers. Enabled peers are probed concurrently under the fan-out budget; disabled
    peers are listed (greyed) but never probed. Never raises on a peer.
    """
    settings = get_settings()
    if managed is None:
        base = peers if peers is not None else get_federation_peers()
        managed = [ManagedPeer(p, enabled=True, managed_by="config") for p in base]

    local = CatalogueOverview(
        id=LOCAL_ID, label=LOCAL_LABEL, kind="local", managed_by="config",
        adapter=None, type_label="This instance", base_url=None, ui_url=None,
        enabled=True, status="local", took_ms=0, total=local_total, checked_at=_now_iso(),
    )
    cats: list[CatalogueOverview] = [local]
    responding = 0
    reachable_total = local_total or 0
    peers_probed = 0

    if managed and settings.federation_enabled:
        enabled = [m for m in managed if m.enabled]
        peers_probed = len(enabled)
        # Cache-only reads (fast): the overview never blocks on a live probe, so the
        # tab renders immediately. An uncached peer is reported "pending"; the client
        # then fetches its health per-peer (GET /peers/{id}/health), which runs the
        # live probe and caches it for subsequent overview reads.
        cached = (
            await asyncio.gather(*[_cache_get_async(_cache_key(m.peer)) for m in enabled])
            if enabled else []
        )
        cache_by_id = {m.peer.id: c for m, c in zip(enabled, cached)}
        for m in managed:
            if not m.enabled:
                status, took_ms, total, checked_at = "disabled", 0, None, None
            else:
                c = cache_by_id.get(m.peer.id)
                if c is None:
                    status, took_ms, total, checked_at = "pending", 0, None, None
                else:
                    status, took_ms, total, checked_at = c["status"], c["took_ms"], c["total"], c["checked_at"]
                    if status in _RESPONDING:
                        responding += 1
                        if total:
                            reachable_total += total
            cats.append(CatalogueOverview(
                id=m.peer.id, label=m.peer.label, kind="federated", managed_by=m.managed_by,
                adapter=m.peer.adapter, type_label=_type_label(m.peer),
                base_url=m.peer.base_url, ui_url=m.peer.ui_url, enabled=m.enabled,
                status=status, took_ms=took_ms, total=total, checked_at=checked_at,
            ))

    return {
        "catalogues": [c.model_dump(mode="json") for c in cats],
        "peers_total": peers_probed,
        "peers_responding": responding,
        "reachable_total": reachable_total,
        "federation_enabled": settings.federation_enabled,
    }


def _browse_cache_key(peer: Peer, page: int, page_size: int, q: str | None) -> str:
    ql = (q or "").strip().lower()
    return f"{_BROWSE_CACHE_PREFIX}:{peer.id}:{page}:{page_size}:{ql}"


def _browse_cache_get(key: str) -> dict | None:
    """Read a cached browse page. Returns the ``{results, total, status}`` dict with
    ``results`` re-validated to :class:`ArtefactRow`, or ``None`` on any miss/error."""
    from ontoexplorer.modules.federation.models import ArtefactRow

    try:
        raw = _redis().get(key)
        if not raw:
            return None
        data = json.loads(raw)
        return {
            "results": [ArtefactRow.model_validate(d) for d in data.get("results", [])],
            "total": data.get("total"),
            "status": data.get("status", "ok"),
        }
    except Exception as exc:  # best-effort: any cache problem is a miss
        logger.debug("browse cache read failed for %s: %s", key, exc)
        return None


def _browse_cache_set(key: str, out: dict, ttl: int) -> None:
    try:
        payload = json.dumps({
            "results": [r.model_dump(mode="json") for r in out["results"]],
            "total": out["total"],
            "status": out["status"],
        })
        _redis().setex(key, ttl, payload)
    except Exception as exc:  # best-effort
        logger.debug("browse cache write failed for %s: %s", key, exc)


async def _browse_live(peer: Peer, page: int, page_size: int, q: str | None) -> dict:
    """Live fetch of one browse page (no cache). Never raises on a peer."""
    from urllib.parse import urlencode

    params = {"page": str(page), "page_size": str(page_size)}
    if q and q.strip():
        params["q"] = q.strip()
    url = f"{_mod_root(peer)}/artefacts?{urlencode(params)}"
    try:
        doc = await client.fetch_mod_json(peer, url)
    except FederationFetchError as exc:
        status = {"timeout": "timeout", "unauthorized": "unauthorized"}.get(exc.reason, "error")
        return {"results": [], "total": None, "status": status}
    except Exception:
        return {"results": [], "total": None, "status": "error"}
    rows = _ad.adapter_for(peer.adapter)(doc, peer)
    return {"results": rows, "total": _parse_total(doc), "status": "ok"}


async def browse_peer_artefacts(
    peer: Peer, page: int, page_size: int, q: str | None = None, *, use_cache: bool = True
) -> dict:
    """One page of a peer's catalogue for in-app browsing (cache-then-live).

    GETs ``{base_url}{mod_path}/artefacts?page=&page_size=`` (optionally ``&q=``),
    authed + SSRF-guarded, and normalises the members to :class:`ArtefactRow` via
    the peer's adapter. ``total`` is the peer's ``hydra:totalItems`` (or ``None``).
    Never raises on a peer: a failure yields an empty page with ``status``.

    A successful page is cached in Redis (``federation_overview_cache_ttl_s``,
    best-effort) so repeat views — and the pre-warm beat task — make AgroPortal's
    ~5s cold fetch a one-time cost. Only ``status=="ok"`` pages are cached: a
    transient failure is never pinned for the TTL. ``use_cache=False`` forces a
    live fetch (the warm task uses it to refresh, then re-caches)."""
    key = _browse_cache_key(peer, page, page_size, q)
    if use_cache:
        try:
            cached = await asyncio.wait_for(
                asyncio.to_thread(_browse_cache_get, key), _CACHE_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            cached = None
        if cached is not None:
            return cached
    out = await _browse_live(peer, page, page_size, q)
    if out["status"] == "ok":
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    _browse_cache_set, key, out, get_settings().federation_overview_cache_ttl_s
                ),
                _CACHE_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            pass
    return out


async def warm_peer_browse(peer: Peer, page_size: int = BROWSE_WARM_PAGE_SIZE) -> dict:
    """Refresh and cache page 1 of a peer's unfiltered browse + its health probe.

    Called by the ``warm_federation_browse`` beat task. Forces a live browse fetch
    (``use_cache=False``) so the cache is refreshed within its TTL, and re-runs the
    health probe (which the overview and the ``pending`` per-peer fetch read). Never
    raises on a peer."""
    browse = await browse_peer_artefacts(peer, 1, page_size, None, use_cache=False)
    # Refresh the overview's cached health too (clear first so _cached_probe re-probes).
    try:
        await asyncio.wait_for(
            asyncio.to_thread(lambda: _redis().delete(_cache_key(peer))), _CACHE_TIMEOUT_S
        )
    except Exception:
        pass
    health = await _cached_probe(peer)
    return {"browse_status": browse["status"], "browse_total": browse["total"],
            "health_status": health["status"]}
