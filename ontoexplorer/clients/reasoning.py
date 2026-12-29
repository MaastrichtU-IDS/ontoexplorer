"""HTTP client for the ELK reasoning service (v2)."""
from __future__ import annotations

import asyncio
import hashlib
import json as _json
import logging
import time
import httpx
import rdflib

from ontoexplorer.config import get_settings

log = logging.getLogger(__name__)


class ReasoningFailed(Exception):
    """The reasoner-service recorded a deterministic classification failure for
    this (version, reasoner) — a backend crash/OOM, an unsupported-axiom error,
    or a classification timeout. Surfaced by classify_v2 (GET /classify → 500
    'Classification failed: …') so callers can fail fast instead of retrying a
    doomed classification."""

# In-process cache for get_classification: avoids re-fetching the (often 40+ MB)
# classification JSON on every inferred-tree or MOS-search request.
# Keyed by version_id → (fetched_at, data). TTL is 10 minutes; classification
# results are immutable once computed so this is safe.
_CLASSIFICATION_CACHE: dict[str, tuple[float, dict]] = {}
_CLASSIFICATION_LOCKS: dict[str, asyncio.Lock] = {}
_CLASSIFICATION_TTL = 600.0  # seconds

# Per-IRI ELK sub/superclass results are also immutable for the lifetime of the
# version, so we cache them in Redis with a long TTL. Invalidated whenever
# `invalidate_cache(version_id)` runs (i.e. on deprecation / re-ingest).
_ELK_SUBSUP_TTL = 24 * 3600  # 24 hours


def _elk_url(path: str) -> str:
    return f"{get_settings().reasoner_service_url}{path}"


_KNOWN_REASONERS = {"rustdl", "konclude", "km"}


def classified_by(version) -> str:
    """The reasoner whose classification a version actually has.

    ``version.reasoner`` is the one that was asked for; a fallback may have answered
    instead. The reasoner-service stores results per reasoner, so anything that reads a
    stored result has to ask for this one.
    """
    markers = version.reason_repairs or {}
    for marker, reasoner in (("robot_fallback", "robot"), ("km_fallback", "km"),
                             ("rustdl_fallback", "rustdl")):
        if marker in markers:
            return reasoner
    return version.reasoner


async def list_reasoners() -> list[dict]:
    """Return the reasoner-service /reasoners payload."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(_elk_url("/reasoners"))
        resp.raise_for_status()
        return resp.json()


async def available_reasoner_names() -> set[str]:
    """Names of reasoners reporting available=true. Falls back to the known set
    if the reasoner-service can't be reached (validation must not block ingest)."""
    try:
        return {r["name"] for r in await list_reasoners() if r.get("available")}
    except Exception:
        log.warning("reasoners_unreachable_fallback_to_known_names")
        return set(_KNOWN_REASONERS)


def _elk_cache_key(kind: str, version_id: str, class_iri: str, direct: bool, reasoner: str) -> str:
    h = hashlib.blake2b(class_iri.encode(), digest_size=10).hexdigest()
    return f"elk:{kind}:{version_id}:{reasoner}:{int(direct)}:{h}"


def _get_redis_client():
    # Lazy import to avoid a hard dependency cycle (indexer also imports from here).
    from ontoexplorer.modules.search.indexer import _get_redis
    return _get_redis()



# Time allowed for sending an ontology to the service, or for reading its result.
RESULT_TIMEOUT_S = 900.0


