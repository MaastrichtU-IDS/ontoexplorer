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
# A hung Redis degrades to a cache miss, never eating the fan-out budget.
_CACHE_TIMEOUT_S = 0.25
_HYDRA_TOTAL = _ad._HYDRA + "totalItems"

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


async def _cached_probe(peer: Peer) -> dict:
    """Cache-then-live probe for one peer. Returns the probe dict."""
    key = _cache_key(peer)
    try:
        cached = await asyncio.wait_for(asyncio.to_thread(_cache_get, key), _CACHE_TIMEOUT_S)
    except asyncio.TimeoutError:
        cached = None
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
        # Probe only the enabled peers (concurrently); keep a result per peer.
        enabled = [m for m in managed if m.enabled]
        peers_probed = len(enabled)
        results: dict[int, tuple] = {}
        if enabled:
            budget_s = settings.federation_fanout_timeout_ms / 1000.0
            tasks = [asyncio.ensure_future(_cached_probe(m.peer)) for m in enabled]
            _done, pending = await asyncio.wait(tasks, timeout=budget_s)
            for t in pending:
                t.cancel()
            for m, task in zip(enabled, tasks):
                if task in pending or task.cancelled():
                    results[id(m)] = ("timeout", int(budget_s * 1000), None, None)
                elif task.exception() is not None:
                    logger.warning("federation overview: peer %s probe raised: %r", m.peer.id, task.exception())
                    results[id(m)] = ("error", 0, None, None)
                else:
                    r = task.result()
                    results[id(m)] = (r["status"], r["took_ms"], r["total"], r["checked_at"])

        for m in managed:
            if m.enabled:
                status, took_ms, total, checked_at = results[id(m)]
                if status in _RESPONDING:
                    responding += 1
                    if total:
                        reachable_total += total
            else:
                status, took_ms, total, checked_at = "disabled", 0, None, None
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


async def browse_peer_artefacts(
    peer: Peer, page: int, page_size: int, q: str | None = None
) -> dict:
    """One page of a peer's catalogue for in-app browsing.

    GETs ``{base_url}{mod_path}/artefacts?page=&page_size=`` (optionally ``&q=``),
    authed + SSRF-guarded, and normalises the members to :class:`ArtefactRow` via
    the peer's adapter. ``total`` is the peer's ``hydra:totalItems`` (or ``None``).
    Never raises on a peer: a failure yields an empty page with ``status``.
    """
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