async def classify_v2(
    graph: rdflib.Graph | str,
    version_id: str,
    reasoner: str = "rustdl",
    params: dict | None = None,
    force: bool = False,
) -> dict:
    """
    POST N-Triples to ELK service (returns 202 immediately), then poll until done.
    Max wait is reasoner_service_timeout seconds (default 3600); raises TimeoutError if exceeded.

    Re-submits the job every RESUBMIT_INTERVAL seconds if still getting 409 — this handles
    ELK service restarts that clear the in-progress set but not the Redis cache.

    ``params`` is the reasoner profile's parameter dict (e.g. rustdl
    {saturation_only, per_pair_timeout_ms, global_timeout_ms}, km {route}); each
    backend reads the keys it knows. ``force`` invalidates any cached
    classification first so changed params take effect — applied only to the
    initial submit, never the periodic re-POSTs (which would otherwise discard a
    result that completed mid-poll).

    ``graph`` may be N-Triples text, which is sent as is; prefer that for large
    ontologies (see ``oxigraph.fetch_graph_ntriples``).
    """
    params = params or {}
    ntriples = graph if isinstance(graph, str) else graph.serialize(format="nt")
    RESUBMIT_INTERVAL = 120  # re-POST if job still missing after this many seconds

    async def _submit(force_now: bool) -> dict:
        async with httpx.AsyncClient(timeout=RESULT_TIMEOUT_S) as client:
            resp = await client.post(_elk_url("/classify"),
                                     json={"ntriples": ntriples, "version_id": version_id,
                                           "reasoner": reasoner, "params": params,
                                           "force": force_now,
                                           # deprecated alias for a rolling deploy window
                                           "saturation_only": bool(params.get("saturation_only", False))})
            resp.raise_for_status()
            return resp.json()

    posted = await _submit(force)

    # If already cached (status="done"), we're done
    if posted.get("status") == "done":
        return posted

    # Poll GET /classify/{version_id} until 200 or timeout
    max_wait = get_settings().reasoner_service_timeout
    poll_interval = 5
    # Once the run is done, a poll returns the whole result, which takes minutes for
    # the largest ontologies.
    elapsed = 0
    last_resubmit = 0

    while elapsed < max_wait:
        await asyncio.sleep(poll_interval)
        elapsed += poll_interval

        # Re-POST periodically to recover from ELK restarts that lose the in-progress state
        if elapsed - last_resubmit >= RESUBMIT_INTERVAL:
            last_resubmit = elapsed
            # "done" here means it finished since the last poll: the GET below returns it.
            await _submit(False)

        async with httpx.AsyncClient(timeout=RESULT_TIMEOUT_S) as client:
            poll = await client.get(_elk_url(f"/classify/{version_id}?reasoner={reasoner}"))
        if poll.status_code == 200:
            return poll.json()
        if poll.status_code == 500:
            # The service recorded a deterministic classification failure (crash,
            # OOM, unsupported axioms, or its own timeout). Retrying just re-runs
            # the same doomed classification, so fail fast with a distinct error.
            detail = ""
            try:
                detail = poll.json().get("detail", "")
            except Exception:
                detail = (poll.text or "")[:500]
            if "Classification failed" in detail:
                raise ReasoningFailed(detail)
        if poll.status_code != 409:
            poll.raise_for_status()

    raise TimeoutError(f"ELK classification for {version_id} did not complete within {max_wait}s")


# ── Incremental EL++ reasoning sessions (km) — thin proxies to the reasoner-service ──

async def incremental_create(version_id: str, reasoner: str) -> dict:
    async with httpx.AsyncClient(timeout=600.0) as client:
        resp = await client.post(_elk_url("/incremental"),
                                 json={"version_id": version_id, "reasoner": reasoner})
        resp.raise_for_status()
        return resp.json()


async def incremental_subsumed(session_id: str, sub: str, sup: str) -> dict:
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(_elk_url(f"/incremental/{session_id}/subsumed"),
                                 json={"sub": sub, "sup": sup})
        resp.raise_for_status()
        return resp.json()


async def incremental_assert(session_id: str, sub: str, sup: str) -> dict:
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(_elk_url(f"/incremental/{session_id}/assert"),
                                 json={"sub": sub, "sup": sup})
        resp.raise_for_status()
        return resp.json()


async def incremental_assert_axioms(session_id: str, ofn: str) -> dict:
    """Add arbitrary EL++ axioms (OWL functional syntax) to the session."""
    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(_elk_url(f"/incremental/{session_id}/assert_axioms"),
                                 json={"ofn": ofn})
        resp.raise_for_status()
        return resp.json()


async def incremental_retract(session_id: str, clause_ids: list[int]) -> dict:
    """Remove previously-asserted clauses (by the ids assert returned)."""
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(_elk_url(f"/incremental/{session_id}/change"),
                                 json={"add_clauses": [], "remove_clause_ids": clause_ids})
        resp.raise_for_status()
        return resp.json()


async def incremental_close(session_id: str) -> dict:
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.delete(_elk_url(f"/incremental/{session_id}"))
        resp.raise_for_status()
        return resp.json()


# Subsumption is served from the DURABLE Oxigraph store, not the reasoner's
# TTL'd classification cache. reason_ontology persists the full inferred closure
# as rdfs:subClassOf triples into the version's `:inferred` named graph (and the
# asserted graph holds the asserted-direct edges); the union of the two is the
# complete transitive hierarchy. Reading from there means subsumption never
# "goes cold" when the reasoner's 30-day Redis cache expires — the reasoning we
# already computed is not lost.
_RDFS_SUBCLASSOF = "http://www.w3.org/2000/01/rdf-schema#subClassOf"
_OWL_THING_IRI = "http://www.w3.org/2002/07/owl#Thing"


def _oxi_related(ontology_id: str, version_id: str, class_iri: str,
                 want_subclasses: bool, direct: bool) -> list[str]:
    """Sub- (or super-) classes of class_iri from Oxigraph (asserted ∪ inferred).

    Scoped to this version's two EXACT content graphs (asserted + inferred) so the
    query hits the graph index — never materialising a widely-reused class's edges
    across the whole fleet (that was ~40× slower). direct=False returns the full
    transitive set; direct=True only the immediate neighbours (a FILTER NOT EXISTS
    anti-join over the same union). owl:Thing and the class itself are excluded.

    Equivalent classes are each other's superclasses. For direct=True they share one
    position: they do not hide each other, and class_iri's own equivalents are left
    out unless that link was asserted.
    """
    from ontoexplorer.clients.oxigraph import sparql_query, graph_iri
    import pyoxigraph

    sub = _RDFS_SUBCLASSOF
    ga = graph_iri(ontology_id, version_id, inferred=False)
    gi = graph_iri(ontology_id, version_id, inferred=True)

    def over_version(tp: str) -> str:
        # The triple pattern matched in EITHER the asserted or the inferred graph.
        return f"{{ {{ GRAPH <{ga}> {{ {tp} }} }} UNION {{ GRAPH <{gi}> {{ {tp} }} }} }}"

    main = f"?x <{sub}> <{class_iri}>" if want_subclasses else f"<{class_iri}> <{sub}> ?x"
    excl = f'FILTER(?x != <{class_iri}> && ?x != <{_OWL_THING_IRI}>)'
    if not direct:
        q = f"SELECT DISTINCT ?x WHERE {{ {over_version(main)} {excl} }}"
    else:
        if want_subclasses:
            s1, s2 = f"?x <{sub}> ?mid", f"?mid <{sub}> <{class_iri}>"
            r1, r2 = f"?mid <{sub}> ?x", f"<{class_iri}> <{sub}> ?mid"
            back = f"<{class_iri}> <{sub}> ?x"
        else:
            s1, s2 = f"<{class_iri}> <{sub}> ?mid", f"?mid <{sub}> ?x"
            r1, r2 = f"?mid <{sub}> <{class_iri}>", f"?x <{sub}> ?mid"
            back = f"?x <{sub}> <{class_iri}>"
        q = (f"SELECT DISTINCT ?x WHERE {{ {over_version(main)} {excl} "
             f"FILTER NOT EXISTS {{ {over_version(s1)} {over_version(s2)} "
             f"FILTER(?mid != <{class_iri}> && ?mid != ?x && ?mid != <{_OWL_THING_IRI}>) "
             f"FILTER NOT EXISTS {over_version(r1)} FILTER NOT EXISTS {over_version(r2)} }} "
             f"FILTER(EXISTS {{ GRAPH <{ga}> {{ {main} }} }} || NOT EXISTS {over_version(back)}) }}")
    out: list[str] = []
    for sol in sparql_query(q):
        x = sol["x"]
        if isinstance(x, pyoxigraph.NamedNode):
            out.append(x.value)
    return out


async def superclasses(ontology_id: str, version_id: str, class_iri: str,
                       direct: bool = False, reasoner: str = "rustdl") -> dict:
    """All (or direct-only) inferred superclasses of class_iri, read from the durable
    Oxigraph store (see `_oxi_related`).

    A short Redis read-through cache (`elk:super:…`, 24h TTL) avoids repeating the
    SPARQL for hot IRIs; on expiry it simply re-reads Oxigraph, so it is never
    permanently cold. `reasoner` is accepted for signature compatibility.
    """
    r = _get_redis_client()
    key = _elk_cache_key("super", version_id, class_iri, direct, reasoner)
    cached = await asyncio.to_thread(r.get, key)
    if cached:
        return _json.loads(cached)
    data = {"superclasses": await asyncio.to_thread(
        _oxi_related, ontology_id, version_id, class_iri, False, direct)}
    await asyncio.to_thread(r.set, key, _json.dumps(data), _ELK_SUBSUP_TTL)
    return data


async def subclasses(ontology_id: str, version_id: str, class_iri: str,
                     direct: bool = False, reasoner: str = "rustdl") -> dict:
    """All (or direct-only) inferred subclasses of class_iri, from the durable
    Oxigraph store. Cached identically to `superclasses`."""
    r = _get_redis_client()
    key = _elk_cache_key("sub", version_id, class_iri, direct, reasoner)
    cached = await asyncio.to_thread(r.get, key)
    if cached:
        return _json.loads(cached)
    data = {"subclasses": await asyncio.to_thread(
        _oxi_related, ontology_id, version_id, class_iri, True, direct)}
    await asyncio.to_thread(r.set, key, _json.dumps(data), _ELK_SUBSUP_TTL)
    return data


async def consistency(version_id: str, reasoner: str = "rustdl") -> dict:
    """Return consistency check result including unsatisfiable classes."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(_elk_url(f"/classify/{version_id}/consistency?reasoner={reasoner}"))
        if resp.status_code == 409:
            raise ReasoningNotReadyError(version_id)
        resp.raise_for_status()
    return resp.json()


async def request_justification(
    version_id: str,
    sub: str,
    sup: str | None,
    max_justifications: int = 1,
    reasoner: str = "rustdl",
    cache_only: bool = False,
) -> dict:
    """
    Request justification computation from the reasoner service.

    With ``cache_only`` the service returns the cached result if present, or a
    ``{"cached": False}`` miss marker without computing — cheap enough to call
    from a live HTTP handler. Without it the call is long-running and must be
    driven from a Celery task, never an HTTP handler.
    """
    body: dict = {"sub": sub, "max_justifications": max_justifications, "reasoner": reasoner}
    if sup:
        body["sup"] = sup
    else:
        body["type"] = "unsatisfiable"
    if cache_only:
        body["cache_only"] = True

    # A cache peek is a fast Redis read; the full compute needs the long buffer.
    timeout = 10 if cache_only else get_settings().reasoner_service_timeout + 60
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            _elk_url(f"/classify/{version_id}/justification"),
            json=body,
        )
        if resp.status_code == 422:
            detail = resp.json().get("detail", "reasoner does not support justifications")
            return {"justifications": [], "reasoning_available": False, "reason": detail}
        if resp.status_code == 409:
            raise ReasoningNotReadyError(version_id)
        resp.raise_for_status()
    return resp.json()


async def invalidate_cache(version_id: str) -> None:
    """Invalidate ELK in-process cache, Redis sub/super cache, and ELK-side cache."""
    _CLASSIFICATION_CACHE.pop(version_id, None)
    _CLASSIFICATION_LOCKS.pop(version_id, None)

    # Drop the per-IRI sub/super Redis cache for this version.
    def _drop_elk_keys() -> None:
        r = _get_redis_client()
        for kind in ("sub", "super"):
            for k in r.scan_iter(f"elk:{kind}:{version_id}:*", count=500):
                r.delete(k)

    await asyncio.to_thread(_drop_elk_keys)

    async with httpx.AsyncClient(timeout=10.0) as client:
        await client.delete(_elk_url(f"/classify/{version_id}"))


async def health_check() -> bool:
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(_elk_url("/health"))
            return resp.status_code == 200 and resp.json().get("redis") == "ok"
    except Exception:
        return False


async def get_classification(version_id: str, reasoner: str = "rustdl") -> dict:
    """Fetch the full ClassificationResult JSON from the ELK service cache.

    Returns the raw dict with keys: superclasses, subclasses, direct_superclasses,
    direct_subclasses, unsatisfiable, class_count, proof_traces, etc.

    Results are cached in-process for _CLASSIFICATION_TTL seconds to avoid
    repeatedly fetching large (40+ MB) payloads on every tree or search request.
    The cache is keyed by version_id alone (not reasoner) since a version's
    reasoner is immutable, so version_id -> reasoner is a 1:1 mapping.

    Raises ReasoningNotReadyError if the version has not been classified yet.
    """
    now = time.monotonic()
    cached = _CLASSIFICATION_CACHE.get(version_id)
    if cached and (now - cached[0]) < _CLASSIFICATION_TTL:
        return cached[1]

    # Per-version lock prevents a thundering herd when multiple requests arrive
    # simultaneously for the same uncached version.
    if version_id not in _CLASSIFICATION_LOCKS:
        _CLASSIFICATION_LOCKS[version_id] = asyncio.Lock()
    async with _CLASSIFICATION_LOCKS[version_id]:
        # Re-check under lock in case another coroutine just populated it.
        cached = _CLASSIFICATION_CACHE.get(version_id)
        if cached and (now - cached[0]) < _CLASSIFICATION_TTL:
            return cached[1]

        url = f"{_elk_url('')}/classify/{version_id}?reasoner={reasoner}"
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.get(url)
        if resp.status_code in (404, 409):
            raise ReasoningNotReadyError(version_id)
        resp.raise_for_status()
        data = resp.json()
        _CLASSIFICATION_CACHE[version_id] = (time.monotonic(), data)
        return data


class ReasoningNotReadyError(Exception):
    def __init__(self, version_id: str):
        super().__init__(f"Reasoning not yet completed for version {version_id}")
        self.version_id = version_id


class ClassNotFoundError(Exception):
    def __init__(self, class_iri: str):
        super().__init__(f"Class {class_iri} not found in classification index")
        self.class_iri = class_iri
