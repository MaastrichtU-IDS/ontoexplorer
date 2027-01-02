"""Ontologies REST API — submit, list, metadata, versions, terms, download, deprecate."""

import asyncio
import re

import httpx

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ontoexplorer.clients.reasoning import (
    ClassNotFoundError,
    ReasoningNotReadyError,
    classified_by,
    list_reasoners as elk_list_reasoners,
    request_justification as elk_request_justification,
    subclasses as elk_subclasses,
    superclasses as elk_superclasses,
)
from ontoexplorer.database import get_db
from ontoexplorer.models.db import Ontology, OntologyVersion, User
from ontoexplorer.clients.sparql_iri import is_safe_iri
from ontoexplorer.modules.auth.dependencies import (
    get_current_user,
    reject_api_key_auth,
    require_auth,
    require_uploader,
)

from ontoexplorer.logging_config import get_logger

log = get_logger(__name__)

router = APIRouter(prefix="/api/v1/ontologies", tags=["ontologies"])

# Separate top-level router (not nested under /ontologies) so the reasoner
# catalog lives at /api/v1/reasoners — a passthrough proxy to the
# reasoner-service's own /reasoners route (SP3 Task 4).
reasoners_router = APIRouter(prefix="/api/v1", tags=["reasoners"])


@reasoners_router.get("/reasoners", summary="List available reasoners")
async def list_reasoners():
    # Instances deployed without a reasoner-service (reasoner_service_url left at
    # its default, pointing nowhere) must not 500 this catalog endpoint: the
    # frontend reasoner picker treats an empty list as "no reasoners available"
    # and degrades gracefully. Only transport failures (connection refused,
    # timeout) are swallowed; a reachable-but-erroring service still surfaces.
    try:
        return await elk_list_reasoners()
    except httpx.RequestError:
        log.warning("reasoners_service_unreachable_returning_empty")
        return []

_RDF_FORMATS = {"text/turtle": "turtle", "application/rdf+xml": "xml", "application/n-triples": "nt"}

# ── OWL class-expression resolver ─────────────────────────────────────────────

_OWL = "http://www.w3.org/2002/07/owl#"
_RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"


def _rdf_list_items(store, graph_node, list_node) -> list:
    """Walk an rdf:List and return its items as pyoxigraph term objects."""
    import pyoxigraph
    RDF_FIRST = pyoxigraph.NamedNode(_RDF + "first")
    RDF_REST  = pyoxigraph.NamedNode(_RDF + "rest")
    RDF_NIL   = pyoxigraph.NamedNode(_RDF + "nil")
    items, current = [], list_node
    for _ in range(200):
        if isinstance(current, pyoxigraph.NamedNode) and current.value == RDF_NIL.value:
            break
        firsts = list(store.quads_for_pattern(current, RDF_FIRST, None, graph_node))
        if firsts:
            items.append(firsts[0].object)
        rests = list(store.quads_for_pattern(current, RDF_REST, None, graph_node))
        current = rests[0].object if rests else None
        if current is None:
            break
    return items


def _build_class_expr(store, graph_node, node, label_fn, depth: int = 0) -> dict:
    """Recursively build an AST dict for a pyoxigraph node (OWL class expression)."""
    import pyoxigraph
    if depth > 10:
        return {"type": "unknown"}

    if isinstance(node, pyoxigraph.NamedNode):
        return {"type": "named", "iri": node.value, "label": label_fn(node.value)}

    if not isinstance(node, pyoxigraph.BlankNode):
        return {"type": "literal", "value": node.value if hasattr(node, "value") else str(node)}

    # Collect all predicates of this blank node
    props: dict[str, list] = {}
    for quad in store.quads_for_pattern(node, None, None, graph_node):
        props.setdefault(quad.predicate.value, []).append(quad.object)

    # Restriction (owl:onProperty present)
    on_prop_list = props.get(_OWL + "onProperty", [])
    if on_prop_list:
        prop_ast = _build_class_expr(store, graph_node, on_prop_list[0], label_fn, depth + 1)

        for owl_pred, kw in [(_OWL + "someValuesFrom", "some"), (_OWL + "allValuesFrom", "only")]:
            fl = props.get(owl_pred, [])
            if fl:
                return {"type": kw, "property": prop_ast,
                        "filler": _build_class_expr(store, graph_node, fl[0], label_fn, depth + 1)}

        hv = props.get(_OWL + "hasValue", [])
        if hv:
            return {"type": "value", "property": prop_ast,
                    "filler": _build_class_expr(store, graph_node, hv[0], label_fn, depth + 1)}

        for owl_pred, kw in [
            # OWL 2 exact cardinality is owl:cardinality / owl:qualifiedCardinality
            # (there is no owl:exactCardinality / owl:exactQualifiedCardinality) —
            # using the wrong term made every `exactly n` restriction render as `?`.
            (_OWL + "minCardinality", "min"), (_OWL + "maxCardinality", "max"),
            (_OWL + "cardinality", "exactly"),
            (_OWL + "minQualifiedCardinality", "min"), (_OWL + "maxQualifiedCardinality", "max"),
            (_OWL + "qualifiedCardinality", "exactly"),
        ]:
            cl = props.get(owl_pred, [])
            if cl:
                n = cl[0].value if hasattr(cl[0], "value") else str(cl[0])
                result: dict = {"type": kw, "property": prop_ast, "n": n}
                on_cls = props.get(_OWL + "onClass", [])
                if on_cls:
                    result["filler"] = _build_class_expr(store, graph_node, on_cls[0], label_fn, depth + 1)
                return result

        return {"type": "unknown"}

    # Complement
    comp = props.get(_OWL + "complementOf", [])
    if comp:
        return {"type": "not", "operand": _build_class_expr(store, graph_node, comp[0], label_fn, depth + 1)}

    # Intersection / Union
    for owl_pred, kw in [(_OWL + "intersectionOf", "and"), (_OWL + "unionOf", "or")]:
        ll = props.get(owl_pred, [])
        if ll:
            items = _rdf_list_items(store, graph_node, ll[0])
            return {"type": kw, "operands": [
                _build_class_expr(store, graph_node, it, label_fn, depth + 1) for it in items
            ]}

    # OneOf
    oo = props.get(_OWL + "oneOf", [])
    if oo:
        items = _rdf_list_items(store, graph_node, oo[0])
        return {"type": "one_of", "individuals": [
            _build_class_expr(store, graph_node, it, label_fn, depth + 1) for it in items
        ]}

    # Datatype restriction: onDatatype + withRestrictions facets, e.g.
    # xsd:decimal[>= 0.0 , <= 1.0]. Each withRestrictions list item is a blank
    # node carrying a single facet predicate -> literal value.
    on_dt = props.get(_OWL + "onDatatype", [])
    if on_dt:
        datatype = _build_class_expr(store, graph_node, on_dt[0], label_fn, depth + 1)
        facets: list[dict] = []
        wr = props.get(_OWL + "withRestrictions", [])
        if wr:
            for item in _rdf_list_items(store, graph_node, wr[0]):
                for fq in store.quads_for_pattern(item, None, None, graph_node):
                    pred = fq.predicate.value
                    fname = pred.split("#")[-1] if "#" in pred else pred.rstrip("/").split("/")[-1]
                    val = fq.object.value if hasattr(fq.object, "value") else str(fq.object)
                    facets.append({"facet": fname, "value": val})
        return {"type": "datatype_restriction", "datatype": datatype, "facets": facets}

    return {"type": "unknown"}


# ── Expression-internal label resolution (entity_index overlay) ───────────────
# Named IRIs that appear only INSIDE a class expression — a restriction's
# onProperty / filler, an and/or operand, a general class axiom — are discovered
# late in `_build_class_expr` / `render_class_expression`, after the term's
# targeted entity_index prefetch (`_pre_iris`) and against the blank-node closure
# store, which carries no named-IRI rdfs:label. Both render such IRIs as the raw
# local name, so an axiom shows half-labelled (e.g. `has action SubClassOf
# CLCO_0002502 some CLCO_0000108` instead of `… has subject some clinician`).
#
# These two pure helpers close that gap as a post-pass: collect every named-IRI
# label slot in the already-built structures, then overlay the entity_index
# label (the display source of truth for the rest of the page) wherever one
# exists. They walk the two label-carrying shapes produced on a term page, and
# recurse through every nested dict/list without knowing the field names:
#   • class-expression node / Manchester token — a dict carrying "iri" + "label"
#     ({"type": "named", …} or {"t": "iri", …})
#   • sibling "<x>_iri" / "<x>_label" pairs — the row shape used by the
#     domain-of (schema_properties: prop_/range_), usage (class_/filler_) and
#     class-usage (class_/property_) tables, whose plain label fields are set
#     straight from `label_fn` and so share the same fragment fallback.
def _collect_expr_iris(obj, acc: set) -> None:
    if isinstance(obj, dict):
        iri = obj.get("iri")
        if isinstance(iri, str) and (obj.get("type") == "named" or obj.get("t") == "iri"):
            acc.add(iri)
        for k, v in obj.items():
            if k.endswith("_iri") and isinstance(v, str):
                acc.add(v)
            _collect_expr_iris(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            _collect_expr_iris(v, acc)


def _apply_expr_labels(obj, labels: dict[str, str]) -> None:
    if isinstance(obj, dict):
        iri = obj.get("iri")
        if (isinstance(iri, str) and iri in labels
                and (obj.get("type") == "named" or obj.get("t") == "iri")):
            obj["label"] = labels[iri]
        for k, v in list(obj.items()):
            if k.endswith("_iri") and isinstance(v, str) and v in labels:
                _lbl_key = k[:-4] + "_label"
                if _lbl_key in obj:
                    obj[_lbl_key] = labels[v]
            _apply_expr_labels(v, labels)
    elif isinstance(obj, list):
        for v in obj:
            _apply_expr_labels(v, labels)


async def _entity_index_labels(db: AsyncSession, version_id: str, iris) -> dict[str, str]:
    """`{iri: primary_label}` from entity_index for `iris` that have a non-empty
    label, in one query. Targeted (vs. the whole-version map) so the main term
    endpoint keeps resolving only the IRIs a term actually references."""
    uniq = [i for i in dict.fromkeys(iris) if i]
    if not uniq:
        return {}
    rows = (await db.execute(
        text("SELECT iri, primary_label FROM entity_index "
             "WHERE version_id = :vid AND iri = ANY(:iris)"),
        {"vid": version_id, "iris": uniq},
    )).all()
    return {r.iri: r.primary_label for r in rows if r.primary_label}


# ── Blank-node axiom closure (oxigraph-as-a-service) ──────────────────────────
# The HTTP store proxy cannot resolve a stored blank node by label: a bound
# BlankNode term is inlined into SPARQL as `_:x`, which in query syntax is a
# fresh existential variable, so `quads_for_pattern(<bnode>, …)` matches the
# WHOLE graph. Every walker that dereferences a blank node (`_build_class_expr`,
# `_rdf_list_items`) therefore reads garbage over the proxy — e.g. it renders
# `complementOf(hasPart some Process)` as a plain `hasPart some Process`, twice.
#
# Fix: fetch a term's blank-node axiom skeleton in ONE CONSTRUCT (so every
# blank-node label in the result is internally consistent), load it into a small
# embedded store, and run the existing walkers against that. The closure emits
# only the seed's own triples plus blank-subject triples reachable through the
# axiom-internal predicates below — named fillers stay leaf IRIs, so even a class
# near the root stays tiny (SULO Object: 19 triples; GO biological_process: 45).

_RDFS = "http://www.w3.org/2000/01/rdf-schema#"

# Axiom-INTERNAL predicates, traversed transitively to reach nested structure.
# subClassOf / equivalentClass are deliberately EXCLUDED — repeating them would
# climb the class hierarchy and pull the whole ontology into the closure.
_CLOSURE_STRUCT_PP = "|".join(
    f"<{p}>" for p in (
        _OWL + "onProperty", _OWL + "someValuesFrom", _OWL + "allValuesFrom",
        _OWL + "hasValue", _OWL + "onClass", _OWL + "complementOf",
        _OWL + "intersectionOf", _OWL + "unionOf", _OWL + "oneOf",
        _OWL + "onDatatype", _OWL + "withRestrictions", _OWL + "members",
        _RDF + "first", _RDF + "rest", _OWL + "inverseOf",
    )
)
# ENTRY predicates connect a seed to an axiom root (one hop, either direction).
# The property-axiom entries (equivalentProperty, propertyChainAxiom) let a
# property page's chain/identity axioms — RDF lists and inverse-property blank
# nodes — resolve through the same closure.
_CLOSURE_ENTRY_F = " ".join(
    f"<{p}>" for p in (
        _RDFS + "subClassOf", _OWL + "equivalentClass", _OWL + "disjointWith",
        _OWL + "disjointUnionOf", _OWL + "equivalentProperty", _OWL + "propertyChainAxiom",
    )
)
_CLOSURE_ENTRY_B = " ".join(
    f"<{p}>" for p in (
        _RDFS + "subClassOf", _OWL + "equivalentClass", _OWL + "disjointWith",
    )
)


# Cap on how many named seeds a closure inlines. Each seed contributes a small
# UNION of index-anchored branches; a class page never needs more (the ancestor
# walks that pass many seeds cap their own output well below this).
_CLOSURE_MAX_SEEDS = 64


def _axiom_closure_construct(g_iri: str, seed_iris: list[str]) -> str:
    """CONSTRUCT the blank-node axiom skeleton around a set of named seeds.

    Captures, in one query so all blank-node labels are self-consistent: each
    seed's own triples, the anonymous super/equivalent/disjoint expressions
    hanging off it, and the anonymous subclasses (general class axioms) whose
    target is a seed — plus the structural closure of each. Only blank-subject
    triples (and the seeds' own) are emitted, keeping it bounded by the seeds'
    definitions rather than the graph size.

    Each seed is INLINED (not passed via VALUES): a VALUES-bound term is not
    pushed into the property-path evaluation, so `?root (struct)* ?s` degrades to
    a whole-graph path scan and times out. Inlining keeps every branch anchored
    on the seed's index entry (0.02 s vs 30 s on GO).
    """
    branches: list[str] = []
    for s in seed_iris[:_CLOSURE_MAX_SEEDS]:
        c = f"<{s}>"
        branches.append(f"{{ {c} ?p ?o . BIND({c} AS ?s) }}")
        branches.append(
            f"{{ {c} ?ef ?root . VALUES ?ef {{ {_CLOSURE_ENTRY_F} }} "
            f"FILTER(isBlank(?root)) ?root ({_CLOSURE_STRUCT_PP})* ?s . "
            f"FILTER(isBlank(?s)) ?s ?p ?o . }}"
        )
        branches.append(
            f"{{ ?root ?eb {c} . VALUES ?eb {{ {_CLOSURE_ENTRY_B} }} "
            f"FILTER(isBlank(?root)) ?root ({_CLOSURE_STRUCT_PP})* ?s . "
            f"FILTER(isBlank(?s)) ?s ?p ?o . }}"
        )
    body = " UNION ".join(branches)
    return f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ GRAPH <{g_iri}> {{ {body} }} }}"


def _bnode_walk_store(store, g_iri: str, seed_iris: list[str]):
    """Return the store to use for blank-node axiom walks of ``seed_iris``.

    When ``store`` is the HTTP proxy (which can't resolve stored blank nodes),
    materialise the seeds' axiom closure into an embedded store; otherwise the
    embedded store already walks blank nodes natively, so return it unchanged.
    """
    import pyoxigraph
    from ontoexplorer.clients.oxigraph import _HttpStoreProxy, _http_query
    from ontoexplorer.config import get_settings

    seeds = [s for s in dict.fromkeys(seed_iris) if s]
    if not seeds or not isinstance(store, _HttpStoreProxy):
        return store
    ep = get_settings().oxigraph_http_endpoint
    construct = _axiom_closure_construct(g_iri, seeds)
    triples = _http_query(ep, construct, None, [g_iri])
    gn = pyoxigraph.NamedNode(g_iri)
    local = pyoxigraph.Store()
    local.extend(
        pyoxigraph.Quad(t.subject, t.predicate, t.object, gn) for t in triples
    )
    return local


def _adc_map_via_sparql(store, g_iri: str) -> dict[str, list[str]]:
    """owl:AllDisjointClasses membership (member IRI → co-member IRIs).

    Uses property paths (``owl:members/rdf:rest*/rdf:first``) to enumerate list
    members inside a single query, so it never dereferences a blank node by
    label — unlike a `quads_for_pattern` list walk, which the HTTP proxy cannot
    resolve (it would read the whole graph for the anonymous list node).
    """
    q = f"""
        PREFIX owl: <http://www.w3.org/2002/07/owl#>
        PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
        SELECT DISTINCT ?a ?b WHERE {{ GRAPH <{g_iri}> {{
            ?adc rdf:type owl:AllDisjointClasses ;
                 owl:members/rdf:rest*/rdf:first ?a , ?b .
            FILTER(isIRI(?a) && isIRI(?b) && STR(?a) < STR(?b))
        }} }}
    """
    adc: dict[str, list[str]] = {}
    for row in store.query(q):
        a, b = row["a"].value, row["b"].value
        adc.setdefault(a, []).append(b)
        adc.setdefault(b, []).append(a)
    return adc


def _find_subclass_path(store, g_iri: str, sub_iri: str, sup_iri: str, label_fn) -> list[list[dict]]:
    """BFS over asserted rdfs:subClassOf edges to find a minimal named-class path sub → sup."""
    import pyoxigraph as ox
    from collections import deque

    RDFS_SC   = ox.NamedNode("http://www.w3.org/2000/01/rdf-schema#subClassOf")
    graph_node = ox.NamedNode(g_iri)

    queue: deque[tuple[str, list[str]]] = deque([(sub_iri, [sub_iri])])
    visited: set[str] = {sub_iri}

    while queue:
        current, path = queue.popleft()
        if len(path) > 20:
            continue
        for quad in store.quads_for_pattern(ox.NamedNode(current), RDFS_SC, None, graph_node):
            if not isinstance(quad.object, ox.NamedNode):
                continue
            nxt = quad.object.value
            if nxt == sup_iri:
                full = path + [sup_iri]
                return [[
                    {
                        "sub": {"type": "named", "iri": full[i],     "label": label_fn(full[i])},
                        "rel": "subClassOf",
                        "sup": {"type": "named", "iri": full[i + 1], "label": label_fn(full[i + 1])},
                    }
                    for i in range(len(full) - 1)
                ]]
            if nxt not in visited and len(visited) < 10_000:
                visited.add(nxt)
                queue.append((nxt, path + [nxt]))
    return []


def _bfs_as_manchester(paths: list[list[dict]]) -> list[list[str]]:
    """Flatten `_find_subclass_path`'s AST-edge paths into Manchester strings
    matching the reasoner-service's format — angle-bracketed IRIs
    ("<sub_iri> SubClassOf <sup_iri>"). Emitting IRIs (not pre-rendered labels)
    lets get_justification's `_labels_for` resolve display labels and the UI
    render clickable entity links, identical to the reasoner path."""
    out: list[list[str]] = []
    for path in paths:
        edges: list[str] = []
        for edge in path:
            sub = edge.get("sub", {})
            sup = edge.get("sup", {})
            sub_ref = f"<{sub['iri']}>" if sub.get("iri") else (sub.get("label") or "?")
            sup_ref = f"<{sup['iri']}>" if sup.get("iri") else (sup.get("label") or "?")
            rel = edge.get("rel", "subClassOf")
            edges.append(f"{sub_ref} {rel[0].upper()}{rel[1:]} {sup_ref}")
        out.append(edges)
    return out


# ── Submit ─────────────────────────────────────────────────────────────────────

class SubmitByIri(BaseModel):
    iri: str


class SubmitByUrl(BaseModel):
    url: str


@router.post("", summary="Submit ontology by IRI, URL, or file upload")
async def submit_ontology(
    request: Request,
    file: UploadFile | None = File(default=None),
    user: User = Depends(require_uploader),   # 401 if anonymous, 403 if not an allowed uploader
    db: AsyncSession = Depends(get_db),
):
    import asyncio
    from ontoexplorer.clients import reasoning as _reasoning
    from ontoexplorer.config import get_settings as _get_settings
    from ontoexplorer.modules.jobs.tasks import ingest_ontology

    content_type = request.headers.get("content-type", "")
    owner_id = user.id   # require_uploader guarantees an authorized user; ontologies are always owned
    loop = asyncio.get_event_loop()

    # Size cap on EVERY submission mode (IRI/URL fetches are already capped in the
    # worker's source_resolver; file-upload and inline `content` were not). Reject
    # early on a declared Content-Length, then again on the true received size,
    # before anything is staged to MinIO or queued. (The full receipt-time defence
    # is the ingress `client_max_body_size`; this prevents staging + worker work.)
    _cap = _get_settings().ingest_max_source_bytes
    _clen = request.headers.get("content-length")
    if _clen and _clen.isdigit() and int(_clen) > _cap:
        raise HTTPException(status_code=413, detail=f"Submission exceeds the {_cap}-byte limit")

    is_multipart = "multipart/form-data" in content_type and file

    # Read the request body exactly once (the ASGI stream can't be re-read),
    # then reuse it for both reasoner resolution and the iri/url/content branches.
    form = None
    body: dict = {}
    if is_multipart:
        form = await request.form()
    else:
        try:
            body = await request.json()
        except Exception:
            body = {}

    # Reasoner profile (preferred) or a raw reasoner, else app default; validate.
    req_profile_id = form.get("profile_id") if form is not None else body.get("profile_id")
    req_reasoner = form.get("reasoner") if form is not None else body.get("reasoner")
    reasoner_profile_id = None
    if req_profile_id:
        profile = await _resolve_reason_profile(db, req_profile_id, user)
        chosen_reasoner = profile.reasoner
        reasoner_profile_id = profile.id
    else:
        chosen_reasoner = req_reasoner or _get_settings().default_reasoner
    available = await _reasoning.available_reasoner_names()
    if chosen_reasoner not in available:
        raise HTTPException(
            status_code=422,
            detail=f"unknown or unavailable reasoner '{chosen_reasoner}'; available: {sorted(available)}",
        )
    reasoner = chosen_reasoner

    # An explicit serialisation, canonicalised here so the worker receives a
    # known OntologyFormat value. Absent/empty => auto-detect. Read from the
    # form for uploads and the JSON body otherwise, so every submission route
    # can override detection. Previously this was forwarded as the
    # Content-Type, where no value it carried was a real MIME type, so it was
    # silently ignored.
    from ontoexplorer.modules.ingestion.format_detect import parse_format
    try:
        parsed = parse_format(
            form.get("format") if form is not None else body.get("format")
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    fmt = parsed.value if parsed else None

    # Optional contributor-asserted license overlay (#364 Phase 3) — the API path to
    # what the dashboard fix panel offers interactively, for automated/backfill
    # ingests. Stored on the version; the gate's effective_license() uses it to fill
    # a content-license ABSENCE only (it never launders a license the content itself
    # declares). Validated here so automation gets an immediate 422 rather than a
    # silent hold: a value that does not canonicalize into the accepted allowlist is
    # rejected up front. Read from the form for uploads and the JSON body otherwise.
    _raw_declared = form.get("declared_license") if form is not None else body.get("declared_license")
    declared_license: str | None = None
    if _raw_declared is not None and str(_raw_declared).strip():
        from ontoexplorer.modules.ingestion.license import canonicalize_license, is_compliant
        declared_license = canonicalize_license(str(_raw_declared)) or str(_raw_declared).strip()
        if not is_compliant(declared_license):
            from ontoexplorer.modules.ingestion.license import compliant_license_set
            raise HTTPException(
                status_code=422,
                detail=(
                    f"declared_license '{_raw_declared}' is not an accepted license; "
                    f"choose one of: {sorted(compliant_license_set())}"
                ),
            )

    if is_multipart:
        # Stream the upload straight to MinIO and pass the ingest task only the
        # object key. Avoids reading the whole file into memory + hex-encoding
        # it (~2x) as a Celery arg through Redis, which OOMs on large files.
        from ontoexplorer.modules.storage.minio_client import stage_upload

        # True received size from the spooled file (file.size can be absent/wrong),
        # checked before staging so an oversize upload never reaches MinIO.
        file.file.seek(0, 2)
        length = file.file.tell()
        file.file.seek(0)
        if length > _cap:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded file ({length} bytes) exceeds the {_cap}-byte limit",
            )
        upload_key = await loop.run_in_executor(
            None,
            lambda: stage_upload(
                file.file,
                length=length,
                content_type=file.content_type or "application/octet-stream",
            ),
        )
        task = await loop.run_in_executor(
            None,
            lambda: ingest_ontology.delay(
                upload_key=upload_key,
                filename=file.filename,
                content_type=file.content_type,
                format=fmt,
                owner_id=owner_id,
                reasoner=reasoner, reasoner_profile_id=reasoner_profile_id,
                declared_license=declared_license,
            ),
        )
        return {"task_id": task.id, "status": "queued"}

    groups = [g for g in (body.get("groups") or []) if g] or None

    if "iri" in body:
        task = await loop.run_in_executor(
            None,
            lambda: ingest_ontology.delay(iri=body["iri"], format=fmt, owner_id=owner_id, groups=groups, reasoner=reasoner, reasoner_profile_id=reasoner_profile_id, declared_license=declared_license),
        )
    elif "url" in body:
        task = await loop.run_in_executor(
            None,
            lambda: ingest_ontology.delay(url=body["url"], format=fmt, owner_id=owner_id, groups=groups, reasoner=reasoner, reasoner_profile_id=reasoner_profile_id, declared_license=declared_license),
        )
    elif "content" in body:
        raw = body["content"].encode()
        if len(raw) > _cap:
            raise HTTPException(
                status_code=413,
                detail=f"Inline content ({len(raw)} bytes) exceeds the {_cap}-byte limit",
            )
        task = await loop.run_in_executor(
            None,
            lambda: ingest_ontology.delay(
                raw_bytes_hex=raw.hex(),
                format=fmt,
                owner_id=owner_id,
                groups=groups,
                reasoner=reasoner, reasoner_profile_id=reasoner_profile_id,
                declared_license=declared_license,
            ),
        )
    else:
        raise HTTPException(status_code=422, detail="Provide 'iri', 'url', 'content', or a file upload")

    return {"task_id": task.id, "status": "queued"}


# ── Patch ─────────────────────────────────────────────────────────────────────

import re as _re

_SHORTNAME_RE = _re.compile(r'^[a-z0-9][a-z0-9_-]{0,62}[a-z0-9]$')

# Literal first-segment routes under /ontologies/ — a shortname equal to one of
# these is matched by the literal route (registered first), making that ontology
# unreachable by shortname. Reserve them so the PATCH can't create the collision.
_RESERVED_SHORTNAMES = {"submissions", "compliant-licenses", "attention-count", "license-facets"}


@router.patch("/{ontology_id}", summary="Update ontology metadata (shortname)")
async def patch_ontology(
    ontology_id: str,
    request: Request,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    body = await request.json()
    ontology = await _get_ontology_or_404(db, ontology_id)

    from ontoexplorer.modules.auth.permissions import can_edit_ontology
    if not await can_edit_ontology(db, user, ontology):
        raise HTTPException(status_code=403, detail="You are not allowed to edit this ontology")

    if "shortname" in body:
        shortname = body["shortname"]
        if shortname is not None:
            if not _SHORTNAME_RE.match(shortname):
                raise HTTPException(
                    status_code=422,
                    detail="Shortname must be 2–64 characters: lowercase letters, digits, hyphens, underscores; must start and end with a letter or digit",
                )
            if shortname in _RESERVED_SHORTNAMES:
                raise HTTPException(
                    status_code=422,
                    detail=f"'{shortname}' is reserved and cannot be used as a shortname",
                )
            conflict = await db.execute(
                select(Ontology).where(Ontology.shortname == shortname, Ontology.id != ontology_id)
            )
            if conflict.scalar_one_or_none():
                raise HTTPException(status_code=409, detail="Shortname already taken")
        ontology.shortname = shortname

    if "auto_sync" in body and body["auto_sync"] is not None:
        ontology.auto_sync = bool(body["auto_sync"])

    if "groups" in body:
        raw = body["groups"]
        ontology.groups = [g for g in (raw if isinstance(raw, list) else []) if g]

    if "title" in body:
        ontology.title = body["title"] or None

    if "current_version_id" in body:
        # Pin the default ("latest") version, overriding version-aware auto
        # selection. null clears the pin (back to automatic).
        cvid = body["current_version_id"]
        if cvid is not None:
            v = (await db.execute(
                select(OntologyVersion).where(
                    OntologyVersion.id == cvid,
                    OntologyVersion.ontology_id == ontology_id,
                )
            )).scalar_one_or_none()
            if not v:
                raise HTTPException(status_code=404, detail="Version not found for this ontology")
            if v.status in ("pending", "failed", "deprecated"):
                raise HTTPException(status_code=422, detail=f"Version is not ready (status={v.status})")
        ontology.current_version_id = cvid
        from ontoexplorer.modules.search.versions import invalidate_latest_ready_versions_cache
        invalidate_latest_ready_versions_cache()

    await db.commit()
    await db.refresh(ontology)
    return _ontology_dict(ontology)


# ── List ───────────────────────────────────────────────────────────────────────

# Fields the /ontologies list view (the table) actually renders. `view=list`
# projects each row to just these, which roughly halves the payload (~2.7MB →
# ~1.4MB at ~1900 rows): `latest_version` collapses to its `created_at` (the row
# only needs modified-date + "has a ready version"), the long `description` is
# capped, and unused siblings (owner/title/sync/version-id) are dropped. The full
# shape stays the default so other consumers and the API contract are unchanged.
_LIST_VIEW_FIELDS = (
    "id", "iri", "shortname", "label", "groups", "created_at",
    "class_count", "object_property_count", "datatype_property_count",
    "annotation_property_count", "individual_count", "concept_count", "triple_count",
    "languages", "language_tier", "resolvable",
)
_LIST_DESC_CAP = 500


def _leanify_list_row(r: dict) -> dict:
    lv = r.get("latest_version")
    desc = r.get("description") or ""
    if len(desc) > _LIST_DESC_CAP:
        desc = desc[:_LIST_DESC_CAP].rsplit(" ", 1)[0] + "…"
    out = {k: r.get(k) for k in _LIST_VIEW_FIELDS}
    out["latest_version"] = {"created_at": lv.get("created_at")} if lv else None
    out["description"] = desc
    return out


# Entity counts the durable versions.graph_counts column carries (written at index
# time, #399). Same key names as the Redis stats cache.
_GRAPH_COUNT_KEYS = (
    "class_count", "object_property_count", "datatype_property_count",
    "annotation_property_count", "individual_count", "triple_count",
)


def _version_counts(stats: dict | None, graph_counts: dict | None,
                    triple_col: int | None) -> dict:
    """Merge the per-version entity counts, preferring the Redis stats cache but
    falling back to the durable versions.graph_counts column.

    The list/home-search rows read counts from a 30-day-TTL Redis stats cache. For a
    version last indexed > 30 days ago that key is gone, so class/property/individual
    counts came back null and the UI dropped them — while triple_count survived via
    its versions.triple_count column fallback. This is the "precomputed-value-in-
    TTL'd-Redis silently drops aged versions" regression #399/#400/#401 fixed for the
    /stats, coverage and owl-profile fleet views; graph_counts durably holds the same
    counts, so fall back to it here too.

    property_count and concept_count are not in graph_counts: property_count is the
    sum of the three property sub-counts (matching the indexer); concept_count has no
    graph_counts sub-key, so it stays null here and the list endpoint fills it from
    the durable entity_index (_attach_concept_counts) when the cache has aged out.
    """
    s = stats or {}
    gc = graph_counts or {}
    out = {k: (s[k] if s.get(k) is not None else gc.get(k)) for k in _GRAPH_COUNT_KEYS}
    if out["triple_count"] is None:
        out["triple_count"] = triple_col
    pc = s.get("property_count")
    if pc is None:
        subs = (out["object_property_count"], out["datatype_property_count"],
                out["annotation_property_count"])
        if any(x is not None for x in subs):
            pc = sum(x or 0 for x in subs)
    out["property_count"] = pc
    out["concept_count"] = s.get("concept_count")
    return out


# ── Sort / filter helpers for server-side pagination ───────────────────────────
# The list endpoint is server-authoritative for sort + language-code filter so
# the frontend can paginate (infinite scroll) instead of fetching the whole
# catalogue. These operate on already-built row dicts (the Python "load-all"
# filter paths); the unfiltered/group path sorts + paginates in SQL instead.

_SORT_COLS = {"name", "date"}
_SORT_DIRS = {"asc", "desc"}
_EXT_RE = re.compile(r"\.(owl|ttl|rdf|obo|json|xml|nt)$", re.IGNORECASE)


def _row_display_name(r: dict) -> str:
    """Mirror the frontend `displayName` (Ontologies.tsx): the shortname, else
    the IRI's last path/fragment segment with a known file extension stripped."""
    sn = r.get("shortname")
    if sn:
        return sn
    iri = (r.get("iri") or "").rstrip("/#")
    last = re.split(r"[/#]", iri)[-1] if iri else ""
    return _EXT_RE.sub("", last) or (r.get("iri") or "")


def _row_modified(r: dict) -> str:
    """Timestamp for date sort: the latest version's created_at (ISO string),
    falling back to the ontology's own created_at. ISO8601 sorts chronologically."""
    lv = r.get("latest_version") or {}
    return lv.get("created_at") or r.get("created_at") or ""


def _sort_rows(rows: list[dict], sort: str, direction: str) -> list[dict]:
    reverse = direction == "desc"
    if sort == "date":
        return sorted(rows, key=_row_modified, reverse=reverse)
    return sorted(rows, key=lambda r: _row_display_name(r).casefold(), reverse=reverse)


def _q_rank(shortname: str | None, title: str | None, q: str) -> int:
    """Relevance tier for a keyword-search match, lower = more relevant.

    The `q` filter matches on shortname / IRI / title / metadata, so a plain
    alphabetical sort buries the thing the user most likely meant — an exact
    shortname like `go` or `sulo` — under every other substring hit. Rank the
    shortname the user is almost certainly typing first, then the title, then
    everything else (an IRI- or description-only match). Ties fall back to the
    caller's chosen sort. Keep this in lock-step with the SQL CASE in
    list_ontologies.
    """
    ql = (q or "").casefold()
    if not ql:
        return 0
    sn = (shortname or "").casefold()
    ti = (title or "").casefold()
    if sn == ql:
        return 0
    if sn.startswith(ql):
        return 1
    if ql in sn:
        return 2
    if ql in ti:
        return 3
    return 4


def _row_has_language(r: dict, langs: set[str]) -> bool:
    """True if the ontology has labels in any of the requested language codes —
    the server-side equivalent of the client's `langs` facet filter."""
    return any((entry.get("lang") in langs) for entry in (r.get("languages") or []))


@router.get("", summary="List ontologies")
async def list_ontologies(
    q: str | None = Query(None, description="Keyword filter on ontology name, IRI, or description"),
    group: str | None = Query(None, description="Filter by group tag (upper, obo, fair, biomedical)"),
    profile: str | None = Query(None, description="Filter by OWL 2 profile: el | rl | ql | dl"),
    language: str | None = Query(None, description="Filter by language tier: rdf | rdfs | rdfs-plus | owl"),
    reuses: str | None = Query(None, description="Filter: latest version reuses this prefix"),
    license: str | None = Query(None, description="Filter by the latest ready version's SPDX license id (e.g. CC-BY-4.0), or 'none' for no detected license"),
    mine: bool = Query(False, description="Only ontologies the caller owns or maintains"),
    attention: bool = Query(False, description="Only the caller's ontologies with a version held for review (status needs_review) — the set behind the dashboard 'needs your attention' badge. Implies owner/maintainer scope."),
    skos: bool = Query(False, description="Only SKOS vocabularies (latest version has skos:Concept terms indexed). Derived, not a group tag."),
    lang: list[str] = Query(default=[], description="Filter: has labels in this language code (repeatable, e.g. ?lang=en&lang=fr)"),
    sort: str = Query("name", description="Sort column: name | date (last modified)"),
    dir: str = Query("asc", description="Sort direction: asc | desc"),
    view: str | None = Query(None, description="Response shape: 'list' returns a lean per-row projection for the table view; default is the full shape"),
    limit: int = Query(50, ge=1, le=2000),
    offset: int = Query(0, ge=0),
    federated: bool = Query(False, description="Also query configured remote MOD-API catalogues for `q` (first page only; needs `q` and federation enabled). Remote hits are returned in a separate `federated` block, never mixed into `ontologies`."),
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    """List ontologies (local catalogue). With ``federated=true`` (+ ``q``, first page,
    federation enabled) also returns remote MOD-API hits in a separate ``federated``
    block — never mixed into ``ontologies``."""
    # Federated mode: anything but (federated AND enabled AND offset==0 AND q) is
    # exactly the legacy path. The fan-out starts now so it overlaps the local query
    # (no serial latency). `fed_local_iris` is a shared set, filled with the local
    # page's IRIs before the task is awaited; the dedup is re-applied after the
    # await in case a (cached) peer answered before the local page was known.
    fed_task: asyncio.Task | None = None
    fed_local_iris: set[str] = set()
    if federated and q and offset == 0:
        from ontoexplorer.modules.federation.config import get_settings as _fed_settings
        if _fed_settings().federation_enabled:
            from ontoexplorer.modules.federation import service as _fed_service
            from ontoexplorer.modules.federation.registry import effective_peers, get_managed_peers
            # Hybrid roster: config peers ∪ enabled admin-added DB peers (Phase 2).
            _fed_peers = effective_peers(await get_managed_peers(db))
            if _fed_peers:
                fed_task = asyncio.ensure_future(
                    _fed_service.federated_artefacts(q, fed_local_iris, peers=_fed_peers)
                )
                # Never leave an unretrieved exception if the local query fails first.
                fed_task.add_done_callback(lambda t: t.cancelled() or t.exception())

    try:
        payload = await _list_ontologies_local(
            q=q, group=group, profile=profile, language=language, reuses=reuses,
            license=license, mine=mine, attention=attention, skos=skos, lang=lang,
            sort=sort, dir=dir, view=view, limit=limit, offset=offset, db=db, user=user,
        )
    except BaseException:
        # Local query (or validation) failed: stop the fan-out hammering peers.
        if fed_task is not None and not fed_task.done():
            fed_task.cancel()
        raise

    if fed_task is not None:
        fed_local_iris.update(r["iri"] for r in payload["ontologies"] if r.get("iri"))
        try:
            remote_rows, statuses = await fed_task
        except Exception as exc:  # the service never raises on a peer; belt and braces
            log.warning("federated search failed: %r", exc)
        else:
            # Re-apply local dedup and keep each catalogue's count consistent with it.
            dropped: dict[str, int] = {}
            kept = []
            for rr in remote_rows:
                if rr.iri in fed_local_iris:
                    dropped[rr.source.id] = dropped.get(rr.source.id, 0) + 1
                else:
                    kept.append(rr)
            if dropped:
                for st in statuses:
                    st.count = max(0, st.count - dropped.get(st.id, 0))
            payload["federated"] = {
                "catalogues": [st.model_dump(mode="json") for st in statuses],
                "results": [rr.model_dump(mode="json") for rr in kept],
            }

    return payload


async def _list_ontologies_local(
    q: str | None, group: str | None, profile: str | None, language: str | None,
    reuses: str | None, license: str | None, mine: bool, attention: bool, skos: bool,
    lang: list[str], sort: str, dir: str, view: str | None, limit: int, offset: int,
    db: AsyncSession, user: User | None,
):
    import json as _json
    from sqlalchemy import func

    if sort not in _SORT_COLS:
        raise HTTPException(status_code=422, detail=f"Invalid sort '{sort}'. Must be one of: {', '.join(sorted(_SORT_COLS))}")
    if dir not in _SORT_DIRS:
        raise HTTPException(status_code=422, detail=f"Invalid dir '{dir}'. Must be one of: {', '.join(sorted(_SORT_DIRS))}")
    lang_set = {code for code in lang if code}

    # Validate ?profile= param early (before any DB work)
    if profile is not None:
        from ontoexplorer.modules.owl_profile.registry import PROFILE_NAMES
        profile = profile.lower()
        if profile not in PROFILE_NAMES:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid profile '{profile}'. Must be one of: {', '.join(PROFILE_NAMES)}",
            )
    # Validate ?language= (language/expressivity tier) param
    if language is not None:
        from ontoexplorer.modules.owl_profile.language import LANGUAGE_TIERS
        language = language.lower()
        if language not in LANGUAGE_TIERS:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid language '{language}'. Must be one of: {', '.join(LANGUAGE_TIERS)}",
            )

    # `profile`, `language` (tier), and `reuses` are cache-derived, so those requests
    # load every matching row and filter/sort/slice in Python. `q` (#286), the
    # `lang` code facet (#286) now that versions.lang_counts is materialized, and the
    # unfiltered/group-only browse all sort + paginate in SQL, so first paint fetches
    # one page regardless of catalogue size.
    # `q`/`lang` are pushed to SQL on Postgres only (DISTINCT ON + jsonb); on sqlite
    # (tests) they fall back to the Python filters below.
    from ontoexplorer.modules.search.lang import canonical_lang as _canon
    _lang_canon = {c for c in (_canon(x) for x in lang_set) if c}  # collapse en-GB→en
    _bind = db.get_bind()
    _pg = _bind is not None and _bind.dialect.name == "postgresql"
    _q_sql = bool(q) and _pg
    _lang_sql = bool(_lang_canon) and _pg
    # Cache-derived filters still force the load-all-then-filter-in-Python path; so do
    # `q`/`lang` when they can't be pushed to SQL (sqlite).
    cache_filtered = (
        bool(profile or language or reuses)
        or (bool(lang_set) and not _lang_sql)
        or (bool(q) and not _q_sql)
    )

    # ?mine=true → restrict to the caller's owned/maintained ontologies (the
    # contributor dashboard). Anonymous callers get an empty list.
    conditions = []
    if mine:
        from ontoexplorer.modules.auth.permissions import owned_or_maintained_ontology_ids
        my_ids = await owned_or_maintained_ontology_ids(db, user.id) if user else []
        conditions.append(Ontology.id.in_(my_ids))
    if group:
        import json as _json_grp
        from sqlalchemy import text
        if group == "other":
            conditions.append(func.jsonb_array_length(Ontology.groups) == 0)
        else:
            conditions.append(text("groups @> cast(:grp as jsonb)").bindparams(grp=_json_grp.dumps([group])))
    if license is not None:
        # Filter by the latest ready version's SPDX license. "none" = no detected
        # license. A plain SQL subquery (dialect-agnostic, so unit tests pass).
        _lic_latest = (
            select(OntologyVersion.ontology_id, func.max(OntologyVersion.created_at).label("mc"))
            .where(OntologyVersion.status == "ready")
            .group_by(OntologyVersion.ontology_id)
            .subquery()
        )
        _lic_q = select(OntologyVersion.ontology_id).join(
            _lic_latest,
            (OntologyVersion.ontology_id == _lic_latest.c.ontology_id)
            & (OntologyVersion.created_at == _lic_latest.c.mc),
        )
        if license == "none":
            _lic_q = _lic_q.where(OntologyVersion.license.is_(None))
        else:
            _lic_q = _lic_q.where(OntologyVersion.license == license)
        conditions.append(Ontology.id.in_(_lic_q))
    if skos:
        # Derived "is a SKOS vocabulary" filter: the ontology has concept-type
        # entity_index rows (skos:Concept terms indexed on 0.4.109+). Not a group
        # tag — stays accurate as content changes. One subquery of the ~189
        # concept-bearing ontologies; dialect-agnostic ORM so unit tests pass.
        from ontoexplorer.models.db import EntityIndex as _EI
        _concept_oids = (
            select(OntologyVersion.ontology_id)
            .join(_EI, _EI.version_id == OntologyVersion.id)
            .where(_EI.type == "concept")
            .distinct()
        )
        conditions.append(Ontology.id.in_(_concept_oids))
    if attention:
        # "Needs your attention" filter: the caller's owned/maintained ontologies
        # that have a version held by the quality gate (status needs_review) — the
        # exact set counted by the /attention-count nav badge, so clicking the badge
        # lands on this list. Owner-scoped (anonymous → empty), independent of the
        # separate ?mine flag.
        from ontoexplorer.modules.auth.permissions import owned_or_maintained_ontology_ids
        _att_ids = await owned_or_maintained_ontology_ids(db, user.id) if user else []
        conditions.append(Ontology.id.in_(_att_ids))
        _held_oids = (
            select(OntologyVersion.ontology_id)
            .where(OntologyVersion.status == "needs_review")
            .distinct()
        )
        conditions.append(Ontology.id.in_(_held_oids))

    # Keyword filter in SQL (#286): match shortname / IRI / title (columns) and the
    # latest ready version's resolved metadata title/description — so a search
    # paginates like the browse instead of loading & enriching the whole catalogue
    # and matching in Python. (The old Python match also consulted the Redis stats
    # label/description cache as a last-resort fallback; that source is dropped —
    # title/metadata are authoritative.)
    _joins: list = []
    if _q_sql:
        from sqlalchemy import or_ as _or
        from ontoexplorer.models.db import OntologyMetaProfile as _OMP
        ql = f"%{q}%"
        _latest_meta = (
            select(
                OntologyVersion.ontology_id.label("oid"),
                _OMP.resolved.label("resolved"),
            )
            .join(_OMP, _OMP.version_id == OntologyVersion.id)
            .where(OntologyVersion.status == "ready")
            .distinct(OntologyVersion.ontology_id)
            .order_by(OntologyVersion.ontology_id, OntologyVersion.created_at.desc())
            .subquery()
        )
        _joins.append((_latest_meta, _latest_meta.c.oid == Ontology.id))
        # `resolved` is a PG `json` column (not `jsonb`), and once it is projected
        # through a subquery the `.astext` accessor is gone — so pull the text out
        # with json_extract_path_text (the json-typed counterpart of ->>). This
        # branch is already Postgres-only (`_q_sql`), so the PG function is safe.
        conditions.append(_or(
            Ontology.shortname.ilike(ql),
            Ontology.iri.ilike(ql),
            Ontology.title.ilike(ql),
            func.json_extract_path_text(_latest_meta.c.resolved, "title").ilike(ql),
            func.json_extract_path_text(_latest_meta.c.resolved, "description").ilike(ql),
        ))

    # Language-code facet in SQL (#286): keep ontologies whose latest ready version
    # has at least one label language collapsing to a requested code. Reads the
    # materialized versions.lang_counts (jsonb) so the catalogue paginates like
    # browse instead of enriching every row to filter in Python. Postgres-only
    # (`_lang_sql`); sqlite falls back to _row_has_language below.
    # NB: "latest ready" here is newest-by-created_at — the same approximation the
    # `q` join and the date sort use; it can differ from the pin/version-IRI-aware
    # default version on a handful of pinned/re-uploaded ontologies.
    if _lang_sql:
        from sqlalchemy import text as _text
        _latest_ver = (
            select(
                OntologyVersion.ontology_id.label("oid"),
                OntologyVersion.lang_counts.label("lc"),
            )
            .where(OntologyVersion.status == "ready")
            .distinct(OntologyVersion.ontology_id)
            .order_by(OntologyVersion.ontology_id, OntologyVersion.created_at.desc())
            .subquery("latest_ver")
        )
        _joins.append((_latest_ver, _latest_ver.c.oid == Ontology.id))
        # jsonb_object_keys over the matched version's counts, collapsing regional
        # subtags (en-GB→en) to mirror canonical_lang in _attach_langs. Empty {} and
        # NULL yield no keys, so those versions correctly fail the filter.
        conditions.append(_text(
            "EXISTS (SELECT 1 FROM jsonb_object_keys(latest_ver.lc) AS k "
            "WHERE split_part(lower(k), '-', 1) = ANY(:lang_codes))"
        ).bindparams(lang_codes=list(_lang_canon)))

    stmt = select(Ontology)
    count_from = select(func.count()).select_from(Ontology)
    for _tbl, _on in _joins:
        stmt = stmt.outerjoin(_tbl, _on)
        count_from = count_from.outerjoin(_tbl, _on)
    stmt = stmt.where(*conditions)

    total: int | None = None
    if not cache_filtered:
        from sqlalchemy import nulls_last
        if sort == "date":
            # Latest READY version's created_at. NB: this is max(created_at), which
            # can differ from the pin/version-IRI-aware default version used to
            # populate `latest_version` in pinned/back-catalogue cases.
            order_col = (
                select(func.max(OntologyVersion.created_at))
                .where(
                    OntologyVersion.ontology_id == Ontology.id,
                    OntologyVersion.status == "ready",
                )
                .correlate(Ontology)
                .scalar_subquery()
            )
        else:
            # Approximates the frontend `displayName`; for rows without a shortname
            # this orders by full IRI rather than the IRI's last segment.
            order_col = func.lower(func.coalesce(func.nullif(Ontology.shortname, ""), Ontology.title, Ontology.iri))
        primary = order_col.desc() if dir == "desc" else order_col.asc()
        order_keys: list = []
        if _q_sql:
            # Relevance tier (mirrors _q_rank): exact shortname → prefix → substring
            # → title substring → else. Keeps the alphabetical/date `primary` as the
            # intra-tier tiebreaker. _latest_meta exists whenever _q_sql is true.
            from sqlalchemy import case as _case
            _ql = q.casefold()
            _sn = func.lower(func.coalesce(Ontology.shortname, ""))
            _ti = func.lower(func.coalesce(
                Ontology.title,
                func.json_extract_path_text(_latest_meta.c.resolved, "title"),
                "",
            ))
            order_keys.append(_case(
                (_sn == _ql, 0),
                (_sn.like(_ql + "%"), 1),
                (_sn.like("%" + _ql + "%"), 2),
                (_ti.like("%" + _ql + "%"), 3),
                else_=4,
            ).asc())
        order_keys += [nulls_last(primary), Ontology.created_at.desc()]
        stmt = stmt.order_by(*order_keys)
        total = (await db.execute(count_from.where(*conditions))).scalar_one()
        stmt = stmt.offset(offset).limit(limit)
    else:
        # Cache-derived filters narrow in Python after enrichment; q is already
        # applied in SQL above, so this set is q-narrowed (not the whole catalogue).
        stmt = stmt.order_by(Ontology.created_at.desc())

    result = await db.execute(stmt)
    ontologies = result.scalars().all()

    # Default version per ontology: pin-aware + version-aware (shared with the
    # OLS/global helpers), so loading an older release never hijacks the default.
    from ontoexplorer.modules.search.versions import latest_versions_for
    ontology_ids = [o.id for o in ontologies]
    latest_by_oid: dict = await latest_versions_for(db, ontology_ids)

    # Batch-load cached stats from Redis (no Oxigraph queries)
    stats_by_vid: dict = {}
    langs_by_vid: dict[str, list[dict]] = {}
    tier_by_vid: dict[str, str] = {}
    try:
        from ontoexplorer.modules.search.indexer import _get_redis, _stats_cache_key
        from ontoexplorer.modules.owl_profile.cache import owl_profile_cache_key
        r = _get_redis()
        pipe = r.pipeline(transaction=False)
        vid_list = [v.id for v in latest_by_oid.values()]
        for vid in vid_list:
            pipe.get(_stats_cache_key(vid))
        for vid in vid_list:
            pipe.get(owl_profile_cache_key(vid))
        _raws = pipe.execute()
        stats_raws = _raws[:len(vid_list)]
        prof_raws = _raws[len(vid_list):]
        for vid, raw in zip(vid_list, stats_raws):
            if raw:
                stats_by_vid[vid] = _json.loads(raw)
        for vid, raw in zip(vid_list, prof_raws):
            if raw:
                _tier = (_json.loads(raw).get("language") or {}).get("tier")
                if _tier:
                    tier_by_vid[vid] = _tier
        # Language counts are NOT computed here (#286): a per-version entity_index
        # jsonb aggregation for every row made a filtered catalogue request ~100s
        # (it enriched the whole catalogue before the Python filter). They're
        # attached below only for the rows that survive to the page — or the whole
        # candidate set when a ?lang= filter actually needs them — batched.
    except Exception:
        pass

    async def _attach_langs(rows_subset: list[dict]) -> None:
        """Populate row['languages'] for a (small) subset, in ONE batched query."""
        from ontoexplorer.modules.search.lang import canonical_lang
        from ontoexplorer.api.ols._entity_source import version_lang_counts_bulk
        pairs = [(r, latest_by_oid.get(r["id"])) for r in rows_subset]
        vids = [v.id for _r, v in pairs if v]
        bulk = await version_lang_counts_bulk(db, vids)
        for r, v in pairs:
            if not v:
                continue
            counts: dict[str, int] = {}
            for lang, cnt in bulk.get(v.id, {}).items():
                key = canonical_lang(lang)
                if not key:  # skip empty-string untagged entries
                    continue
                counts[key] = counts.get(key, 0) + int(cnt)
            r["languages"] = sorted(
                ({"lang": k, "label_count": c} for k, c in counts.items()),
                key=lambda x: x["lang"],
            ) if counts else []

    async def _attach_concept_counts(rows_subset: list[dict]) -> None:
        """Durable fallback for concept_count: for page rows whose cached count is
        missing (the version_stats Redis key aged out / was wiped), count SKOS
        concepts from the durable entity_index. Page-only and fallback-only, so warm
        rows keep their cached number and the whole catalogue is never scanned —
        mirrors how _unique_counts sources the global concept count."""
        need = [(r, latest_by_oid.get(r["id"])) for r in rows_subset
                if r.get("concept_count") is None and latest_by_oid.get(r["id"])]
        vids = [v.id for _r, v in need]
        if not vids:
            return
        from ontoexplorer.models.db import EntityIndex as _EI
        counts = dict((await db.execute(
            select(_EI.version_id, func.count())
            .where(_EI.version_id.in_(vids), _EI.type == "concept")
            .group_by(_EI.version_id)
        )).all())
        for r, v in need:
            r["concept_count"] = int(counts.get(v.id, 0))

    # Batch-load resolved metadata from ontology_meta_profiles
    from ontoexplorer.models.db import OntologyMetaProfile
    meta_by_oid: dict[str, dict] = {}
    if ontology_ids:
        subq2 = (
            select(
                OntologyVersion.ontology_id,
                func.max(OntologyVersion.created_at).label("max_created"),
            )
            .where(
                OntologyVersion.ontology_id.in_(ontology_ids),
                OntologyVersion.status == "ready",
            )
            .group_by(OntologyVersion.ontology_id)
            .subquery()
        )
        mr = await db.execute(
            select(OntologyVersion.ontology_id, OntologyMetaProfile.resolved)
            .join(
                subq2,
                (OntologyVersion.ontology_id == subq2.c.ontology_id)
                & (OntologyVersion.created_at == subq2.c.max_created),
            )
            .join(OntologyMetaProfile, OntologyMetaProfile.version_id == OntologyVersion.id)
        )
        for row in mr.all():
            meta_by_oid[row.ontology_id] = row.resolved or {}

    # Batch-load owners (with ORCID accounts) so each row can show "Added by".
    owner_ids = {o.owner_id for o in ontologies if o.owner_id}
    owners_by_id: dict[str, User] = {}
    if owner_ids:
        owners_by_id = {
            u.id: u for u in (await db.execute(
                select(User).where(User.id.in_(owner_ids)).options(selectinload(User.oauth_accounts))
            )).scalars().all()
        }

    rows = []
    for o in ontologies:
        d = _ontology_dict(o, owners_by_id.get(o.owner_id) if o.owner_id else None)
        v = latest_by_oid.get(o.id)
        if v:
            d["latest_version"] = _version_dict(v)
            s = stats_by_vid.get(v.id, {})
            # Prefer the Redis stats cache; fall back to the durable graph_counts
            # column so counts don't vanish once the 30-day cache ages out (#399).
            counts = _version_counts(s, v.graph_counts, v.triple_count)
            d["class_count"] = counts["class_count"]
            d["property_count"] = counts["property_count"]
            d["object_property_count"] = counts["object_property_count"]
            d["datatype_property_count"] = counts["datatype_property_count"]
            d["annotation_property_count"] = counts["annotation_property_count"]
            d["triple_count"] = counts["triple_count"]
            d["individual_count"] = counts["individual_count"]
            d["concept_count"] = counts["concept_count"]
            d["languages"] = langs_by_vid.get(v.id, [])
            # Prefer the Redis owl_profile cache; fall back to the durable
            # versions.owl_profile column so the tier badge doesn't blank out once
            # the 30-day cache ages out / is wiped (same #399/#401 durable-fallback
            # pattern the profile/language FILTERS already use). concept_count gets
            # a durable fallback below (page-only, from entity_index).
            d["language_tier"] = (
                tier_by_vid.get(v.id)
                or ((v.owl_profile or {}).get("language") or {}).get("tier")
            )
            meta = meta_by_oid.get(o.id, {})
            d["label"] = o.title or meta.get("title") or s.get("label") or ""
            d["description"] = meta.get("description") or s.get("description") or ""
        else:
            d["latest_version"] = None
            d["class_count"] = None
            d["property_count"] = None
            d["object_property_count"] = None
            d["datatype_property_count"] = None
            d["annotation_property_count"] = None
            d["triple_count"] = None
            d["individual_count"] = None
            d["concept_count"] = None
            d["languages"] = []
            d["language_tier"] = None
            meta = meta_by_oid.get(o.id, {})
            d["label"] = o.title or meta.get("title") or ""
            d["description"] = meta.get("description") or ""
        rows.append(d)

    # OWL 2 profile filter: keep only ontologies whose latest ready version is in the profile.
    if profile:
        from ontoexplorer.api.owl_profile import filter_ontology_ids_by_profile
        all_ids = [r["id"] for r in rows]
        matching_ids = await filter_ontology_ids_by_profile(db, all_ids, profile)
        rows = [r for r in rows if r["id"] in matching_ids]

    # Language/expressivity tier filter (rdf | rdfs | rdfs-plus | owl).
    if language:
        from ontoexplorer.api.owl_profile import filter_ontology_ids_by_language
        all_ids = [r["id"] for r in rows]
        matching_ids = await filter_ontology_ids_by_language(db, all_ids, language)
        rows = [r for r in rows if r["id"] in matching_ids]

    # Reuse filter: keep only ontologies whose latest ready version reuses target_prefix
    if reuses:
        from ontoexplorer.api.reuse import filter_ontology_ids_by_reuse
        all_ids = [r["id"] for r in rows]
        matching_ids = await filter_ontology_ids_by_reuse(db, all_ids, reuses.lower())
        rows = [r for r in rows if r["id"] in matching_ids]

    # Language-code facet filter (the client's `langs` chips, now server-side).
    # This one genuinely needs langs on every candidate row to filter, so compute
    # them here (batched) for the current set; the rows are already narrowed by any
    # q/profile/language/reuses filters above.
    if lang_set and not _lang_sql:
        await _attach_langs(rows)
        rows = [r for r in rows if _row_has_language(r, lang_set)]

    # q is applied in SQL on Postgres (#286); on sqlite it falls back here. Match on
    # short name / IRI / label / description (the enriched row fields).
    if q and not _q_sql:
        ql = q.lower()

        def _matches(r: dict) -> bool:
            shortname = (r.get("shortname") or "").lower()
            iri       = (r.get("iri") or "").lower()
            label     = (r.get("label") or "").lower()
            desc      = (r.get("description") or "").lower()
            seg  = iri.rstrip("/").rsplit("/", 1)[-1] if iri else ""
            name = shortname or seg
            return ql in name or ql in iri or ql in label or ql in desc

        rows = [r for r in rows if _matches(r)]

    if cache_filtered:
        # Cache-derived filter path: sort + paginate in Python (exact displayName).
        total = len(rows)
        rows = _sort_rows(rows, sort, dir)
        if q:
            # Relevance first (exact shortname → … → metadata-only), name/date order
            # preserved within each tier — the sort is stable. Mirrors the SQL CASE.
            rows.sort(key=lambda r: _q_rank(r.get("shortname"), r.get("label") or r.get("title"), q))
        rows = rows[offset: offset + limit]
    # else: hot path already sorted + paginated + counted in SQL.

    # Attach language counts for ONLY the returned page (#286) — unless the Python
    # ?lang= path above already attached them for the candidate set (sqlite only; the
    # SQL lang filter leaves them to be attached here, page-only).
    if not (lang_set and not _lang_sql):
        await _attach_langs(rows)
    await _attach_concept_counts(rows)

    if view == "list":
        rows = [_leanify_list_row(r) for r in rows]

    return {"ontologies": rows, "offset": offset, "limit": limit, "total": total}


# ── Submissions (durable ingest-job records) ─────────────────────────────────────

def _submission_dict(job, version, ont) -> dict:
    """A contributor-facing submission record: the ingest Job enriched with the
    ontology/version it produced. Durable + deep-linkable, so tracking survives
    navigating away from the upload form (the in-component poll did not). `job.id`
    is the Celery task id the submitter was handed. `version.status` ("ready" /
    "needs_review" / …) drives the outcome shown and the click-through to the fix."""
    return {
        "task_id": job.id,
        "job_status": job.status,          # pending | running | done | failed
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        # `error` is a raw exception string (can name internal hosts) — only ever
        # returned here to the submitter, whose own submission it is.
        "error": job.error,
        "ontology": (
            {"id": ont.id, "shortname": ont.shortname, "title": ont.title}
            if ont is not None else None
        ),
        "version": (
            {"id": version.id, "status": version.status}
            if version is not None else None
        ),
    }


@router.get("/submissions", summary="The caller's recent ontology submissions")
async def list_submissions(
    limit: int = Query(50, ge=1, le=200),
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """The caller's own ingestion jobs (newest first), each enriched with the
    ontology/version it produced — the durable backing for the dashboard
    Submissions view. Defined before /{ontology_id} so the literal path wins."""
    from ontoexplorer.models.db import Job
    rows = (await db.execute(
        select(Job, OntologyVersion, Ontology)
        .outerjoin(OntologyVersion, OntologyVersion.id == Job.version_id)
        .outerjoin(Ontology, Ontology.id == OntologyVersion.ontology_id)
        .where(Job.user_id == user.id, Job.type == "ingestion")
        .order_by(Job.created_at.desc())
        .limit(limit)
    )).all()
    return {"submissions": [_submission_dict(j, v, o) for (j, v, o) in rows]}


@router.get("/submissions/{task_id}", summary="One submission by its task id")
async def get_submission(
    task_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """A single submission (the add form hands off to this deep link). 404 for a
    task that is not the caller's, is unknown, or whose worker row doesn't exist
    yet — uniform so this endpoint never confirms another user's task exists (note
    the raw job error, which can name internal hosts, is only returned to its own
    submitter here)."""
    from ontoexplorer.models.db import Job
    row = (await db.execute(
        select(Job, OntologyVersion, Ontology)
        .outerjoin(OntologyVersion, OntologyVersion.id == Job.version_id)
        .outerjoin(Ontology, Ontology.id == OntologyVersion.ontology_id)
        .where(Job.id == task_id, Job.type == "ingestion")
    )).first()
    if row is None or row[0].user_id != user.id:
        raise HTTPException(status_code=404, detail="Submission not found")
    j, v, o = row
    return _submission_dict(j, v, o)


# ── Compliant-license allowlist (for the Add-Ontology selector) ──────────────────
# Defined BEFORE the /{ontology_id} route so the literal path isn't captured as an id.

_SPDX_LABELS: dict[str, str] = {
    "CC0-1.0": "CC0 1.0 (public domain dedication)",
    "CC-BY-4.0": "CC BY 4.0 (attribution)",
    "CC-BY-3.0": "CC BY 3.0 (attribution)",
    "CC-BY-SA-4.0": "CC BY-SA 4.0 (attribution, share-alike)",
    "CC-BY-SA-3.0": "CC BY-SA 3.0 (attribution, share-alike)",
    "MIT": "MIT License",
    "Apache-2.0": "Apache License 2.0",
    "BSD-3-Clause": "BSD 3-Clause",
}


@router.get("/compliant-licenses", summary="Licenses the platform accepts (for upload)")
async def compliant_licenses():
    from ontoexplorer.modules.ingestion.license import compliant_license_set
    allow = compliant_license_set()
    return {"licenses": [{"spdx": s, "label": _SPDX_LABELS.get(s, s)} for s in sorted(allow)]}


@router.get("/license-facets", summary="License distribution across the catalogue (filter chips)")
async def license_facets(db: AsyncSession = Depends(get_db)):
    """Count of each SPDX license across ontologies' latest ready versions, plus a
    ``none`` bucket (no detected license), most common first — powers the browse
    license filter chips. ``license`` is the value to pass back to ``?license=``."""
    from sqlalchemy import func
    _latest = (
        select(OntologyVersion.ontology_id, func.max(OntologyVersion.created_at).label("mc"))
        .where(OntologyVersion.status == "ready")
        .group_by(OntologyVersion.ontology_id)
        .subquery()
    )
    rows = (await db.execute(
        select(OntologyVersion.license, func.count().label("c"))
        .join(_latest, (OntologyVersion.ontology_id == _latest.c.ontology_id)
              & (OntologyVersion.created_at == _latest.c.mc))
        .group_by(OntologyVersion.license)
        .order_by(func.count().desc())
    )).all()
    facets = [
        {
            "license": lic if lic else "none",
            "label": (_SPDX_LABELS.get(lic, lic) if lic else "No license"),
            "count": c,
        }
        for lic, c in rows
    ]
    return {"facets": facets}


@router.get(
    "/attention-count",
    summary="How many of the caller's versions are held for review (dashboard badge)",
)
async def attention_count(
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Count of versions held by the quality gate (status ``needs_review``) across
    the caller's owned/maintained ontologies — the number behind the dashboard's
    "Needs your attention" nav badge. 0 for a user who maintains nothing held.

    Defined before ``/{ontology_id}`` so the literal path is not shadowed by the
    id matcher."""
    from sqlalchemy import func
    from ontoexplorer.modules.auth.permissions import owned_or_maintained_ontology_ids

    my_ids = await owned_or_maintained_ontology_ids(db, user.id)
    if not my_ids:
        return {"needs_review": 0}
    count = (await db.execute(
        select(func.count())
        .select_from(OntologyVersion)
        .where(
            OntologyVersion.ontology_id.in_(my_ids),
            OntologyVersion.status == "needs_review",
        )
    )).scalar_one()
    return {"needs_review": int(count)}


# ── Single ontology metadata ───────────────────────────────────────────────────

@router.get("/{ontology_id}", summary="Ontology metadata (by id or shortname)")
async def get_ontology(
    ontology_id: str, request: Request,
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    # Accept either a UUID or a shortname slug so the ontology page resolves
    # server-side (the SPA links by shortname; a large catalogue no longer needs
    # to be fully client-side loaded to open a page).
    ontology = await _resolve_ontology_or_404(db, ontology_id)
    owner = None
    if ontology.owner_id:
        owner = (await db.execute(
            select(User).where(User.id == ontology.owner_id).options(selectinload(User.oauth_accounts))
        )).scalar_one_or_none()
    data = _ontology_dict(ontology, owner)
    # Whether the current viewer may edit this ontology (owner / maintainer / admin).
    # Used by the SPA to show maintainer-only affordances (e.g. the OWL-profile full
    # report command). Transient per-viewer field — excluded from the RDF conneg.
    can_edit = False
    if user is not None:
        from ontoexplorer.modules.auth.permissions import can_edit_ontology
        can_edit = await can_edit_ontology(db, user, ontology)
    data["can_edit"] = can_edit
    return _negotiate_response(request, data, subject_iri=ontology.iri)


@router.post("/{ontology_id}/view", status_code=204, summary="Record an ontology page view")
async def record_ontology_view(ontology_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    """Fire-and-forget view beacon (the SPA POSTs this once per page mount).

    Deliberately a dedicated uncached endpoint rather than counting get_ontology
    (which bots, content-negotiation, and prefetch also hit). Deduped per visitor
    per UTC day in record_usage. Returns 204 even on filtered/failed recording.
    """
    await _get_ontology_or_404(db, ontology_id)
    from ontoexplorer.modules.usage.capture import KIND_VIEW, record_usage
    await record_usage(request, ontology_id, KIND_VIEW)
    return Response(status_code=204)


@router.post("/{ontology_id}/recheck-resolvable", status_code=202,
             summary="Re-run the IRI resolvability (content-negotiation) check")
async def recheck_resolvable(
    ontology_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    ontology = await _get_ontology_or_404(db, ontology_id)
    from ontoexplorer.modules.auth.permissions import can_edit_ontology
    if not await can_edit_ontology(db, user, ontology):
        raise HTTPException(status_code=403, detail="Not allowed to re-check this ontology")
    from ontoexplorer.modules.jobs.tasks import check_ontology_resolvable
    check_ontology_resolvable.delay(ontology.id)
    return {"status": "queued"}


@router.get("/{ontology_id}/versions", summary="All versions with provenance")
async def list_versions(ontology_id: str, db: AsyncSession = Depends(get_db)):
    ontology = await _get_ontology_or_404(db, ontology_id)
    result = await db.execute(
        select(OntologyVersion)
        .where(OntologyVersion.ontology_id == ontology_id)
    )
    # Version-aware order (highest version_iri first), so version dropdowns and the
    # history list are newest-by-VERSION, not newest-by-ingest — a later-ingested
    # older snapshot must not sort first. Clients can still re-sort by created_at.
    from ontoexplorer.modules.search.versions import _choose, sort_versions
    versions = sort_versions(result.scalars().all())
    # Mark the version-aware DEFAULT version (the pinned one, else the highest
    # version_iri) so clients show the right "current" release instead of assuming
    # the newest-ingested row [0].
    default = _choose(versions, ontology.current_version_id)
    default_id = default.id if default is not None else None
    # Attach per-version pipeline-stage status (ingested/indexed/profiled/reasoned/
    # embedded + timestamps) so the ontology info page's Repository Metadata panel
    # shows them — the frontend renders `version.pipeline`, which only the
    # single-version endpoint carried before.
    from ontoexplorer.modules.pipeline.status import version_pipeline
    from ontoexplorer.config import get_settings as _gs_lv
    from ontoexplorer.modules.ingestion.license import held_reasons as _held
    _min_tri = _gs_lv().min_triples_for_publish
    # Non-gating encoding-quality signal: how many entities per version have a
    # '?'-corrupted primary label (non-ASCII destroyed at the source). Surfaced as
    # a quality_warning to the owner WITHOUT holding the version — the corruption
    # is upstream/lossy and the ontology is still usable. One batched COUNT.
    from ontoexplorer.models.db import EntityIndex as _EIdx
    from sqlalchemy import func as _func
    _vids = [str(v.id) for v in versions]
    _corrupt_counts: dict[str, int] = {}
    if _vids:
        _cc_rows = (await db.execute(
            select(_EIdx.version_id, _func.count())
            .where(_EIdx.version_id.in_(_vids), _EIdx.primary_label.op("~")("[?]{2,}"))
            .group_by(_EIdx.version_id)
        )).all()
        _corrupt_counts = {str(vid): int(n) for vid, n in _cc_rows}
    # Effective title per version for the hold gate: ontology.title is null for most
    # of the catalogue, so fall back to the version's resolved metadata title (same
    # fallback the list/display path uses) — else "no title" fires spuriously.
    from ontoexplorer.modules.search.versions import resolved_meta_titles as _rmt
    _meta_titles = await _rmt(db, _vids)
    out = []
    for v in versions:
        d = _version_dict(v)
        d["pipeline"] = await version_pipeline(db, str(v.id))
        d["is_default"] = (v.id == default_id)
        # Why a held version is held (empty unless needs_review), so the owner's
        # dashboard can show it and offer the fix — #364 Add-Ontology flow.
        d["review_reasons"] = (
            _held(license_compliant=v.license_compliant, triple_count=v.triple_count,
                  title=(ontology.title or _meta_titles.get(str(v.id))), min_triples=_min_tri)
            if v.status == "needs_review" else []
        )
        # An auto-retired held draft (the lifecycle set it aside past the retire
        # window) can be reactivated by the owner back to needs_review — surface the
        # flag so the dashboard offers that instead of a dead "deprecated" row (#364).
        d["auto_retired_held"] = (v.status == "deprecated" and v.held_nudged_at is not None)
        _cc = _corrupt_counts.get(str(v.id), 0)
        d["quality_warnings"] = (
            [f"{_cc} label(s) look encoding-corrupted (non-ASCII replaced with '?'); "
             "this almost always comes from the source file, not OntoExplorer."]
            if _cc else []
        )
        # OWL-profile computability, so the owner dashboard can surface WHY a version's
        # OWL 2 profile is missing. ALL causes are shown here (unlike the actionable-only
        # email); profile_error_detail names the specific offending element when known.
        _op = v.owl_profile or {}
        d["profile_unavailable"] = bool(_op.get("profiles_unavailable"))
        d["profile_error_detail"] = _op.get("profiles_error_detail")
        d["profile_error_category"] = _op.get("profiles_error_category")
        out.append(d)
    return {"versions": out}


@router.get("/{ontology_id}/{version_id}", summary="Specific version metadata")
async def get_version(ontology_id: str, version_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    version = await _get_version_or_404(db, ontology_id, version_id)
    data = _version_dict(version)
    # Pipeline-stage status + timestamps for the repository-metadata block.
    from ontoexplorer.modules.pipeline.status import version_pipeline
    data["pipeline"] = await version_pipeline(db, version_id)
    return _negotiate_response(request, data)


# ── Quality-gate re-evaluation (owner self-serve) ───────────────────────────────

class ReevaluateRequest(BaseModel):
    # Optional contributor-asserted license (SPDX id or recognizable label/URL).
    # Applies only when the content declares no recognized license.
    declared_license: str | None = None


@router.post("/{ontology_id}/{version_id}/reevaluate",
             summary="Re-run the quality gate on a held version (owner/maintainer)")
async def reevaluate_version(
    ontology_id: str,
    version_id: str,
    body: ReevaluateRequest,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Owner-callable door out of `needs_review` (#364 Add-Ontology flow). Optionally
    records a contributor-asserted license, then re-runs `decide_publish_status`
    from the stored signals (no re-index). Publishes if it now passes; otherwise
    returns the remaining reasons. Only a held version is re-evaluable (409 else).
    The already-ready guard still stands — this never demotes a public version."""
    from datetime import UTC, datetime

    from ontoexplorer.config import get_settings
    from ontoexplorer.modules.auth.permissions import can_edit_ontology
    from ontoexplorer.modules.ingestion.license import (
        canonicalize_license, compliant_license_set, reevaluate_from_signals,
    )

    version = await _get_version_or_404(db, ontology_id, version_id)
    ontology = await _get_ontology_or_404(db, ontology_id)
    if not await can_edit_ontology(db, user, ontology):
        raise HTTPException(status_code=403, detail="You are not allowed to edit this ontology")
    if version.status != "needs_review":
        raise HTTPException(
            status_code=409,
            detail=f"Version is '{version.status}', not held for review.",
        )

    if body.declared_license is not None:
        spdx = canonicalize_license(body.declared_license)
        allow = compliant_license_set()
        if not spdx or spdx not in allow:
            raise HTTPException(
                status_code=422,
                detail=f"'{body.declared_license}' is not an accepted license. "
                       f"Choose one of: {sorted(allow)}",
            )
        version.declared_license = spdx
        version.declared_by = user.id
        version.declared_at = datetime.now(UTC)

    # Content is immutable (SHA-256 addressed), so trust the license captured at
    # ingest (`license_raw`) rather than re-reading the store — a momentarily
    # unreachable store must not read as "no license" and let the overlay publish.
    # Same honest re-check the admin bulk queue uses (reevaluate_from_signals).
    # Effective title: ontology.title OR the version's resolved metadata title (the
    # ontology-level title is null for most of the catalogue). Without the fallback a
    # titled ontology whose title lives only on the version is falsely held "no title".
    from ontoexplorer.modules.search.versions import resolved_meta_titles
    _eff_title = ontology.title or (await resolved_meta_titles(db, [str(version.id)])).get(str(version.id))
    content_spdx, lic_ok, new_status, reasons = reevaluate_from_signals(
        license_raw=version.license_raw, declared_license=version.declared_license,
        triple_count=version.triple_count, title=_eff_title,
        min_triples=get_settings().min_triples_for_publish,
    )
    version.license = content_spdx
    version.license_compliant = lic_ok
    if new_status == "ready":
        version.status = "ready"
    await db.commit()
    if new_status == "ready":
        from ontoexplorer.modules.search.versions import invalidate_latest_ready_versions_cache
        invalidate_latest_ready_versions_cache()
    log.info("version_reevaluated", version_id=version_id, ontology_id=ontology_id,
             new_status=new_status, reasons=reasons)
    return {"status": version.status, "review_reasons": reasons,
            "declared_license": version.declared_license}


@router.post("/{ontology_id}/{version_id}/reactivate",
             summary="Reactivate an auto-retired held draft (owner/maintainer)")
async def reactivate_version(
    ontology_id: str,
    version_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Bring a held draft that the lifecycle set aside (auto-deprecated past the
    retire window, #364 Phase 3) back to needs_review so the owner can resume fixing
    it. Only a currently-deprecated version WITH held provenance (held_nudged_at set)
    is reactivatable — 409 otherwise, so this never resurrects an ordinary deprecate.
    Clearing held_nudged_at makes it eligible for a fresh nudge if it stalls again."""
    from ontoexplorer.modules.auth.permissions import can_edit_ontology

    version = await _get_version_or_404(db, ontology_id, version_id)
    ontology = await _get_ontology_or_404(db, ontology_id)
    if not await can_edit_ontology(db, user, ontology):
        raise HTTPException(status_code=403, detail="You are not allowed to edit this ontology")
    if version.status != "deprecated" or version.held_nudged_at is None:
        raise HTTPException(
            status_code=409,
            detail="Only a held draft that was set aside by the lifecycle can be reactivated.",
        )
    version.status = "needs_review"
    version.held_nudged_at = None
    await db.commit()
    log.info("held_draft_reactivated", version_id=version_id, ontology_id=ontology_id)
    return {"status": version.status}


# ── Download ───────────────────────────────────────────────────────────────────

@router.get("/{ontology_id}/{version_id}/download", summary="Download ontology artifact")
async def download_version(ontology_id: str, version_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    import asyncio
    version = await _get_version_or_404(db, ontology_id, version_id)
    # Count the download at this single app-served chokepoint (the OLS route
    # 302-redirects here, so we never double-count). Fire-and-forget; the helper
    # swallows all errors so stats can't break a download.
    from ontoexplorer.modules.usage.capture import KIND_DOWNLOAD, record_usage
    await record_usage(request, ontology_id, KIND_DOWNLOAD)
    ext = version.minio_key.rsplit(".", 1)[-1] if "." in version.minio_key else "owl"
    content_types = {
        "owl": "application/rdf+xml", "ttl": "text/turtle",
        "nt": "application/n-triples", "jsonld": "application/ld+json",
        "obo": "text/plain", "omn": "text/plain",
    }
    media_type = content_types.get(ext.lower(), "application/octet-stream")
    filename = version.minio_key.rsplit("/", 1)[-1]

    # Streamed, not buffered: reading the whole artifact in to serve it cost
    # twice its size in the api container (the bytes, then the response copy)
    # for every concurrent request. Uploads have always been chunked; this is
    # the matching read path. Content-Length is set when the store reports a
    # size, so clients still get a progress bar.
    from ontoexplorer.modules.storage.minio_client import ontology_size, stream_ontology

    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    size = await asyncio.to_thread(ontology_size, version.minio_key)
    if size is not None:
        headers["Content-Length"] = str(size)

    return StreamingResponse(
        stream_ontology(version.minio_key),
        media_type=media_type,
        headers=headers,
    )


class _ReasonRequest(BaseModel):
    profile_id: str | None = None
    reasoner: str | None = None   # deprecated: raw reasoner (no profile binding)


@router.post("/{ontology_id}/{version_id}/reason", summary="Re-reason a version with a chosen reasoner profile")
async def reason_version(
    ontology_id: str,
    version_id: str,
    body: _ReasonRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_auth),
):
    """Re-classify a version with the chosen reasoner profile (owner / maintainer /
    admin). Binds the profile to the version (reference-binding) and queues
    reasoning; the effective params are resolved at run time. Falls back to a raw
    ``reasoner`` (no profile) or the version's current reasoner if no profile is given.
    """
    from ontoexplorer.clients import reasoning as _reasoning
    from ontoexplorer.config import get_settings as _get_settings
    from ontoexplorer.modules.auth.permissions import can_edit_ontology_id

    if not await can_edit_ontology_id(db, user, ontology_id):
        raise HTTPException(status_code=403, detail="You are not allowed to reindex this ontology")

    version = await _get_version_or_404(db, ontology_id, version_id)

    profile = await _resolve_reason_profile(db, body.profile_id, user) if body.profile_id else None
    if profile is not None:
        chosen = profile.reasoner
        version.reasoner_profile_id = profile.id
    else:
        chosen = body.reasoner or version.reasoner or _get_settings().default_reasoner
        version.reasoner_profile_id = None

    available = await _reasoning.available_reasoner_names()
    if chosen not in available:
        raise HTTPException(
            status_code=422,
            detail=f"unknown or unavailable reasoner '{chosen}'; available: {sorted(available)}",
        )

    version.reasoner = chosen
    await db.commit()
    from ontoexplorer.modules.jobs.tasks import reason_ontology
    reason_ontology.delay(version.id, user_id=user.id)
    return {"status": "queued", "reasoner": chosen,
            "profile_id": profile.id if profile else None, "version_id": version.id}


async def _resolve_reason_profile(db: AsyncSession, profile_id: str, user: User):
    """Load a non-archived reasoner profile; non-admins may only use
    dashboard-selectable ones."""
    from ontoexplorer.config import is_admin as _is_admin
    from ontoexplorer.models.db import ReasonerProfile
    prof = (await db.execute(
        select(ReasonerProfile).where(ReasonerProfile.id == profile_id)
    )).scalar_one_or_none()
    if prof is None or prof.archived:
        raise HTTPException(status_code=404, detail="reasoner profile not found")
    if not _is_admin(user) and not prof.dashboard_selectable:
        raise HTTPException(status_code=403, detail="that reasoner profile is not selectable")
    return prof


@router.get("/{ontology_id}/{version_id}/stats", summary="VoID statistics for a version")
async def version_stats(ontology_id: str, version_id: str, db: AsyncSession = Depends(get_db)):
    import asyncio
    import json as _json

    version = await _get_version_or_404(db, ontology_id, version_id)
    from ontoexplorer.clients.oxigraph import get_store, graph_iri
    from ontoexplorer.modules.search.indexer import _get_redis, _stats_cache_key, _SEARCH_TTL

    # ── Redis cache read-through ──────────────────────────────────────────────
    try:
        r = _get_redis()
        cached = r.get(_stats_cache_key(version_id))
        if cached:
            return _json.loads(cached)
    except Exception:
        pass

    # ── Counts: prefer the materialized row, else compute live and self-heal ──
    # graph_counts is the six VoID counts written on the version row at index
    # time (modules/search/graph_stats.py). When present this endpoint is an
    # O(1) read — no Oxigraph hit at all. A version indexed before the column
    # existed has graph_counts = NULL: compute the six counts live (the former
    # always-live path, same queries → same values) and persist them so the
    # next request, and every reader after, is instant.
    from ontoexplorer.modules.search.graph_stats import (
        compute_graph_counts, GRAPH_COUNT_KEYS)

    counts = version.graph_counts if isinstance(version.graph_counts, dict) else None
    if counts is None or any(k not in counts for k in GRAPH_COUNT_KEYS):
        store = get_store()
        g = graph_iri(ontology_id, version_id)
        counts = await asyncio.to_thread(compute_graph_counts, store, g)
        try:
            from sqlalchemy import update as _sa_update
            await db.execute(
                _sa_update(OntologyVersion)
                .where(OntologyVersion.id == version_id)
                .values(graph_counts=counts))
            await db.commit()
        except Exception:
            await db.rollback()

    # Search-index counts from entity_index + indexed_at from the version row
    # (#242 Stage 2 — was the Redis search:meta hash; schema_version was an internal
    # indexer flag, dropped). The full pipeline timestamps are in `pipeline` below.
    from ontoexplorer.api.ols._entity_source import count_entities
    index_meta: dict = {}
    try:
        _indexed_at = await db.scalar(
            select(OntologyVersion.indexed_at).where(OntologyVersion.id == version_id))
        index_meta = {
            "class_count":      await count_entities(db, version_id, ["class"]),
            "property_count":   await count_entities(
                db, version_id, ["object_property", "data_property", "annotation_property"]),
            "individual_count": await count_entities(db, version_id, ["individual"]),
            "concept_count":    await count_entities(db, version_id, ["concept"]),
        }
        if _indexed_at is not None:
            index_meta["indexed_at"] = (
                _indexed_at.isoformat() if hasattr(_indexed_at, "isoformat") else str(_indexed_at))
    except Exception:
        pass

    def _c(key: str) -> int:
        try:
            return int(counts.get(key, 0) or 0)
        except (TypeError, ValueError):
            return 0

    result = {
        "triple_count":              _c("triple_count"),
        "class_count":               _c("class_count"),
        "property_count":            _c("object_property_count") + _c("datatype_property_count") + _c("annotation_property_count"),
        "object_property_count":     _c("object_property_count"),
        "datatype_property_count":   _c("datatype_property_count"),
        "annotation_property_count": _c("annotation_property_count"),
        "individual_count":          _c("individual_count"),
        "index_meta":                index_meta,
    }

    # ── Cache result ──────────────────────────────────────────────────────────
    try:
        r.setex(_stats_cache_key(version_id), _SEARCH_TTL, _json.dumps(result))
    except Exception:
        pass

    return result


@router.get("/{ontology_id}/{version_id}/languages", summary="Languages present in the search index")
async def get_languages(
    ontology_id: str,
    version_id: str,
    db: AsyncSession = Depends(get_db),
):
    await _get_version_or_404(db, ontology_id, version_id)

    # Language label counts from entity_index (#242 Stage 2 — was the Redis `:langs`
    # hash; the schema_version=="v2" gate is now implicit — an unindexed version has
    # no entity_index rows and yields no languages).
    from ontoexplorer.api.ols._entity_source import version_lang_counts
    from ontoexplorer.modules.search.lang import canonical_lang
    raw = await version_lang_counts(db, version_id)
    merged: dict[str, int] = {}
    for lang, cnt in raw.items():
        key = canonical_lang(lang)
        merged[key] = merged.get(key, 0) + int(cnt)
    return sorted(
        ({"lang": k, "label_count": v} for k, v in merged.items()),
        key=lambda x: x["lang"],
    )


# ── Ontology document metadata ────────────────────────────────────────────────

@router.get("/{ontology_id}/{version_id}/ontology-metadata", summary="Metadata from the ontology document itself")
async def get_ontology_document_metadata(
    ontology_id: str,
    version_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Return all triples where the subject is the primary owl:Ontology IRI."""
    import asyncio
    from ontoexplorer.clients.oxigraph import get_store, graph_iri

    ontology = await _get_ontology_or_404(db, ontology_id)
    await _get_version_or_404(db, ontology_id, version_id)

    store = get_store()
    g = graph_iri(ontology_id, version_id)
    onto_iri = ontology.iri

    query = f"""
        SELECT ?pred ?obj WHERE {{
            GRAPH <{g}> {{
                <{onto_iri}> ?pred ?obj .
            }}
        }}
        ORDER BY ?pred
    """

    def _run(s, q):
        predicates: dict[str, list] = {}
        for row in s.query(q):
            pred = row["pred"]
            obj = row["obj"]
            if pred is None or obj is None:
                continue
            pred_iri = pred.value
            # Distinguish Literal (has .datatype) from NamedNode/BlankNode
            if hasattr(obj, "datatype"):
                entry: dict = {
                    "value": obj.value,
                    "type": "literal",
                    "language": getattr(obj, "language", None),
                    "datatype": obj.datatype.value if obj.datatype else None,
                }
            else:
                val = obj.value
                if not (val.startswith("http://") or val.startswith("https://") or val.startswith("urn:")):
                    continue  # skip blank nodes
                entry = {"value": val, "type": "iri"}
            predicates.setdefault(pred_iri, []).append(entry)
        return predicates

    predicates = await asyncio.to_thread(_run, store, query)
    return {"ontology_iri": onto_iri, "predicates": predicates}


# ── Terms ──────────────────────────────────────────────────────────────────────

_PROP_TYPES = (
    "owl:ObjectProperty",
    "owl:DatatypeProperty",
    "owl:AnnotationProperty",
)
_RDF_PROPERTY = "<http://www.w3.org/1999/02/22-rdf-syntax-ns#Property>"
_PROP_UNION = " UNION ".join(f"{{ ?entity a {t} }}" for t in _PROP_TYPES)
_PROP_UNION = f"{_PROP_UNION} UNION {{ ?entity a {_RDF_PROPERTY} }}"

_OWL_NOTHING = "http://www.w3.org/2002/07/owl#Nothing"


_PROP_SUBTYPE_FILTER = {
    # rdf:Property is the RDFS fallback used by vocabularies like Schema.org
    "object_property":     f"{{ ?entity a owl:ObjectProperty }} UNION {{ ?entity a {_RDF_PROPERTY} }}",
    "data_property":       "{ ?entity a owl:DatatypeProperty }",
    "annotation_property": "{ ?entity a owl:AnnotationProperty }",
}

# Subtype → subPropertyOf child type filter (for child queries)
_PROP_SUBTYPE_CHILD_FILTER = {
    "object_property":     f"{{ ?class a owl:ObjectProperty }} UNION {{ ?class a {_RDF_PROPERTY} }}",
    "data_property":       "{ ?class a owl:DatatypeProperty }",
    "annotation_property": "{ ?class a owl:AnnotationProperty }",
}


@router.get("/{ontology_id}/{version_id}/terms", summary="List terms (classes or properties)")
async def list_terms(
    ontology_id: str,
    version_id: str,
    parent: str | None = Query(None, description="'root' for top-level, or an IRI for direct children"),
    entity_type: str = Query("class", description="'class', 'property', 'object_property', 'data_property', or 'annotation_property'"),
    hide_inverse: bool = Query(False, description="Exclude object properties that are the object of owl:inverseOf"),
    hide_obsolete: bool = Query(True, description="Exclude owl:deprecated terms"),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    lang: str | None = Query(None, description="Preferred BCP-47 language tag for labels"),
    db: AsyncSession = Depends(get_db),
):
    import asyncio
    import json as _json

    await _get_version_or_404(db, ontology_id, version_id)
    from ontoexplorer.clients.oxigraph import get_store, graph_iri

    is_root = parent is None or parent == "root"
    g = graph_iri(ontology_id, version_id)
    is_prop_subtype = entity_type in _PROP_SUBTYPE_FILTER
    is_any_property = entity_type == "property" or is_prop_subtype
    is_individual = entity_type == "individual"

    def _label_score(lang_tag: str | None) -> int:
        """Prefer preferred lang > English > untagged > anything else."""
        if lang and lang_tag == lang: return 3
        if lang_tag == "en": return 2
        if lang_tag is None or lang_tag == "": return 1
        return 0

    # Individuals: flat paginated list, never a tree
    if is_individual:
        _NOT_DEPRECATED_IND = (
            'FILTER NOT EXISTS { ?entity owl:deprecated ?_d . FILTER(str(?_d) = "true") }'
            if hide_obsolete else ""
        )
        _lang_filter = "lang(?label) = '' || lang(?label) = 'en'" + (f" || lang(?label) = '{lang}'" if lang and lang != "en" else "")
        if is_root:
            ind_q = f"""
                PREFIX owl: <http://www.w3.org/2002/07/owl#>
                PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
                SELECT DISTINCT ?entity ?label WHERE {{
                    GRAPH <{g}> {{
                        ?entity a owl:NamedIndividual .
                        FILTER(isIRI(?entity))
                        {_NOT_DEPRECATED_IND}
                        OPTIONAL {{
                            ?entity rdfs:label ?label .
                            FILTER({_lang_filter})
                        }}
                    }}
                }}
                ORDER BY ?label ?entity
                LIMIT {limit} OFFSET {offset}
            """
        else:
            ind_q = f"""
                PREFIX owl: <http://www.w3.org/2002/07/owl#>
                PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
                SELECT DISTINCT ?entity ?label WHERE {{
                    GRAPH <{g}> {{
                        ?entity a owl:NamedIndividual .
                        ?entity a <{parent}> .
                        FILTER(isIRI(?entity))
                        {_NOT_DEPRECATED_IND}
                        OPTIONAL {{
                            ?entity rdfs:label ?label .
                            FILTER({_lang_filter})
                        }}
                    }}
                }}
                ORDER BY ?label ?entity
                LIMIT {limit} OFFSET {offset}
            """

        def _run_individuals(s, q):
            seen: dict[str, tuple[str | None, int, str | None]] = {}
            for row in s.query(q):
                iri = row["entity"].value
                lbl_node = row["label"]
                label = lbl_node.value if (lbl_node is not None and hasattr(lbl_node, "value")) else None
                lang_tag = (lbl_node.language if hasattr(lbl_node, "language") else None) if lbl_node is not None else None
                score = _label_score(lang_tag)
                prev = seen.get(iri)
                if prev is None or score > prev[1]:
                    seen[iri] = (label, score, lang_tag)
            return [{"iri": iri, "label": lbl, "lang": lt, "has_children": False} for iri, (lbl, _, lt) in seen.items()]

        # Flat listing from the index when it has this version's individuals.
        # The Oxigraph query below joins labels and sorts every individual
        # before applying LIMIT: 2.3-3.4 s for the first page of a 200k-
        # individual ontology, 4.8 s at offset 100,000, because each page
        # re-sorts the whole set.
        if is_root:
            from ontoexplorer.modules.hierarchy.edges import (
                fetch_individuals,
                has_individual_index,
            )
            if await has_individual_index(db, version_id):
                terms = await fetch_individuals(
                    db, version_id, hide_obsolete=hide_obsolete,
                    limit=limit, offset=offset, lang=lang)
                return {"terms": terms, "offset": offset, "limit": limit,
                        "parent": parent}

        terms = await asyncio.to_thread(_run_individuals, get_store(), ind_q)
        return {"terms": terms, "offset": offset, "limit": limit, "parent": parent}

    # Serve root requests from Redis cache when available
    if is_root and offset == 0 and not hide_inverse:
        try:
            from ontoexplorer.modules.search.indexer import _get_redis
            _r = _get_redis()
            from ontoexplorer.modules.hierarchy.roots import root_cache_key
            _cache_key = root_cache_key(version_id, entity_type, limit, hide_obsolete, lang)
            _cached = _r.get(_cache_key)
            if _cached:
                _resp = _json.loads(_cached)
                # The root cache is also pre-warmed at index time (warm_root_cache*),
                # which did not carry the per-term source — so served verbatim, root
                # classes (e.g. SULO's object/process) showed no source chip. Re-attach
                # it from entity_index (#242 Stage 2) so a cache hit matches the computed
                # path and existing stale caches self-heal without a re-index. #source-tags
                try:
                    from ontoexplorer.api.ols._entity_source import source_for, version_label_map
                    _lmap = await version_label_map(db, version_id)
                    for _t in _resp.get("terms", []):
                        _t["source"] = source_for(_lmap, _t["iri"])
                except Exception:
                    pass
                return _resp
        except Exception:
            pass

    store = get_store()

    _OWL_THING_STR = "http://www.w3.org/2002/07/owl#Thing"

    def _row_label(row) -> str | None:
        lbl = row["label"]
        return lbl.value if (lbl is not None and hasattr(lbl, "value")) else None

    def _row_lang(row) -> str | None:
        lbl = row["label"]
        if lbl is None or not hasattr(lbl, "language"):
            return None
        return lbl.language  # None for untagged literals, str for lang-tagged

    def _deduped_terms(s, q) -> list[dict]:
        """Run query and deduplicate by IRI, picking the best-language label."""
        seen: dict[str, tuple[str | None, int, str | None]] = {}
        for row in s.query(q):
            iri = row["class"].value
            lbl = _row_label(row)
            lt = _row_lang(row)
            score = _label_score(lt)
            prev = seen.get(iri)
            if prev is None or score > prev[1]:
                seen[iri] = (lbl, score, lt)
        rows = [{"iri": iri, "label": lbl, "lang": lt} for iri, (lbl, _, lt) in seen.items()]
        rows.sort(key=lambda t: (t["label"] or t["iri"]).lower())
        return rows

    _NOT_DEPRECATED_CLASS = (
        'FILTER NOT EXISTS { ?class owl:deprecated ?_d . FILTER(str(?_d) = "true") }'
        if hide_obsolete else ""
    )
    _NOT_DEPRECATED_ENTITY = (
        'FILTER NOT EXISTS { ?entity owl:deprecated ?_d . FILTER(str(?_d) = "true") }'
        if hide_obsolete else ""
    )

    # ── SQL-backed tree ───────────────────────────────────────────────────────
    # When the version's hierarchy has been mirrored into Postgres, answer from
    # there: deriving roots from the whole graph costs ~12.8 s on DRON against
    # ~0.8 s indexed, and children arrive with has_children already computed
    # instead of needing a second query.
    #
    # Not every request qualifies: hide_inverse is an owl:inverseOf filter the
    # mirror does not carry, and individuals are a flat list handled above.
    # Language-specific requests do qualify — entity_index carries each entity's
    # labels per language, so they no longer force the Oxigraph fallback.
    served_from_sql = False
    if not hide_inverse and not is_individual:
        from ontoexplorer.modules.hierarchy.edges import (
            fetch_children,
            fetch_roots,
            has_materialised_hierarchy,
        )
        if await has_materialised_hierarchy(db, version_id):
            if is_root:
                terms = await fetch_roots(
                    db, version_id, entity_type,
                    hide_obsolete=hide_obsolete, limit=limit, offset=offset, lang=lang)
                served_from_sql = True
            elif parent and parent.startswith("http"):
                terms = await fetch_children(
                    db, version_id, parent, entity_type,
                    hide_obsolete=hide_obsolete, limit=limit, offset=offset, lang=lang)
                served_from_sql = True
            # Any other parent value is the "all entities" fallback listing,
            # which is not a hierarchy question — leave it to the store.

    if served_from_sql:
        pass
    elif is_root:
        # Two-pass root detection avoids correlated FILTER NOT EXISTS (O(n²) on large ontologies).
        # Pass 1: all entities with labels. Pass 2: entities that have a named parent. Subtract in Python.
        _NOT_DEPRECATED = _NOT_DEPRECATED_CLASS

        if is_any_property:
            prop_filter = _PROP_SUBTYPE_FILTER.get(entity_type, _PROP_UNION)
            child_type_filter = _PROP_SUBTYPE_CHILD_FILTER.get(entity_type, f"{{ {_PROP_UNION} }}")
            all_q = f"""
                PREFIX owl: <http://www.w3.org/2002/07/owl#>
                PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
                SELECT ?class ?label WHERE {{
                    GRAPH <{g}> {{
                        {{ {prop_filter} }}
                        BIND(?entity AS ?class)
                        FILTER(isIRI(?class))
                        {_NOT_DEPRECATED_ENTITY}
                        OPTIONAL {{ ?class rdfs:label ?label }}
                    }}
                }}
                ORDER BY ?class
            """
            non_root_q = f"""
                PREFIX owl: <http://www.w3.org/2002/07/owl#>
                PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
                SELECT DISTINCT ?class WHERE {{
                    GRAPH <{g}> {{
                        ?class rdfs:subPropertyOf ?parent .
                        FILTER(isIRI(?class) && isIRI(?parent)
                               && !STRENDS(str(?parent), "#topObjectProperty")
                               && !STRENDS(str(?parent), "#topDataProperty"))
                        {child_type_filter}
                    }}
                }}
            """
        else:
            all_q = f"""
                PREFIX owl: <http://www.w3.org/2002/07/owl#>
                PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
                SELECT ?class ?label WHERE {{
                    GRAPH <{g}> {{
                        {{ ?class a owl:Class }} UNION {{ ?class a rdfs:Class }}
                        FILTER(isIRI(?class))
                        {_NOT_DEPRECATED}
                        OPTIONAL {{ ?class rdfs:label ?label }}
                    }}
                }}
                ORDER BY ?class
            """
            non_root_q = f"""
                PREFIX owl: <http://www.w3.org/2002/07/owl#>
                PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
                SELECT DISTINCT ?class WHERE {{
                    GRAPH <{g}> {{
                        ?class rdfs:subClassOf ?parent .
                        {{ ?class a owl:Class }} UNION {{ ?class a rdfs:Class }}
                        {{ ?parent a owl:Class }} UNION {{ ?parent a rdfs:Class }}
                        FILTER(isIRI(?class) && isIRI(?parent) && str(?parent) != "{_OWL_THING_STR}")
                    }}
                }}
            """

        def _run_root_two_pass(s, aq, nrq, off, lim):
            seen: dict[str, tuple[str | None, int, str | None]] = {}
            for row in s.query(aq):
                iri = row["class"].value
                lbl = _row_label(row)
                lt = _row_lang(row)
                score = _label_score(lt)
                prev = seen.get(iri)
                if prev is None or score > prev[1]:
                    seen[iri] = (lbl, score, lt)
            non_roots = {row["class"].value for row in s.query(nrq)}
            roots = [(iri, lbl, lt) for iri, (lbl, _, lt) in seen.items() if iri not in non_roots]
            roots.sort(key=lambda x: (x[1] or x[0]).lower())
            return roots[off: off + lim]

        if is_any_property:
            # Properties number in the hundreds at most, so the original
            # enumerate-and-subtract path costs nothing here.
            page = await asyncio.to_thread(
                _run_root_two_pass, store, all_q, non_root_q, offset, limit)
        else:
            # Classes can number ~800k (DRON), where labelling and sorting the
            # whole set to display a handful of roots dominated the request.
            from ontoexplorer.modules.hierarchy.roots import compute_roots
            all_roots = await asyncio.to_thread(
                compute_roots, store, g,
                lang=lang, deprecated_filter=_NOT_DEPRECATED_CLASS,
            )
            page = all_roots[offset: offset + limit]
        terms = [{"iri": iri, "label": lbl, "lang": lt} for iri, lbl, lt in page]

    elif is_any_property:
        prop_filter = _PROP_SUBTYPE_FILTER.get(entity_type, _PROP_UNION)
        if parent.startswith("http"):
            query = f"""
                PREFIX owl: <http://www.w3.org/2002/07/owl#>
                PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
                SELECT ?class ?label WHERE {{
                    GRAPH <{g}> {{
                        {{ {prop_filter} }}
                        BIND(?entity AS ?class)
                        FILTER(isIRI(?class))
                        {_NOT_DEPRECATED_ENTITY}
                        ?class rdfs:subPropertyOf <{parent}> .
                        OPTIONAL {{ ?class rdfs:label ?label }}
                    }}
                }}
                ORDER BY ?class
                LIMIT {limit} OFFSET {offset}
            """
        else:
            query = f"""
                PREFIX owl: <http://www.w3.org/2002/07/owl#>
                PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
                SELECT ?class ?label WHERE {{
                    GRAPH <{g}> {{
                        {{ {prop_filter} }}
                        BIND(?entity AS ?class)
                        FILTER(isIRI(?class))
                        {_NOT_DEPRECATED_ENTITY}
                        OPTIONAL {{ ?class rdfs:label ?label }}
                    }}
                }}
                ORDER BY ?class
                LIMIT {limit} OFFSET {offset}
            """

        terms = await asyncio.to_thread(_deduped_terms, store, query)

    elif parent.startswith("http"):
        # Direct subclasses of the given parent IRI
        query = f"""
            PREFIX owl: <http://www.w3.org/2002/07/owl#>
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT ?class ?label WHERE {{
                GRAPH <{g}> {{
                    {{ ?class a owl:Class }} UNION {{ ?class a rdfs:Class }}
                    FILTER(isIRI(?class))
                    {_NOT_DEPRECATED_CLASS}
                    ?class rdfs:subClassOf <{parent}> .
                    OPTIONAL {{ ?class rdfs:label ?label }}
                }}
            }}
            ORDER BY ?class
            LIMIT {limit} OFFSET {offset}
        """

        terms = await asyncio.to_thread(_deduped_terms, store, query)

    else:
        # Fallback: all named classes
        query = f"""
            PREFIX owl: <http://www.w3.org/2002/07/owl#>
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT ?class ?label WHERE {{
                GRAPH <{g}> {{
                    {{ ?class a owl:Class }} UNION {{ ?class a rdfs:Class }}
                    FILTER(isIRI(?class))
                    {_NOT_DEPRECATED_CLASS}
                    OPTIONAL {{ ?class rdfs:label ?label }}
                }}
            }}
            ORDER BY ?class
            LIMIT {limit} OFFSET {offset}
        """

        terms = await asyncio.to_thread(_deduped_terms, store, query)

    # Filter out inverse object properties when requested
    if hide_inverse and is_any_property and terms:
        inv_q = f"""
            PREFIX owl: <http://www.w3.org/2002/07/owl#>
            SELECT DISTINCT ?prop WHERE {{
                GRAPH <{g}> {{
                    ?anyProp owl:inverseOf ?prop .
                    FILTER(isIRI(?prop) && isIRI(?anyProp))
                }}
            }}
        """

        def _run_inverse(s, q):
            return {row["prop"].value for row in s.query(q)}

        inverse_iris = await asyncio.to_thread(_run_inverse, store, inv_q)
        terms = [t for t in terms if t["iri"] not in inverse_iris]

    # Find which terms have children (single query over the fetched IRIs).
    # The SQL path computes this inline, so this is the store path only.
    if terms and not served_from_sql:
        values_block = " ".join(f"<{t['iri']}>" for t in terms)
        if is_any_property:
            child_q = f"""
                PREFIX owl: <http://www.w3.org/2002/07/owl#>
                PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
                SELECT DISTINCT ?parent WHERE {{
                    GRAPH <{g}> {{
                        ?child rdfs:subPropertyOf ?parent .
                        FILTER(isIRI(?child))
                        VALUES ?parent {{ {values_block} }}
                    }}
                }}
            """
        else:
            child_q = f"""
                PREFIX owl: <http://www.w3.org/2002/07/owl#>
                PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
                SELECT DISTINCT ?parent WHERE {{
                    GRAPH <{g}> {{
                        ?child rdfs:subClassOf ?parent .
                        {{ ?child a owl:Class }} UNION {{ ?child a rdfs:Class }}
                        FILTER(isIRI(?child))
                        VALUES ?parent {{ {values_block} }}
                    }}
                }}
            """

        def _run_children(s, q):
            return {row["parent"].value for row in s.query(q)}

        has_children_iris = await asyncio.to_thread(_run_children, store, child_q)
        for t in terms:
            t["has_children"] = t["iri"] in has_children_iris

    # Augment terms with source (imported-from) from entity_index (#242 Stage 2).
    try:
        from ontoexplorer.api.ols._entity_source import source_for, version_label_map
        _lmap = await version_label_map(db, version_id)
        for t in terms:
            t["source"] = source_for(_lmap, t["iri"])
    except Exception:
        for t in terms:
            t.setdefault("source", "")

    response = {"terms": terms, "offset": offset, "limit": limit, "parent": parent}

    # Cache root results so the second load (and every panel re-open) is instant (skip for hide_inverse)
    if is_root and offset == 0 and not hide_inverse:
        try:
            from ontoexplorer.modules.search.indexer import _get_redis
            _r = _get_redis()
            from ontoexplorer.modules.hierarchy.roots import ROOT_CACHE_TTL, root_cache_key
            # Long-lived: the root set only changes when the version is
            # re-ingested or re-indexed, which invalidates it explicitly. At 300 s
            # a DRON-sized ontology re-paid a ~60 s query every five minutes.
            _cache_key = root_cache_key(version_id, entity_type, limit, hide_obsolete, lang)
            _r.setex(_cache_key, ROOT_CACHE_TTL, _json.dumps(response))
        except Exception:
            pass

    return response


def _sparql_term_props(
    store, props_q: str, sub_q: str, count_q: str | None = None
) -> tuple[list, list[str], int]:
    """Run the term-detail queries synchronously (called via asyncio.to_thread).

    Returns (property rows, subclass IRIs, total subclasses). The subclass query
    is capped, so the count is asked separately — it is an indexed aggregate
    (23 ms on DRON's largest class) and is the only way to report an honest
    total next to a truncated list.
    """
    prop_rows = list(store.query(props_q))
    if not prop_rows:
        return prop_rows, [], 0
    sub_iris = [r["sub"].value for r in store.query(sub_q)]
    if count_q is None:
        return prop_rows, sub_iris, len(sub_iris)
    total = int(list(store.query(count_q))[0]["n"].value)
    return prop_rows, sub_iris, total


# Usage relation → Manchester frame keyword.
_USAGE_MOS_KEYWORD = {
    "subClassOf":      "SubClassOf",
    "equivalentClass": "EquivalentTo",
    "disjointWith":    "DisjointWith",
}


def _mos_mark_clickable(store, graph_node, tokens: list[dict]) -> list[dict]:
    """Set `in_ontology` on each IRI token via a cheap per-IRI existence check.

    An IRI is clickable when it is the subject of at least one triple in this
    graph — i.e. a described entity with its own term page. This avoids the
    full-graph scan that `manchester._known_iris` does (which would run on every
    uncached term-detail load); we only probe the handful of IRIs actually
    rendered, each an indexed lookup.
    """
    import pyoxigraph
    seen: dict[str, bool] = {}
    for tok in tokens:
        if tok.get("t") != "iri":
            continue
        iri = tok["iri"]
        hit = seen.get(iri)
        if hit is None:
            hit = any(True for _ in store.quads_for_pattern(
                pyoxigraph.NamedNode(iri), None, None, graph_node))
            seen[iri] = hit
        tok["in_ontology"] = hit
    return tokens


def _render_prop_expr(store, graph_node, node, label_fn, depth: int = 0) -> list[dict]:
    """Render an OWL object-property expression as Manchester tokens.

    Handles named properties and ObjectInverseOf (`owl:inverseOf` blank nodes,
    e.g. inside a property chain: `p o inverse q`). `render_class_expression`
    only covers class expressions, so an inverse-property bnode would otherwise
    leak as `[bnode:…]`.
    """
    import pyoxigraph
    if isinstance(node, pyoxigraph.NamedNode):
        return [{"t": "iri", "label": label_fn(node.value), "iri": node.value, "in_ontology": False}]
    if isinstance(node, pyoxigraph.BlankNode) and depth < 10:
        inv = list(store.quads_for_pattern(
            node, pyoxigraph.NamedNode(_OWL + "inverseOf"), None, graph_node))
        if inv:
            return [
                {"t": "text", "v": "inverse "},
                *_render_prop_expr(store, graph_node, inv[0].object, label_fn, depth + 1),
            ]
    if isinstance(node, pyoxigraph.Literal):
        return [{"t": "text", "v": node.value}]
    return [{"t": "text", "v": "(anonymous property)"}]


def _usage_page_rows(full_store, g_iri: str, base_q: str, offset: int, limit: int,
                     key_fields: tuple[str, ...]):
    """Resolve one usage page's restriction blank nodes for rendering.

    The proxy owns pagination (its ``OFFSET/LIMIT`` result is authoritative for
    order and slice), but it can't walk a restriction blank node by label. So we
    seed a bounded closure at just this page's classes and match each proxy row to
    the same restriction in the closure by its named columns — yielding a
    walkable ``?r``/``?filler`` while preserving the proxy's exact ordering. This
    is bounded by the page size (≤ limit classes), so it stays cheap even at deep
    offsets on a heavily-reused term.

    Returns ``(rows, walk_store, graph_node)`` where each row is the closure's row
    for a page position (or the proxy row itself when the store is embedded and
    already walks blank nodes natively, or when no closure row matched).
    """
    import pyoxigraph as ox
    from collections import deque

    graph_node = ox.NamedNode(g_iri)
    proxy_rows = list(full_store.query(f"{base_q}\nOFFSET {offset} LIMIT {limit}"))
    if not proxy_rows:
        return [], full_store, graph_node
    classes = list(dict.fromkeys(r["class"].value for r in proxy_rows))
    walk = _bnode_walk_store(full_store, g_iri, classes)
    if walk is full_store:
        return proxy_rows, walk, graph_node

    def _key(row) -> tuple:
        out: list[str] = []
        for f in key_fields:
            t = row[f]
            if isinstance(t, (ox.NamedNode, ox.Literal)):
                out.append(t.value)
            else:
                out.append("_b" if t is not None else "")
        return tuple(out)

    index: dict[tuple, deque] = {}
    for wr in walk.query(base_q):
        index.setdefault(_key(wr), deque()).append(wr)
    rows = []
    for r in proxy_rows:
        dq = index.get(_key(r))
        rows.append(dq.popleft() if dq else r)  # closure row (walkable) in proxy order
    return rows, walk, graph_node


def _sparql_usage(full_store, g_iri: str, base_q: str, offset: int, limit: int,
                  label_fn, term_iri: str) -> list[dict]:
    """Assemble property-usage rows for one page (called via asyncio.to_thread).

    Restriction structure (`render_class_expression`, nested `filler_expr`) is
    walked against a per-page closure store; IRI clickability is probed against
    the full graph (`full_store`), which the proxy resolves fine for named IRIs.
    """
    import pyoxigraph
    from ontoexplorer.modules.diff import manchester as _mos
    rows, walk, graph_node = _usage_page_rows(
        full_store, g_iri, base_q, offset, limit,
        ("class", "relation", "restrictType", "filler"),
    )
    mos_labels: dict[str, str] = {}
    result = []
    for row in rows:
        cls_iri = row["class"].value
        relation = row["relation"].value if row["relation"] is not None else "subClassOf"
        rtype = row["restrictType"].value if row["restrictType"] else "?"
        filler = row["filler"]
        filler_val = filler.value if filler is not None else None
        filler_label: str | None = None
        filler_expr: dict | None = None
        if isinstance(filler, pyoxigraph.BlankNode):
            # Anonymous class expression (e.g. `some (r some X)` or `some (A and B)`):
            # render the whole nested structure recursively instead of leaking the
            # blank-node id. The UI renders filler_expr via ExprNode.
            filler_expr = _build_class_expr(walk, graph_node, filler, label_fn)
        elif filler_val and (filler_val.startswith("http") or filler_val.startswith("urn:")):
            filler_label = label_fn(filler_val)

        # Whole axiom in Manchester syntax: `<Class> SubClassOf <restriction>`.
        # `?r` is the anonymous superclass (the restriction on this property), so
        # rendering it yields e.g. `hasFather some Man` with proper nesting.
        manchester: list[dict] | None = None
        r_node = row["r"]
        if r_node is not None:
            kw = _USAGE_MOS_KEYWORD.get(relation, "SubClassOf")
            toks: list[dict] = [
                {"t": "iri", "label": label_fn(cls_iri), "iri": cls_iri, "in_ontology": False},
                {"t": "text", "v": f" {kw} "},
                *_mos.render_class_expression(
                    walk, graph_node, r_node, labels=mos_labels, known_iris=frozenset()),
            ]
            manchester = _mos_mark_clickable(full_store, graph_node, toks)

        result.append({
            "class_iri":    cls_iri,
            "class_label":  label_fn(cls_iri),
            "relation":     relation,
            "restriction":  rtype,
            "filler_iri":   filler_val if filler_val and filler_val.startswith("http") else None,
            "filler_label": None if filler_expr else (filler_label or filler_val),
            "filler_expr":  filler_expr,
            "manchester":   manchester,
        })
    return result


def _class_usage_queries(g_iri: str, term_iri: str) -> tuple[str, str]:
    """(usage, disjoint) SPARQL for "where is this class referenced?"."""
    cu_q = f"""
        PREFIX owl:  <http://www.w3.org/2002/07/owl#>
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT DISTINCT ?class ?relation ?prop ?restrictType ?r WHERE {{
            GRAPH <{g_iri}> {{
                {{ ?r owl:someValuesFrom <{term_iri}> . ?r owl:onProperty ?prop . BIND("some" AS ?restrictType) }}
                UNION {{ ?r owl:allValuesFrom <{term_iri}> . ?r owl:onProperty ?prop . BIND("only" AS ?restrictType) }}
                UNION {{ ?r owl:hasValue <{term_iri}> . ?r owl:onProperty ?prop . BIND("value" AS ?restrictType) }}
                {{ ?class rdfs:subClassOf ?r . FILTER(isIRI(?class)) BIND("subClassOf" AS ?relation) }}
                UNION {{ ?class owl:equivalentClass ?r . FILTER(isIRI(?class)) BIND("equivalentClass" AS ?relation) }}
            }}
        }}
        ORDER BY ?class ?relation ?prop
    """
    disj_q = f"""
        PREFIX owl: <http://www.w3.org/2002/07/owl#>
        SELECT ?class WHERE {{
            GRAPH <{g_iri}> {{
                ?class owl:disjointWith <{term_iri}> . FILTER(isIRI(?class))
            }}
        }}
        ORDER BY ?class
        LIMIT {USAGE_SQL_LIMIT}
    """
    return cu_q, disj_q


def _sparql_class_usage(full_store, g_iri: str, base_cu_q: str, offset: int, limit: int,
                        disj_q: str, label_fn, adc_map: dict, term_iri: str) -> list[dict]:
    """Assemble class-usage rows (restrictions referencing this class as filler,
    plus disjoint-with) for one page (called via asyncio.to_thread).

    The restriction (`?r`) structure is walked against a per-page closure store;
    the disjoint-with rows are named-only and read from `full_store` directly,
    which the proxy resolves fine.
    """
    from ontoexplorer.modules.diff import manchester as _mos
    rows, walk, graph_node = _usage_page_rows(
        full_store, g_iri, base_cu_q, offset, limit,
        ("class", "relation", "prop", "restrictType"),
    )
    mos_labels: dict[str, str] = {}

    def _disjoint_mos(cls_iri: str) -> list[dict]:
        return _mos_mark_clickable(full_store, graph_node, [
            {"t": "iri", "label": label_fn(cls_iri), "iri": cls_iri, "in_ontology": False},
            {"t": "text", "v": " DisjointWith "},
            {"t": "iri", "label": label_fn(term_iri), "iri": term_iri, "in_ontology": False},
        ])

    seen: set[str] = set()
    result: list[dict] = []
    for row in rows:
        cls_iri = row["class"].value
        relation = row["relation"].value if row["relation"] is not None else "subClassOf"
        prop_iri = row["prop"].value if row["prop"] else None
        rtype = row["restrictType"].value if row["restrictType"] else "?"
        key = f"{cls_iri}||{relation}||{prop_iri}||{rtype}"
        if key not in seen:
            seen.add(key)
            # `?r` is the restriction on `cls_iri` whose filler is this term, so
            # rendering it yields e.g. `hasFather some <term>` — the whole axiom.
            r_node = row["r"]
            kw = _USAGE_MOS_KEYWORD.get(relation, "SubClassOf")
            manchester = _mos_mark_clickable(full_store, graph_node, [
                {"t": "iri", "label": label_fn(cls_iri), "iri": cls_iri, "in_ontology": False},
                {"t": "text", "v": f" {kw} "},
                *_mos.render_class_expression(
                    walk, graph_node, r_node, labels=mos_labels, known_iris=frozenset()),
            ]) if r_node is not None else None
            result.append({
                "class_iri":      cls_iri,
                "class_label":    label_fn(cls_iri),
                "relation":       relation,
                "property_iri":   prop_iri,
                "property_label": label_fn(prop_iri) if prop_iri else None,
                "restriction":    rtype,
                "manchester":     manchester,
            })
    for row in full_store.query(disj_q):
        cls_iri = row["class"].value
        key = f"{cls_iri}||disjointWith"
        if key not in seen:
            seen.add(key)
            result.append({
                "class_iri":      cls_iri,
                "class_label":    label_fn(cls_iri),
                "relation":       "disjointWith",
                "property_iri":   None,
                "property_label": None,
                "restriction":    "",
                "manchester":     _disjoint_mos(cls_iri),
            })
    for co_iri in adc_map.get(term_iri, []):
        key = f"{co_iri}||disjointWith"
        if key not in seen:
            seen.add(key)
            result.append({
                "class_iri":      co_iri,
                "class_label":    label_fn(co_iri),
                "relation":       "disjointWith",
                "property_iri":   None,
                "property_label": None,
                "restriction":    "",
                "manchester":     _disjoint_mos(co_iri),
            })
    result.sort(key=lambda x: (x["class_label"] or x["class_iri"]).lower())
    return result


_TERM_DETAIL_CACHE_TTL = 300  # 5 minutes — term details are essentially static within a version


# A class page shows a sample of its hierarchy, not all of it. DRON's `entity`
# root has 771k transitive subclasses; returning them produced a 73 MB response
# no UI could use. 200 matches one page of the navigation tree, which is where a
# reader goes to browse the rest.
USAGE_PAGE_SIZE = 10
USAGE_SQL_LIMIT = USAGE_PAGE_SIZE + 1  # +1 to detect has_more without a COUNT query

TERM_RELATION_LIMIT = 200


def bound_relation(iris: list) -> tuple[list, int, bool]:
    """(capped list, true total, whether it was cut)."""
    total = len(iris)
    if total <= TERM_RELATION_LIMIT:
        return iris, total, False
    return iris[:TERM_RELATION_LIMIT], total, True


def _term_detail_cache_key(ontology_id: str, version_id: str, term_iri: str, lang: str | None) -> str:
    import hashlib
    payload = f"{ontology_id}\x1f{version_id}\x1f{term_iri}\x1f{lang or ''}"
    h = hashlib.blake2b(payload.encode(), digest_size=16).hexdigest()
    # v5: property-usage rows now carry `filler_expr` (recursive render of
    #     blank-node fillers, e.g. datatype restrictions / nested expressions).
    # v4: ClassRef items in term-detail now carry `source` for chip rendering.
    return f"search:term:v5:{h}"


@router.get("/{ontology_id}/{version_id}/terms/{term_iri:path}", summary="Term detail")
async def get_term(
    ontology_id: str,
    version_id: str,
    term_iri: str,
    lang: str | None = Query(None, description="BCP-47 language tag"),
    db: AsyncSession = Depends(get_db),
    _user=Depends(get_current_user),
):
    # term_iri is a raw path segment reaching a dozen SPARQL templates below,
    # each formatting it between angle brackets, on an anonymous route. Reject
    # at the boundary rather than at every sink; a value that cannot be written
    # as an IRIREF could not name anything in the store either.
    if not is_safe_iri(term_iri):
        raise HTTPException(status_code=400, detail="Malformed term IRI")
    import asyncio
    import json as _json_cache
    from ontoexplorer.clients.oxigraph import get_store, graph_iri
    from ontoexplorer.modules.search.indexer import _get_redis

    version = await _get_version_or_404(db, ontology_id, version_id)

    # Response cache — repeat clicks across a session are essentially free.
    _r_cache = _get_redis()
    _cache_key = _term_detail_cache_key(ontology_id, version_id, term_iri, lang)
    _cached = await asyncio.to_thread(_r_cache.get, _cache_key)
    if _cached:
        return _json_cache.loads(_cached)

    store = get_store()
    g_iri = graph_iri(ontology_id, version_id)

    # Fetch raw asserted properties + asserted subclasses (both blocking — run in thread)
    props_query = f"""
        PREFIX owl: <http://www.w3.org/2002/07/owl#>
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT ?pred ?obj (lang(?obj) AS ?lang) WHERE {{
            GRAPH <{g_iri}> {{
                <{term_iri}> ?pred ?obj .
                FILTER(isIRI(?obj) || isLiteral(?obj))
            }}
        }}
    """
    # LIMIT in the query, not after: DRON's `entity` root has 771k asserted
    # subclasses, and materialising them to then discard all but 200 was most of
    # the request. One past the cap is enough to know the list was cut.
    asserted_sub_query = f"""
        SELECT ?sub WHERE {{
            GRAPH <{g_iri}> {{
                ?sub <http://www.w3.org/2000/01/rdf-schema#subClassOf> <{term_iri}> .
                FILTER(isIRI(?sub))
            }}
        }}
        ORDER BY ?sub
        LIMIT {TERM_RELATION_LIMIT + 1}
    """
    asserted_sub_count_query = f"""
        SELECT (COUNT(?sub) AS ?n) WHERE {{
            GRAPH <{g_iri}> {{
                ?sub <http://www.w3.org/2000/01/rdf-schema#subClassOf> <{term_iri}> .
                FILTER(isIRI(?sub))
            }}
        }}
    """
    prop_rows, asserted_sub_iris, asserted_sub_total = await asyncio.to_thread(
        _sparql_term_props, store, props_query, asserted_sub_query,
        asserted_sub_count_query,
    )
    if not prop_rows:
        raise HTTPException(status_code=404, detail="Term not found in this ontology version")

    properties: dict[str, list] = {}
    properties_typed: dict[str, list] = {}
    for row in prop_rows:
        pred = row["pred"].value
        obj_node = row["obj"]
        obj_val = obj_node.value
        _lang_node = row["lang"]
        lang_tag = _lang_node.value if (_lang_node is not None and _lang_node.value) else None
        properties.setdefault(pred, []).append(obj_val)
        properties_typed.setdefault(pred, []).append({"value": obj_val, "lang": lang_tag})

    # Determine is_property up front — ELK only classifies classes, so for
    # properties we skip both ELK calls (saves ~2-3 s wall-clock per property page).
    _OWL_PROP_TYPES = {
        "http://www.w3.org/2002/07/owl#ObjectProperty",
        "http://www.w3.org/2002/07/owl#DatatypeProperty",
        "http://www.w3.org/2002/07/owl#AnnotationProperty",
    }
    rdf_types = set(properties.get("http://www.w3.org/1999/02/22-rdf-syntax-ns#type", []))
    is_property = bool(rdf_types & _OWL_PROP_TYPES)

    # Inferred sub/superclasses from ELK — run concurrently, ignore if not ready
    async def _elk_subclasses():
        try:
            return await elk_subclasses(version_id, term_iri, direct=False, reasoner=version.reasoner)
        except (ReasoningNotReadyError, ClassNotFoundError):
            return {}
        except Exception:
            return {}

    async def _elk_superclasses():
        try:
            return await elk_superclasses(version_id, term_iri, direct=False, reasoner=version.reasoner)
        except (ReasoningNotReadyError, ClassNotFoundError):
            return {}
        except Exception:
            return {}

    if is_property:
        elk_sub_result = elk_sup_result = {}
    else:
        elk_sub_result, elk_sup_result = await asyncio.gather(
            _elk_subclasses(), _elk_superclasses()
        )

    _OWL_THING = "http://www.w3.org/2002/07/owl#Thing"
    _OWL_NOTHING = "http://www.w3.org/2002/07/owl#Nothing"
    # owl:Thing is filtered (noise — every class is a subclass of Thing).
    # owl:Nothing is NOT filtered out of superclasses — when ELK reports
    # `<C> ⊑ owl:Nothing` it means C is unsatisfiable, and the UI explicitly
    # wants to surface that. Symmetric: don't filter Thing out of subclasses
    # because Thing is rarely (only-for-inconsistent-ontologies) reported as a
    # subclass of anything.
    inferred_sub_iris: list[str] = [
        s for s in elk_sub_result.get("subclasses", [])
        if s != _OWL_THING
    ]
    inferred_sup_iris: list[str] = [
        s for s in elk_sup_result.get("superclasses", [])
        if s != _OWL_THING
    ]

    # Asserted superclasses — named-class targets of rdfs:subClassOf
    RDFS_SC = "http://www.w3.org/2000/01/rdf-schema#subClassOf"
    asserted_sup_iris = [v for v in properties.get(RDFS_SC, [])
                         if v.startswith("http://") or v.startswith("https://") or v.startswith("urn:")]


    # Labels + import-sources come from entity_index (#242 Stage 2). The relation
    # IRIs are bulk-prefetched from Postgres just below (one query); these sync
    # helpers read that cache, and IRIs discovered late (e.g. blank-node class
    # expressions inside `_build_class_expr`) fall back to the IRI local name
    # rather than a per-IRI Redis HGETALL.
    _label_cache: dict[str, str] = {}
    # Map IRI → import-source short-name (e.g. 'bfo', 'iao'). Empty/missing
    # means the IRI is native to this ontology — frontend renders no chip.
    _source_cache: dict[str, str] = {}

    def _fallback(iri: str) -> str:
        fragment = iri.rstrip("/")
        return fragment.split("#")[-1] if "#" in fragment else fragment.split("/")[-1]

    def _resolve_labels(iris) -> None:
        for i in dict.fromkeys(iris):
            if i and i not in _label_cache:
                _label_cache[i] = _fallback(i)

    def _label(iri: str) -> str:
        cached = _label_cache.get(iri)
        if cached is not None:
            return cached
        label = _fallback(iri)
        _label_cache[iri] = label
        return label

    def _term_list(iris: list[str]) -> list[dict]:
        _resolve_labels(iris)
        items = [
            {"iri": iri, "label": _label(iri), "source": _source_cache.get(iri, "")}
            for iri in iris
        ]
        items.sort(key=lambda t: (t["label"] or t["iri"]).lower())
        return items

    # Prefetch labels for everything we already know we'll need. Postgres
    # `entity_index` is the source of truth for the search/keyword stack and now
    # for label lookups too — one SQL round-trip serves any number of IRIs.
    # IRIs not in entity_index (blank-node-derived expressions discovered late
    # in `_build_class_expr`) fall back to a Redis HGETALL in `_label()` below.
    # Cap the subclass lists here, before anything else walks them. They are
    # only ever displayed, and a class near the root has a transitive closure of
    # 771k on DRON — resolving a label for each was ~15 s of Redis round trips
    # to render 200 rows.
    _sub_i_total = len(inferred_sub_iris)
    _sub_i_cut = _sub_i_total > TERM_RELATION_LIMIT
    inferred_sub_iris = inferred_sub_iris[:TERM_RELATION_LIMIT]
    _sub_a_cut = asserted_sub_total > TERM_RELATION_LIMIT
    asserted_sub_iris = asserted_sub_iris[:TERM_RELATION_LIMIT]

    _pre_iris: list[str] = [term_iri]  # include the term itself so its source is cached
    _pre_iris.extend(asserted_sub_iris)
    _pre_iris.extend(inferred_sub_iris)
    # (both already capped above — see _sub_total / _sub_i_total)
    _pre_iris.extend(asserted_sup_iris)
    _pre_iris.extend(inferred_sup_iris)
    for _vals in properties.values():
        for _v in _vals:
            if isinstance(_v, str) and _v.startswith(("http://", "https://", "urn:")):
                _pre_iris.append(_v)

    if _pre_iris:
        _unique_pre = list(dict.fromkeys(_pre_iris))
        _pg_label_rows = (await db.execute(
            text("""
                SELECT iri, primary_label, source
                FROM entity_index
                WHERE version_id = :vid AND iri = ANY(:iris)
            """),
            {"vid": version_id, "iris": _unique_pre},
        )).all()
        for row in _pg_label_rows:
            _label_cache[row.iri] = row.primary_label
            if row.source:
                _source_cache[row.iri] = row.source
        # IRIs not in entity_index get the fragment fallback up-front so we
        # don't fall back to Redis on every miss.
        for _i in _unique_pre:
            _label_cache.setdefault(_i, _fallback(_i))

    # All ancestors: asserted direct parents first, then ELK-inferred (ELK strips asserted parents from its output)
    _all_ancestor_iris: list[str] = list(dict.fromkeys(asserted_sup_iris + inferred_sup_iris))

    import pyoxigraph as _ox

    # ── Sync Oxigraph block ──────────────────────────────────────────────────
    # All blank-node / quad-pattern walks bundled into one threaded function so
    # the entire block runs concurrently with the SPARQL queries below.
    def _compute_oxigraph_block() -> dict:
        _graph_node   = _ox.NamedNode(g_iri)
        _term_node    = _ox.NamedNode(term_iri)
        _RDFS_SC_NODE = _ox.NamedNode("http://www.w3.org/2000/01/rdf-schema#subClassOf")
        _OWL_EQ_CLASS = _ox.NamedNode(_OWL + "equivalentClass")
        _OWL_DISJOINT_NODE = _ox.NamedNode(_OWL + "disjointWith")
        _OWL_DISJOINT_UNION_NODE = _ox.NamedNode(_OWL + "disjointUnionOf")

        # Blank-node axiom walks (super/equivalent/disjoint expressions, general
        # class axioms) go through the term's closure store: the HTTP proxy can't
        # dereference a stored blank node, so both the root-finding pattern
        # queries AND the recursive walk must run against the same self-consistent
        # closure (see _bnode_walk_store). The graph-wide AllDisjointClasses map
        # stays on `store` but via a blank-node-free SPARQL path.
        _bn = _bnode_walk_store(store, g_iri, [term_iri])

        # Superclass expressions — blank-node targets of rdfs:subClassOf
        superclass_expressions: list[dict] = []
        for _quad in _bn.quads_for_pattern(_term_node, _RDFS_SC_NODE, None, _graph_node):
            if isinstance(_quad.object, _ox.BlankNode):
                _expr = _build_class_expr(_bn, _graph_node, _quad.object, _label)
                if _expr.get("type") != "unknown":
                    superclass_expressions.append(_expr)

        # NOTE: inferred_superclass_expressions and inferred_disjoint_with —
        # both ancestor-walking loops — moved to the lazy /expanded endpoint.

        # Equivalent classes (owl:equivalentClass)
        equivalent_to: list[dict] = []
        for _quad in _bn.quads_for_pattern(_term_node, _OWL_EQ_CLASS, None, _graph_node):
            _expr = _build_class_expr(_bn, _graph_node, _quad.object, _label)
            if _expr.get("type") != "unknown":
                equivalent_to.append(_expr)

        # Disjoint with (owl:disjointWith)
        disjoint_with: list[dict] = []
        for _quad in _bn.quads_for_pattern(_term_node, _OWL_DISJOINT_NODE, None, _graph_node):
            _expr = _build_class_expr(_bn, _graph_node, _quad.object, _label)
            if _expr.get("type") != "unknown":
                disjoint_with.append(_expr)

        # AllDisjointClasses map: iri → co-member IRIs
        _adc_map = _adc_map_via_sparql(store, g_iri)

        # NOTE: inferred_disjoint_with moved to /expanded endpoint.

        # Disjoint union of (owl:disjointUnionOf) — each value is an rdf:List
        disjoint_union_of: list[list[dict]] = []
        for _quad in _bn.quads_for_pattern(_term_node, _OWL_DISJOINT_UNION_NODE, None, _graph_node):
            _members = [
                _build_class_expr(_bn, _graph_node, _item, _label)
                for _item in _rdf_list_items(_bn, _graph_node, _quad.object)
            ]
            if _members:
                disjoint_union_of.append(_members)

        # General class axioms — blank nodes whose rdfs:subClassOf target is this term
        general_class_axioms: list[dict] = []
        for _quad in _bn.quads_for_pattern(None, _RDFS_SC_NODE, _term_node, _graph_node):
            if isinstance(_quad.subject, _ox.BlankNode):
                _expr = _build_class_expr(_bn, _graph_node, _quad.subject, _label)
                if _expr.get("type") != "unknown":
                    general_class_axioms.append(_expr)

        return {
            "superclass_expressions": superclass_expressions,
            "equivalent_to": equivalent_to,
            "disjoint_with": disjoint_with,
            "disjoint_union_of": disjoint_union_of,
            "general_class_axioms": general_class_axioms,
            "_adc_map": _adc_map,
        }

    # Default page size for usage/class_usage tables. Frontend renders the first
    # USAGE_PAGE_SIZE rows and offers a "Show more" button (separate endpoint).

    # ── Per-query helpers ───────────────────────────────────────────────────
    # Each returns its raw rows; label resolution happens after the gather.
    def _run_usage_query(s) -> list[dict]:
        base_q = f"""
            PREFIX owl:  <http://www.w3.org/2002/07/owl#>
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT ?class ?relation ?restrictType ?filler ?r WHERE {{
                GRAPH <{g_iri}> {{
                    {{ ?class rdfs:subClassOf ?r . BIND("subClassOf" AS ?relation) }}
                    UNION {{ ?class owl:equivalentClass ?r . BIND("equivalentClass" AS ?relation) }}
                    ?r owl:onProperty <{term_iri}> .
                    FILTER(isIRI(?class))
                    {{ ?r owl:someValuesFrom ?filler . BIND("some" AS ?restrictType) }}
                    UNION {{ ?r owl:allValuesFrom ?filler . BIND("only" AS ?restrictType) }}
                    UNION {{ ?r owl:hasValue ?filler . BIND("value" AS ?restrictType) }}
                    UNION {{ ?r owl:minCardinality ?filler . BIND("min" AS ?restrictType) }}
                    UNION {{ ?r owl:maxCardinality ?filler . BIND("max" AS ?restrictType) }}
                    UNION {{ ?r owl:cardinality ?filler . BIND("exactly" AS ?restrictType) }}
                    UNION {{ ?r owl:minQualifiedCardinality ?filler . BIND("min" AS ?restrictType) }}
                    UNION {{ ?r owl:maxQualifiedCardinality ?filler . BIND("max" AS ?restrictType) }}
                    UNION {{ ?r owl:qualifiedCardinality ?filler . BIND("exactly" AS ?restrictType) }}
                }}
            }}
            ORDER BY ?class ?relation ?restrictType
        """
        return _sparql_usage(s, g_iri, base_q, 0, USAGE_SQL_LIMIT, _label, term_iri)

    def _run_property_axioms(s) -> list[list[dict]]:
        """The property's identity/chain axioms as Manchester token lines.

        Covers equivalentProperty and propertyChainAxiom (the latter walked from
        its RDF list into `p1 o p2 o …`, with inverse members rendered as
        `inverse q`). subPropertyOf is rendered separately as the Super-properties
        list. Each entry is a full subject-first axiom line.
        """
        import pyoxigraph as ox
        gnode = ox.NamedNode(g_iri)
        term = ox.NamedNode(term_iri)
        # Chain axioms / inverse-property expressions are blank-node structures,
        # so root-finding and walking go through the term's closure; clickability
        # is probed against the full store `s`.
        _bn = _bnode_walk_store(s, g_iri, [term_iri])

        def _line(keyword: str, obj_tokens: list[dict]) -> list[dict]:
            return _mos_mark_clickable(s, gnode, [
                {"t": "iri", "label": _label(term_iri), "iri": term_iri, "in_ontology": False},
                {"t": "text", "v": f" {keyword} "},
                *obj_tokens,
            ])

        out: list[list[dict]] = []
        for q in _bn.quads_for_pattern(
            term, ox.NamedNode(_OWL + "equivalentProperty"), None, gnode):
            out.append(_line("EquivalentTo", _render_prop_expr(_bn, gnode, q.object, _label)))
        # Property chains: object is an RDF list of property expressions →
        # `p1 o p2 o …`; members may be `inverse q` (ObjectInverseOf bnodes).
        for q in _bn.quads_for_pattern(
            term, ox.NamedNode(_OWL + "propertyChainAxiom"), None, gnode):
            chain: list[dict] = []
            for i, item in enumerate(_rdf_list_items(_bn, gnode, q.object)):
                if i:
                    chain.append({"t": "text", "v": " o "})
                chain.extend(_render_prop_expr(_bn, gnode, item, _label))
            if chain:
                out.append(_line("SubPropertyChain", chain))
        return out

    def _run_schema_props_query(s) -> list[dict]:
        q = f"""
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT DISTINCT ?prop ?range WHERE {{
                GRAPH <{g_iri}> {{
                    {{ ?prop rdfs:domain <{term_iri}> }}
                    UNION {{ ?prop <https://schema.org/domainIncludes> <{term_iri}> }}
                    OPTIONAL {{
                        {{ ?prop rdfs:range ?range }} UNION {{ ?prop <https://schema.org/rangeIncludes> ?range }}
                        FILTER(isIRI(?range))
                    }}
                    FILTER(isIRI(?prop))
                }}
            }}
            ORDER BY ?prop
            LIMIT 200
        """
        return [
            {"prop_iri": row["prop"].value,
             "range_iri": row["range"].value if row["range"] is not None else None}
            for row in s.query(q)
        ]

    def _run_inh_schema_props_query(s, anc_iris: list[str]) -> list[dict]:
        if not anc_iris:
            return []
        anc_values = " ".join(f"<{iri}>" for iri in anc_iris)
        q = f"""
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT DISTINCT ?prop ?range ?ancestor WHERE {{
                GRAPH <{g_iri}> {{
                    {{ ?prop rdfs:domain ?ancestor }}
                    UNION {{ ?prop <https://schema.org/domainIncludes> ?ancestor }}
                    OPTIONAL {{
                        {{ ?prop rdfs:range ?range }} UNION {{ ?prop <https://schema.org/rangeIncludes> ?range }}
                        FILTER(isIRI(?range))
                    }}
                    FILTER(isIRI(?prop))
                    VALUES ?ancestor {{ {anc_values} }}
                }}
            }}
            ORDER BY ?ancestor ?prop
            LIMIT 500
        """
        return [
            {"prop_iri": row["prop"].value,
             "range_iri": row["range"].value if row["range"] is not None else None,
             "from_iri": row["ancestor"].value}
            for row in s.query(q)
        ]

    def _check_is_inverse_target(s) -> bool:
        q = f"""
            PREFIX owl: <http://www.w3.org/2002/07/owl#>
            ASK {{ GRAPH <{g_iri}> {{ ?p owl:inverseOf <{term_iri}> . FILTER(isIRI(?p)) }} }}
        """
        return bool(s.query(q))

    # ── Run everything concurrently ──────────────────────────────────────────
    # Phase 1 (Oxigraph sync block + direct schema_properties / usage / inverse-target).
    # `inherited_schema_properties` is deferred to the /expanded endpoint because the
    # 30-ancestor VALUES SPARQL is the next slowest piece after ELK.
    _phase1 = [
        asyncio.to_thread(_compute_oxigraph_block),       # 0: includes _adc_map
        asyncio.to_thread(_check_is_inverse_target, store),  # 1
    ]
    if is_property:
        _phase1.append(asyncio.to_thread(_run_usage_query, store))         # 2
        _phase1.append(asyncio.to_thread(_run_property_axioms, store))     # 3
    else:
        _phase1.append(asyncio.to_thread(_run_schema_props_query, store))  # 2

    _results_1 = await asyncio.gather(*_phase1)
    _ox_result = _results_1[0]
    is_inverse_target = _results_1[1]

    superclass_expressions          = _ox_result["superclass_expressions"]
    equivalent_to                   = _ox_result["equivalent_to"]
    disjoint_with                   = _ox_result["disjoint_with"]
    disjoint_union_of               = _ox_result["disjoint_union_of"]
    general_class_axioms            = _ox_result["general_class_axioms"]
    _adc_map                        = _ox_result["_adc_map"]
    # Deferred to /expanded — empty in the main response.
    inferred_superclass_expressions: list[dict] = []
    inferred_disjoint_with: list[dict] = []
    inherited_schema_properties: list[dict] = []

    usage: list[dict] = []
    schema_properties: list[dict] = []
    property_axioms: list[list[dict]] = []
    usage_has_more = False
    class_usage_has_more = False

    if is_property:
        _usage_rows = _results_1[2]
        usage_has_more = len(_usage_rows) > USAGE_PAGE_SIZE
        usage = _usage_rows[:USAGE_PAGE_SIZE]
        property_axioms = _results_1[3]
    else:
        _dp_rows = _results_1[2]
        _resolve_labels(
            [r["prop_iri"] for r in _dp_rows]
            + [r["range_iri"] for r in _dp_rows if r["range_iri"]]
        )
        for row in _dp_rows:
            schema_properties.append({
                "prop_iri": row["prop_iri"],
                "prop_label": _label(row["prop_iri"]),
                "range_iri": row["range_iri"],
                "range_label": _label(row["range_iri"]) if row["range_iri"] else None,
            })

    # class_usage is deferred to /term-expanded. Finding the restrictions that
    # reference a class costs ~4 s on a DRON-sized graph whatever the class —
    # it was 4 s of every class page, including leaves with no usages at all.
    # The panel now renders first and this section fills in, matching how the
    # inferred-walk sections already behave.
    class_usage: list[dict] = []

    # Term's import-source from the entity_index prefetch above (#242 Stage 2).
    source = _source_cache.get(term_iri, "")

    _RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
    top_label = (properties.get(_RDFS_LABEL) or [None])[0] or _label(term_iri)

    # Language resolution and typed arrays
    from ontoexplorer.modules.search.lang import resolve_lang
    from ontoexplorer.models.db import Ontology as _Ontology
    from sqlalchemy import select as _select

    _ontology_row = (await db.execute(
        _select(_Ontology).where(_Ontology.id == ontology_id)
    )).scalar_one_or_none()
    effective_lang = resolve_lang(lang, _ontology_row, _user if isinstance(_user, type(None)) is False else None)

    # Ordered, not sets: the first entry for a language wins, so iteration order
    # decides which label is shown. As sets that order was arbitrary, and a
    # skos:altLabel could outrank the rdfs:label for the same term from one run
    # to the next — "food" displayed as its synonym "nourishment".
    #
    # altLabel stays last so it is still a label of last resort for ontologies
    # that carry nothing else, while never displacing a real one. It is also
    # listed in _SYNONYM_PREDS, so it appears as a synonym as well.
    _LABEL_PREDS = (
        "http://www.w3.org/2000/01/rdf-schema#label",
        "http://www.w3.org/2004/02/skos/core#prefLabel",
        "http://www.w3.org/2004/02/skos/core#altLabel",
    )
    # Likewise ordered: a formal definition outranks a free-text rdfs:comment.
    _DEFINITION_PREDS = (
        "http://purl.obolibrary.org/obo/IAO_0000115",
        "http://www.w3.org/2004/02/skos/core#definition",
        "http://www.w3.org/2000/01/rdf-schema#comment",
    )
    # IAO_0000600 — semi-formal description used by BFO/OBO for primitive
    # entities that resist a closed-form definition. Surfaced as its own
    # field so the UI can render it directly after the formal definition.
    _ELUCIDATION_PREDS = (
        "http://purl.obolibrary.org/obo/IAO_0000600",
    )
    _SYNONYM_PREDS = (
        "http://www.geneontology.org/formats/oboInOwl#hasExactSynonym",
        "http://www.geneontology.org/formats/oboInOwl#hasRelatedSynonym",
        "http://www.geneontology.org/formats/oboInOwl#hasBroadSynonym",
        "http://www.geneontology.org/formats/oboInOwl#hasNarrowSynonym",
        # SKOS ontologies express synonyms here. It was absent, so a purely
        # SKOS ontology showed no synonyms at all — its alt labels surfaced
        # only as a last-resort label. The registry and the detected profile
        # both classify this as a synonym property.
        "http://www.w3.org/2004/02/skos/core#altLabel",
    )

    def _dedup_by_value(entries: list[dict]) -> list[dict]:
        """Drop repeats, keyed on value *and* language.

        Deduping on value alone silently lost a language whenever two spelled a
        term identically — "alimento"@pt-BR dropped for colliding with
        "alimento"@es — so asking for Portuguese fell back to English on a term
        that genuinely had a Portuguese label. The tag is collapsed to its
        primary subtag to match how labels are compared everywhere else.
        """
        from ontoexplorer.modules.search.lang import canonical_lang
        seen: set[tuple[str, str]] = set()
        out = []
        for e in entries:
            key = (e["value"], canonical_lang(e.get("lang") or ""))
            if key not in seen:
                seen.add(key)
                out.append(e)
        return out

    term_labels       = _dedup_by_value([v for p in _LABEL_PREDS       for v in properties_typed.get(p, [])])
    term_definitions  = _dedup_by_value([v for p in _DEFINITION_PREDS  for v in properties_typed.get(p, [])])
    term_elucidations = _dedup_by_value([v for p in _ELUCIDATION_PREDS for v in properties_typed.get(p, [])])
    term_synonyms     = _dedup_by_value([v for p in _SYNONYM_PREDS     for v in properties_typed.get(p, [])])

    # Suppress encoding-corrupted labels/synonyms — non-ASCII destroyed at the
    # source (e.g. 'Vía' -> 'V??a', CJK -> '????') — so a term never renders as
    # '?????'. The corruption is upstream and lossy; we only avoid showing it.
    from ontoexplorer.modules.search.label_quality import clean_display_label, is_corrupt_label
    term_labels   = [v for v in term_labels   if not is_corrupt_label(v.get("value"))]
    term_synonyms = [v for v in term_synonyms if not is_corrupt_label(v.get("value"))]

    # Primary label, and the language it is actually in. The fallback used to be
    # entries[0] — whichever label property the profile queried first — so on a
    # class whose profile also treats skos:altLabel as a label, a synonym could
    # outrank the real label. See pick_label.
    from ontoexplorer.modules.search.lang import pick_label

    typed_label, typed_label_lang = pick_label(term_labels, effective_lang)
    if typed_label is None:
        typed_label = clean_display_label(None, term_iri)

    # For individuals: resolve rdf:type classes (excluding OWL meta-types) with labels
    _OWL_META = {
        "http://www.w3.org/2002/07/owl#NamedIndividual",
        "http://www.w3.org/2002/07/owl#Class",
        "http://www.w3.org/2002/07/owl#ObjectProperty",
        "http://www.w3.org/2002/07/owl#DatatypeProperty",
        "http://www.w3.org/2002/07/owl#AnnotationProperty",
        "http://www.w3.org/2002/07/owl#Ontology",
        "http://www.w3.org/1999/02/22-rdf-syntax-ns#Property",
        "http://www.w3.org/2000/01/rdf-schema#Class",
    }
    _RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
    type_of = []
    if "http://www.w3.org/2002/07/owl#NamedIndividual" in properties.get(_RDF_TYPE, []):
        type_of = _term_list([iri for iri in properties.get(_RDF_TYPE, []) if iri not in _OWL_META])

    # Human-readable label for each predicate IRI used by this term — joined
    # from entity_index (annotation properties in this same ontology version
    # are themselves indexed entities). Frontend renders the predicate column
    # using this map, falling back to a static well-known table and the IRI
    # fragment.
    from ontoexplorer.models.db import EntityIndex as _EntityIndex
    _pred_iris = list(properties_typed.keys())
    property_labels: dict[str, str] = {}
    # Predicate IRI -> its OWL entity type (object_property / data_property /
    # annotation_property) as recorded in the index. Lets the frontend render an
    # individual's object/data property assertions in their own always-visible
    # sections rather than lumping them into the toggle-gated annotations table.
    property_types: dict[str, str] = {}
    if _pred_iris:
        _pl_rows = (await db.execute(
            _select(_EntityIndex.iri, _EntityIndex.primary_label, _EntityIndex.type).where(
                _EntityIndex.version_id == version_id,
                _EntityIndex.iri.in_(_pred_iris),
            )
        )).all()
        property_labels = {iri: clean_display_label(label, iri) for iri, label, _t in _pl_rows}
        property_types = {iri: _t for iri, _label, _t in _pl_rows}

    # Cap what crosses the wire. The asserted subclass list is already bounded by
    # its query; the other three arrive whole.
    _sup_a = bound_relation(asserted_sup_iris)
    _sup_i = bound_relation(inferred_sup_iris)
    # Subclass lists were capped at source; carry their recorded totals.
    _sub_a = (asserted_sub_iris, asserted_sub_total, _sub_a_cut)
    _sub_i = (inferred_sub_iris, _sub_i_total, _sub_i_cut)

    # Overlay entity_index labels onto IRIs that appear only inside class
    # expressions / usage axioms (restriction properties & fillers, operands,
    # general class axioms). `_label` fragment-fell-back for these because they
    # are discovered after the `_pre_iris` prefetch; resolve them in one query so
    # an axiom reads "has subject some clinician", not "CLCO_0002502 some CLCO_0000108".
    _expr_structs = [
        superclass_expressions, inferred_superclass_expressions, equivalent_to,
        disjoint_with, inferred_disjoint_with, disjoint_union_of,
        general_class_axioms, usage, property_axioms, class_usage,
        schema_properties, inherited_schema_properties,
    ]
    _expr_iris: set[str] = set()
    for _s in _expr_structs:
        _collect_expr_iris(_s, _expr_iris)
    _expr_labels = await _entity_index_labels(db, version_id, _expr_iris)
    if _expr_labels:
        for _s in _expr_structs:
            _apply_expr_labels(_s, _expr_labels)

    _payload = {
        "iri": term_iri,
        "label": clean_display_label(typed_label if term_labels else top_label, term_iri),
        "labels": term_labels,
        "definitions": term_definitions,
        "elucidations": term_elucidations,
        "synonyms": term_synonyms,
        # The language of the label returned above, not the one requested:
        # echoing the request back reported a German fallback as "pt".
        "lang": typed_label_lang if term_labels else effective_lang,
        "source": source,
        "properties": properties_typed,
        "property_labels": property_labels,
        "property_types": property_types,
        "type_of": type_of,
        "is_inverse_target": is_inverse_target,
        "superclasses": {
            "asserted": _term_list(_sup_a[0]),
            "inferred": _term_list(_sup_i[0]),
        },
        "subclasses": {
            "asserted": _term_list(_sub_a[0]),
            "inferred": _term_list(_sub_i[0]),
        },
        # The lists above are capped at TERM_RELATION_LIMIT so a class near the
        # root stays a small response; these describe the full hierarchy.
        "relation_totals": {
            "superclasses_asserted": _sup_a[1], "superclasses_inferred": _sup_i[1],
            "subclasses_asserted": _sub_a[1], "subclasses_inferred": _sub_i[1],
        },
        "relation_truncated": {
            "superclasses_asserted": _sup_a[2], "superclasses_inferred": _sup_i[2],
            "subclasses_asserted": _sub_a[2], "subclasses_inferred": _sub_i[2],
        },
        "superclass_expressions": superclass_expressions,
        "inferred_superclass_expressions": inferred_superclass_expressions,
        "equivalent_to": equivalent_to,
        "disjoint_with": disjoint_with,
        "inferred_disjoint_with": inferred_disjoint_with,
        "disjoint_union_of": disjoint_union_of,
        "general_class_axioms": general_class_axioms,
        "usage": usage,
        "usage_has_more": usage_has_more,
        "property_axioms": property_axioms,
        "class_usage": class_usage,
        "class_usage_has_more": class_usage_has_more,
        "schema_properties": schema_properties,
        "inherited_schema_properties": inherited_schema_properties,
    }
    await asyncio.to_thread(_r_cache.set, _cache_key, _json_cache.dumps(_payload), _TERM_DETAIL_CACHE_TTL)
    return _payload


@router.get(
    "/{ontology_id}/{version_id}/term-usage/{term_iri:path}",
    summary="Paginated usage / class_usage rows for a term (Show more)",
)
async def get_term_usage_page(
    ontology_id: str,
    version_id: str,
    term_iri: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _user=Depends(get_current_user),
):
    """Return a paginated slice of the usage rows for a term.

    Routes to `usage` (property-onProperty restrictions) if the term is a property,
    otherwise `class_usage` (axioms referencing the term as filler / disjoint).
    Used by the frontend's "Show more" button on term-detail tables.
    """
    # term_iri is a raw path segment reaching a dozen SPARQL templates below,
    # each formatting it between angle brackets, on an anonymous route. Reject
    # at the boundary rather than at every sink; a value that cannot be written
    # as an IRIREF could not name anything in the store either.
    if not is_safe_iri(term_iri):
        raise HTTPException(status_code=400, detail="Malformed term IRI")
    import asyncio
    from ontoexplorer.clients.oxigraph import get_store, graph_iri
    from ontoexplorer.api.ols._entity_source import label_for, version_label_map

    await _get_version_or_404(db, ontology_id, version_id)
    store = get_store()
    g_iri = graph_iri(ontology_id, version_id)

    # Labels for this version are prefetched from entity_index (#242 Stage 2) so the
    # threaded SPARQL usage walkers can resolve filler/class labels synchronously
    # without a per-IRI Redis lookup.
    _lmap = await version_label_map(db, version_id)

    def _label(iri: str) -> str:
        return label_for(_lmap, iri)

    def _relabel_rows(rows: list[dict]) -> list[dict]:
        # The leading class token uses `_label` (entity_index), but the Manchester
        # restriction is rendered against the closure store, which lacks named-IRI
        # labels — so its property/filler tokens fall back to the local name.
        # Overlay the entity_index label for every indexed IRI in the rows.
        iris: set[str] = set()
        _collect_expr_iris(rows, iris)
        labels = {i: _lmap[i][0] for i in iris if i in _lmap and _lmap[i][0]}
        if labels:
            _apply_expr_labels(rows, labels)
        return rows

    # Determine kind via the term's rdf:type. Cheap: one SPARQL ASK.
    def _is_property(s) -> bool:
        q = f"""
            PREFIX owl: <http://www.w3.org/2002/07/owl#>
            ASK {{
              GRAPH <{g_iri}> {{
                {{ <{term_iri}> a owl:ObjectProperty }}
                UNION {{ <{term_iri}> a owl:DatatypeProperty }}
                UNION {{ <{term_iri}> a owl:AnnotationProperty }}
              }}
            }}
        """
        return bool(s.query(q))

    is_prop = await asyncio.to_thread(_is_property, store)

    sql_offset = offset
    sql_limit = limit + 1  # +1 to detect has_more

    if is_prop:
        q = f"""
            PREFIX owl:  <http://www.w3.org/2002/07/owl#>
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT ?class ?relation ?restrictType ?filler ?r WHERE {{
                GRAPH <{g_iri}> {{
                    {{ ?class rdfs:subClassOf ?r . BIND("subClassOf" AS ?relation) }}
                    UNION {{ ?class owl:equivalentClass ?r . BIND("equivalentClass" AS ?relation) }}
                    ?r owl:onProperty <{term_iri}> .
                    FILTER(isIRI(?class))
                    {{ ?r owl:someValuesFrom ?filler . BIND("some" AS ?restrictType) }}
                    UNION {{ ?r owl:allValuesFrom ?filler . BIND("only" AS ?restrictType) }}
                    UNION {{ ?r owl:hasValue ?filler . BIND("value" AS ?restrictType) }}
                    UNION {{ ?r owl:minCardinality ?filler . BIND("min" AS ?restrictType) }}
                    UNION {{ ?r owl:maxCardinality ?filler . BIND("max" AS ?restrictType) }}
                    UNION {{ ?r owl:cardinality ?filler . BIND("exactly" AS ?restrictType) }}
                    UNION {{ ?r owl:minQualifiedCardinality ?filler . BIND("min" AS ?restrictType) }}
                    UNION {{ ?r owl:maxQualifiedCardinality ?filler . BIND("max" AS ?restrictType) }}
                    UNION {{ ?r owl:qualifiedCardinality ?filler . BIND("exactly" AS ?restrictType) }}
                }}
            }}
            ORDER BY ?class ?relation ?restrictType
        """
        rows = _relabel_rows(await asyncio.to_thread(
            _sparql_usage, store, g_iri, q, sql_offset, sql_limit, _label, term_iri
        ))
        has_more = len(rows) > limit
        return {"kind": "property", "offset": offset, "limit": limit,
                "items": rows[:limit], "has_more": has_more}

    # class_usage path needs _adc_map (blank-node-free SPARQL — the HTTP proxy
    # can't walk the anonymous members list by label).
    cu_q = f"""
        PREFIX owl:  <http://www.w3.org/2002/07/owl#>
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT DISTINCT ?class ?relation ?prop ?restrictType ?r WHERE {{
            GRAPH <{g_iri}> {{
                {{ ?r owl:someValuesFrom <{term_iri}> . ?r owl:onProperty ?prop . BIND("some" AS ?restrictType) }}
                UNION {{ ?r owl:allValuesFrom <{term_iri}> . ?r owl:onProperty ?prop . BIND("only" AS ?restrictType) }}
                UNION {{ ?r owl:hasValue <{term_iri}> . ?r owl:onProperty ?prop . BIND("value" AS ?restrictType) }}
                {{ ?class rdfs:subClassOf ?r . FILTER(isIRI(?class)) BIND("subClassOf" AS ?relation) }}
                UNION {{ ?class owl:equivalentClass ?r . FILTER(isIRI(?class)) BIND("equivalentClass" AS ?relation) }}
            }}
        }}
        ORDER BY ?class ?relation ?prop
    """
    disj_q = f"""
        PREFIX owl: <http://www.w3.org/2002/07/owl#>
        SELECT ?class WHERE {{
            GRAPH <{g_iri}> {{
                ?class owl:disjointWith <{term_iri}> . FILTER(isIRI(?class))
            }}
        }}
        ORDER BY ?class
        OFFSET {sql_offset} LIMIT {sql_limit}
    """
    _adc_map = await asyncio.to_thread(_adc_map_via_sparql, store, g_iri)
    rows = _relabel_rows(await asyncio.to_thread(
        _sparql_class_usage, store, g_iri, cu_q, sql_offset, sql_limit, disj_q,
        _label, _adc_map, term_iri
    ))
    has_more = len(rows) > limit
    return {"kind": "class", "offset": offset, "limit": limit,
            "items": rows[:limit], "has_more": has_more}


# ── Term detail (expanded) ───────────────────────────────────────────────────

_TERM_EXPANDED_CACHE_TTL = 300


def _term_expanded_cache_key(ontology_id: str, version_id: str, term_iri: str, lang: str | None) -> str:
    import hashlib
    payload = f"{ontology_id}\x1f{version_id}\x1fexp\x1f{term_iri}\x1f{lang or ''}"
    h = hashlib.blake2b(payload.encode(), digest_size=16).hexdigest()
    return f"search:term:{h}"


@router.get(
    "/{ontology_id}/{version_id}/term-expanded/{term_iri:path}",
    summary="Lazy-loaded heavy sections of a term — inferred superclass expressions, "
            "inferred disjoint-with, inherited schema_properties",
)
async def get_term_expanded(
    ontology_id: str,
    version_id: str,
    term_iri: str,
    lang: str | None = Query(None, description="BCP-47 language tag (currently unused; reserved)"),
    db: AsyncSession = Depends(get_db),
    _user=Depends(get_current_user),
):
    """The three sections lifted off the main /terms/{iri} response.

    The main endpoint now returns ~1 s cold because these expensive
    ancestor-walking sections defer here. Frontend fetches this asynchronously
    after the main panel renders, so the user sees most data immediately and
    the inferred-walk results fill in shortly after.
    """
    # term_iri is a raw path segment reaching a dozen SPARQL templates below,
    # each formatting it between angle brackets, on an anonymous route. Reject
    # at the boundary rather than at every sink; a value that cannot be written
    # as an IRIREF could not name anything in the store either.
    if not is_safe_iri(term_iri):
        raise HTTPException(status_code=400, detail="Malformed term IRI")
    import asyncio
    import json as _json_cache
    from ontoexplorer.clients.oxigraph import get_store, graph_iri
    from ontoexplorer.modules.search.indexer import _get_redis

    version = await _get_version_or_404(db, ontology_id, version_id)

    _r_cache = _get_redis()
    _cache_key = _term_expanded_cache_key(ontology_id, version_id, term_iri, lang)
    _cached = await asyncio.to_thread(_r_cache.get, _cache_key)
    if _cached:
        return _json_cache.loads(_cached)

    store = get_store()
    g_iri = graph_iri(ontology_id, version_id)

    # Labels prefetched from entity_index (#242 Stage 2); _resolve_labels is a no-op
    # now (the whole version is already loaded) kept for call-site compatibility.
    from ontoexplorer.api.ols._entity_source import label_for, version_label_map
    _lmap = await version_label_map(db, version_id)

    def _resolve_labels(iris) -> None:
        return None

    def _label(iri: str) -> str:
        return label_for(_lmap, iri)

    def _relabel(*structs) -> None:
        # Overlay entity_index labels onto IRIs rendered inside class expressions /
        # usage axioms — the Manchester restriction tokens resolve against the
        # closure store, which has no named-IRI labels, so they'd show local names.
        iris: set[str] = set()
        for s in structs:
            _collect_expr_iris(s, iris)
        labels = {i: _lmap[i][0] for i in iris if i in _lmap and _lmap[i][0]}
        if labels:
            for s in structs:
                _apply_expr_labels(s, labels)

    # Resolve ancestors via ELK (cached). Skip ELK for properties — empty result.
    rdf_types_q = f"""
        PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
        SELECT ?t WHERE {{ GRAPH <{g_iri}> {{ <{term_iri}> rdf:type ?t . FILTER(isIRI(?t)) }} }}
    """
    def _get_types(s):
        return [row["t"].value for row in s.query(rdf_types_q)]

    rdf_types = set(await asyncio.to_thread(_get_types, store))
    _PROP_TYPES = {
        "http://www.w3.org/2002/07/owl#ObjectProperty",
        "http://www.w3.org/2002/07/owl#DatatypeProperty",
        "http://www.w3.org/2002/07/owl#AnnotationProperty",
    }
    is_property = bool(rdf_types & _PROP_TYPES)

    asserted_sup_q = f"""
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT ?sup WHERE {{
            GRAPH <{g_iri}> {{ <{term_iri}> rdfs:subClassOf ?sup . FILTER(isIRI(?sup)) }}
        }}
    """
    def _get_asserted_sups(s):
        return [row["sup"].value for row in s.query(asserted_sup_q)]

    asserted_sup_iris = await asyncio.to_thread(_get_asserted_sups, store)

    if not is_property:
        try:
            sup_result = await elk_superclasses(version_id, term_iri, direct=False, reasoner=version.reasoner)
        except Exception:
            sup_result = {}
        _OWL_THING = "http://www.w3.org/2002/07/owl#Thing"
        inferred_sup_iris = [s for s in sup_result.get("superclasses", []) if s != _OWL_THING]
    else:
        inferred_sup_iris = []

    _all_ancestor_iris = list(dict.fromkeys(asserted_sup_iris + inferred_sup_iris))

    # Sync Oxigraph block for the two ancestor-walking sections.
    import pyoxigraph as _ox
    import json as _json_mod

    def _compute_expanded_ox() -> dict:
        _graph_node   = _ox.NamedNode(g_iri)
        _RDFS_SC_NODE = _ox.NamedNode("http://www.w3.org/2000/01/rdf-schema#subClassOf")
        _OWL_DISJOINT_NODE = _ox.NamedNode(_OWL + "disjointWith")

        # Ancestors' blank-node axiom walks go through a closure seeded at the
        # ancestors (the HTTP proxy can't dereference stored blank nodes); the
        # AllDisjointClasses map uses a blank-node-free SPARQL path on `store`.
        _bn = _bnode_walk_store(store, g_iri, _all_ancestor_iris)

        # inferred_superclass_expressions
        inferred_superclass_expressions: list[dict] = []
        _seen_expr_keys: set[str] = set()
        for _sup_iri in _all_ancestor_iris[:20]:
            _sup_node = _ox.NamedNode(_sup_iri)
            for _quad in _bn.quads_for_pattern(_sup_node, _RDFS_SC_NODE, None, _graph_node):
                if isinstance(_quad.object, _ox.BlankNode):
                    _expr = _build_class_expr(_bn, _graph_node, _quad.object, _label)
                    if _expr.get("type") != "unknown":
                        _key = _json_mod.dumps(_expr, sort_keys=True)
                        if _key not in _seen_expr_keys:
                            _seen_expr_keys.add(_key)
                            inferred_superclass_expressions.append({
                                "expr": _expr,
                                "from_iri": _sup_iri,
                                "from_label": _label(_sup_iri),
                            })
            if len(inferred_superclass_expressions) >= 50:
                break

        # _adc_map (full graph scan; isolated to this endpoint now)
        _adc_map = _adc_map_via_sparql(store, g_iri)

        # Prefetch partner labels in one pipeline
        partner_iris: list[str] = []
        for _anc in _all_ancestor_iris:
            partner_iris.extend(_adc_map.get(_anc, []))
        _resolve_labels(partner_iris)

        # inferred_disjoint_with — walk ancestors; pairwise + AllDisjointClasses
        inferred_disjoint_with: list[dict] = []
        _seen_disjoint_keys: set[str] = set()
        for _sup_iri in _all_ancestor_iris:
            _sup_node = _ox.NamedNode(_sup_iri)
            for _quad in _bn.quads_for_pattern(_sup_node, _OWL_DISJOINT_NODE, None, _graph_node):
                _expr = _build_class_expr(_bn, _graph_node, _quad.object, _label)
                if _expr.get("type") != "unknown":
                    _key = _json_mod.dumps(_expr, sort_keys=True)
                    if _key not in _seen_disjoint_keys:
                        _seen_disjoint_keys.add(_key)
                        inferred_disjoint_with.append({
                            "expr": _expr, "from_iri": _sup_iri, "from_label": _label(_sup_iri),
                        })
            for _partner_iri in _adc_map.get(_sup_iri, []):
                _expr = {"type": "named", "iri": _partner_iri, "label": _label(_partner_iri)}
                _key = _json_mod.dumps(_expr, sort_keys=True)
                if _key not in _seen_disjoint_keys:
                    _seen_disjoint_keys.add(_key)
                    inferred_disjoint_with.append({
                        "expr": _expr, "from_iri": _sup_iri, "from_label": _label(_sup_iri),
                    })

        return {
            "inferred_superclass_expressions": inferred_superclass_expressions,
            "inferred_disjoint_with": inferred_disjoint_with,
        }

    # inherited_schema_properties (only meaningful for classes with ancestors)
    def _run_inh_schema(s):
        _anc_iris = _all_ancestor_iris[:30]
        if not _anc_iris:
            return []
        anc_values = " ".join(f"<{iri}>" for iri in _anc_iris)
        q = f"""
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT DISTINCT ?prop ?range ?ancestor WHERE {{
                GRAPH <{g_iri}> {{
                    {{ ?prop rdfs:domain ?ancestor }}
                    UNION {{ ?prop <https://schema.org/domainIncludes> ?ancestor }}
                    OPTIONAL {{
                        {{ ?prop rdfs:range ?range }} UNION {{ ?prop <https://schema.org/rangeIncludes> ?range }}
                        FILTER(isIRI(?range))
                    }}
                    FILTER(isIRI(?prop))
                    VALUES ?ancestor {{ {anc_values} }}
                }}
            }}
            ORDER BY ?ancestor ?prop
            LIMIT 500
        """
        return [
            {"prop_iri": row["prop"].value,
             "range_iri": row["range"].value if row["range"] is not None else None,
             "from_iri": row["ancestor"].value}
            for row in s.query(q)
        ]

    if is_property:
        ox_result, idp_rows = await asyncio.gather(
            asyncio.to_thread(_compute_expanded_ox),
            asyncio.to_thread(lambda s: [], store),  # no-op, keeps result tuple shape
        )
    else:
        ox_result, idp_rows = await asyncio.gather(
            asyncio.to_thread(_compute_expanded_ox),
            asyncio.to_thread(_run_inh_schema, store),
        )

    # Bulk-resolve labels for inherited_schema_properties rows.
    _resolve_labels(
        [r["prop_iri"] for r in idp_rows]
        + [r["range_iri"] for r in idp_rows if r["range_iri"]]
        + [r["from_iri"] for r in idp_rows]
    )
    inherited_schema_properties = [
        {
            "prop_iri": r["prop_iri"],
            "prop_label": _label(r["prop_iri"]),
            "range_iri": r["range_iri"],
            "range_label": _label(r["range_iri"]) if r["range_iri"] else None,
            "from_iri": r["from_iri"],
            "from_label": _label(r["from_iri"]),
        }
        for r in idp_rows
    ]

    # Lifted off the main term response — see the note there.
    _cu_q, _disj_q = _class_usage_queries(g_iri, term_iri)

    def _class_usage_rows(s_):
        adc = _adc_map_via_sparql(s_, g_iri)
        return _sparql_class_usage(
            s_, g_iri, _cu_q, 0, USAGE_SQL_LIMIT, _disj_q, _label, adc, term_iri
        )

    _cu_rows = await asyncio.to_thread(_class_usage_rows, store)

    # Overlay entity_index labels onto expression-internal IRIs (restriction
    # property/filler tokens, inferred-expression operands) that otherwise render
    # as bare local names.
    _relabel(_cu_rows, ox_result["inferred_superclass_expressions"],
             ox_result["inferred_disjoint_with"])

    payload = {
        "inferred_superclass_expressions": ox_result["inferred_superclass_expressions"],
        "inferred_disjoint_with":          ox_result["inferred_disjoint_with"],
        "inherited_schema_properties":     inherited_schema_properties,
        "class_usage":                     _cu_rows[:USAGE_PAGE_SIZE],
        "class_usage_has_more":            len(_cu_rows) > USAGE_PAGE_SIZE,
    }
    await asyncio.to_thread(_r_cache.set, _cache_key, _json_cache.dumps(payload), _TERM_EXPANDED_CACHE_TTL)
    return payload


# ── Inferred axioms ────────────────────────────────────────────────────────────

@router.get("/{ontology_id}/{version_id}/inferred", summary="Inferred subclass axioms from OWL-EL reasoning")
async def list_inferred(
    ontology_id: str,
    version_id: str,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """
    Return inferred subClassOf axioms for a version.
    The :inferred named graph is populated by the reason_ontology Celery task.
    Returns 404 if reasoning has not yet completed.
    """
    await _get_version_or_404(db, ontology_id, version_id)
    from ontoexplorer.clients.oxigraph import get_store, graph_iri, inferred_subclass_page

    store = get_store()
    inferred_iri = graph_iri(ontology_id, version_id, inferred=True)

    # Off the event loop, and scanning the predicate index rather than sorting the
    # whole graph — see inferred_subclass_page. The old ORDER-BY-then-page shape
    # was >59 s on sphn's 404k-triple :inferred graph; the api is one process and
    # a tcpSocket readiness probe won't restart a stalled loop.
    import asyncio as _asyncio

    def _run() -> list[dict]:
        try:
            return inferred_subclass_page(store, inferred_iri, offset, limit)
        except Exception:
            return []

    axioms = await _asyncio.to_thread(_run)

    return {
        "version_id": version_id,
        "ontology_id": ontology_id,
        "inferred_graph": inferred_iri,
        "axioms": axioms,
        "offset": offset,
        "limit": limit,
    }


# ── Reasoning query endpoints ──────────────────────────────────────────────────

@router.get("/{ontology_id}/{version_id}/superclasses", summary="Inferred superclasses of a class")
async def get_superclasses(
    ontology_id: str,
    version_id: str,
    cls: str = Query(..., description="Class IRI to look up"),
    direct: bool = Query(False, description="Return only directly asserted superclasses"),
    db: AsyncSession = Depends(get_db),
):
    version = await _get_version_or_404(db, ontology_id, version_id)
    try:
        return await elk_superclasses(version_id, cls, direct=direct, reasoner=version.reasoner)
    except ReasoningNotReadyError:
        raise HTTPException(409, "Reasoning not yet completed — trigger via POST .../reason")
    except ClassNotFoundError:
        raise HTTPException(404, f"Class {cls!r} not found in classification index")
    except Exception:
        raise HTTPException(503, "Reasoning service unavailable")


@router.get("/{ontology_id}/{version_id}/subclasses", summary="Inferred subclasses of a class")
async def get_subclasses(
    ontology_id: str,
    version_id: str,
    cls: str = Query(..., description="Class IRI to look up"),
    direct: bool = Query(False, description="Return only directly asserted subclasses"),
    db: AsyncSession = Depends(get_db),
):
    version = await _get_version_or_404(db, ontology_id, version_id)
    try:
        return await elk_subclasses(version_id, cls, direct=direct, reasoner=version.reasoner)
    except ReasoningNotReadyError:
        raise HTTPException(409, "Reasoning not yet completed — trigger via POST .../reason")
    except ClassNotFoundError:
        raise HTTPException(404, f"Class {cls!r} not found in classification index")
    except Exception:
        raise HTTPException(503, "Reasoning service unavailable")


_OWL_THING    = "http://www.w3.org/2002/07/owl#Thing"
_OWL_NOTHING  = "http://www.w3.org/2002/07/owl#Nothing"


@router.get("/{ontology_id}/{version_id}/inferred-children",
            summary="Direct inferred children of a class (label-resolved)")
async def inferred_children(
    ontology_id: str,
    version_id: str,
    cls: str = Query(_OWL_THING, description="Parent class IRI; defaults to owl:Thing for root"),
    lang: str | None = Query(None, description="Preferred BCP-47 language tag for labels"),
    hide_obsolete: bool = Query(True, description="Exclude owl:deprecated terms"),
    limit: int = Query(2000, ge=1, le=2000, description="Classes per page"),
    offset: int = Query(0, ge=0, description="Classes to skip"),
    db: AsyncSession = Depends(get_db),
):
    """Return direct inferred subclasses from ELK with labels resolved from the Redis index.

    Uses the full cached classification result so a single ELK call covers all nodes.
    Root request (cls=owl:Thing) returns classes with no direct inferred superclass.
    `has_more` says whether there are classes after this page. The first root page also
    carries owl:Nothing when a class is unsatisfiable; it does not count towards `limit`.
    """
    import json as _json
    version = await _get_version_or_404(db, ontology_id, version_id)
    from ontoexplorer.clients.reasoning import get_classification

    # Served from the edges reasoning materialised, when they exist. Deriving
    # this per request cost 16 s for the root and ~2 s per expansion on DRON,
    # because it fetched and parsed the whole classification every time.
    from ontoexplorer.modules.hierarchy.edges import (
        fetch_inferred_children,
        fetch_inferred_roots,
        has_materialised_inferred,
    )
    if await has_materialised_inferred(db, version_id):
        if cls == _OWL_THING:
            terms, has_more = await fetch_inferred_roots(
                db, version_id, hide_obsolete=hide_obsolete, limit=limit, offset=offset,
                lang=lang)
        else:
            terms, has_more = await fetch_inferred_children(
                db, version_id, cls, hide_obsolete=hide_obsolete,
                limit=limit, offset=offset, lang=lang)
        return {"terms": terms, "has_more": has_more, "reasoning_available": True}

    try:
        classification = await get_classification(
            version_id, reasoner=classified_by(version))
    except Exception:
        return {"terms": [], "has_more": False, "reasoning_available": False}

    # Prefetch the version's entities from entity_index (#242 Stage 2) so the
    # threaded _compute() resolves the class set, deprecated set, and labels
    # without Redis. One query; the inferred-tree root needs them all anyway.
    from ontoexplorer.models.db import EntityIndex as _EI
    from ontoexplorer.api.ols._shapes import entity_index_to_legacy_dict as _adapt_ei
    _ei_rows = (await db.execute(select(_EI).where(_EI.version_id == version_id))).scalars().all()
    _class_iris = {row.iri for row in _ei_rows if row.type == "class"}
    deprecated_iris: set[str] = (
        {row.iri for row in _ei_rows if row.deprecated} if hide_obsolete else set())
    _detail_map = {row.iri: _adapt_ei(row) for row in _ei_rows}

    from ontoexplorer.modules.hierarchy.edges import InferredParents

    def _compute() -> dict:
        elk_direct: dict[str, list[str]] = classification.get("direct_superclasses", {})
        elk_all:    dict[str, list[str]] = classification.get("superclasses", {})
        # ELK doesn't put owl:Nothing in direct_superclasses even for unsat
        # classes — they need to be looked up from the separate `unsatisfiable`
        # list. Treat that list as if those classes had owl:Nothing as a direct
        # parent so the inferred tree can place them under it.
        unsat_iris: set[str] = set(classification.get("unsatisfiable", []))
        # owl:Thing is filtered (it's the universal root; every class trivially
        # subclasses it — noise). owl:Nothing is KEPT as a navigable parent so
        # unsatisfiable classes appear under it (Protégé-style "broken corner").

        inferred_parents = InferredParents(elk_direct, elk_all)

        def _direct_parents(c: str) -> list[str]:
            parents = inferred_parents.of(c)
            # If ELK marked this class as unsatisfiable, include owl:Nothing as
            # a direct parent — Protégé convention.
            if c in unsat_iris and _OWL_NOTHING not in parents:
                parents.append(_OWL_NOTHING)
            return parents

        # Include classes that appear only as parents (values) — ELK omits
        # owl:Thing as a superclass, so single-root ontologies like SULO have
        # their root only in the values, never as a key.
        all_classes = set(elk_direct.keys()) | set(elk_all.keys()) | unsat_iris
        for parents in elk_direct.values():
            all_classes.update(parents)
        for parents in elk_all.values():
            all_classes.update(parents)
        # EL reasoners (whelk/ELK) strip owl:Thing and omit classes with no
        # non-trivial subsumptions, so a top-level class with NO subclasses (e.g.
        # SULO's `Process`) is absent from the classification maps entirely. Union
        # in every named class from the index so such classes still appear as
        # inferred roots (they have no inferred parent). owl:Thing/deprecated
        # subtractions below then apply uniformly.
        all_classes |= _class_iris
        all_classes -= {_OWL_THING}
        if hide_obsolete:
            all_classes -= deprecated_iris

        # Pre-build children index (O(N)) so has_children lookups are O(1) not O(N²).
        children_of: dict[str, set[str]] = {}
        for c in all_classes:
            for p in _direct_parents(c):
                children_of.setdefault(p, set()).add(c)

        # When unsat classes exist, surface owl:Nothing as a synthetic top-level
        # node so the user can expand into the population of unsatisfiable
        # classes from the inferred tree's root.
        nothing_children = children_of.get(_OWL_NOTHING, set())

        if cls == _OWL_THING:
            child_iris = sorted(c for c in all_classes if not _direct_parents(c))
        elif cls == _OWL_NOTHING:
            child_iris = sorted(nothing_children)
        else:
            child_iris = sorted(children_of.get(cls, []))
        has_more = len(child_iris) > offset + limit
        child_iris = child_iris[offset:offset + limit]
        if cls == _OWL_THING and offset == 0 and nothing_children:
            child_iris = [_OWL_NOTHING] + child_iris

        # Labels come from the entity_index prefetch above (#242 Stage 2).
        details_list = [_detail_map.get(iri, {}) for iri in child_iris]

        def _label_and_lang(detail: dict) -> tuple[str, str | None]:
            if detail:
                if lang and detail.get("labels"):
                    labels = _json.loads(detail["labels"])
                    match = next((e for e in labels if e.get("lang") == lang), None)
                    if match:
                        return match["value"], lang
                    untagged = next((e for e in labels if not e.get("lang")), None)
                    if untagged:
                        return untagged["value"], None
                if detail.get("label"):
                    return detail["label"], None
            return None, None

        terms = []
        for iri, detail in zip(child_iris, details_list):
            label, lang_tag = _label_and_lang(detail)
            if label is None:
                fragment = iri.rstrip("/")
                label = fragment.split("#")[-1] if "#" in fragment else fragment.split("/")[-1]
            term: dict = {"iri": iri, "label": label, "has_children": bool(children_of.get(iri))}
            source = (detail or {}).get("source")
            if source:
                term["source"] = source
            if lang_tag:
                term["lang"] = lang_tag
            # ELK-detected unsat classes get the red `is_unsatisfiable` flag.
            if iri in unsat_iris:
                term["is_unsatisfiable"] = True
            # The synthetic owl:Nothing node — annotate so the frontend renders
            # it with the same softer-red treatment as in the asserted tree.
            if iri == _OWL_NOTHING:
                term["unsat_children_count"] = len(nothing_children)
            terms.append(term)

        return {"terms": terms, "has_more": has_more, "reasoning_available": True}

    return await asyncio.to_thread(_compute)


@router.get("/{ontology_id}/{version_id}/ancestors",
            summary="Ancestor chain for a term (asserted or inferred)")
async def term_ancestors(
    ontology_id: str,
    version_id: str,
    iri: str = Query(..., description="Term IRI"),
    mode: str = Query("asserted", description="'asserted' or 'inferred'"),
    db: AsyncSession = Depends(get_db),
):
    """Return all ancestors (superclasses) of a term so the UI can expand the tree path."""
    version = await _get_version_or_404(db, ontology_id, version_id)

    if mode == "inferred":
        # One targeted call for this term's transitive superclasses (#282), NOT the
        # full classification blob — that parsed into multi-GB on a large ontology
        # (CHEBI, 218k classes) and OOM-killed the api pod just to walk one term's
        # ancestors. superclasses(direct=False) is exactly the flat ancestor set.
        from ontoexplorer.clients.reasoning import superclasses as _reasoner_superclasses
        from ontoexplorer.api.ols._entity_source import label_for, version_label_map

        try:
            data = await _reasoner_superclasses(version.ontology_id, version_id, iri, direct=False, reasoner=version.reasoner)
        except Exception:
            return {"ancestors": [], "reasoning_available": False}

        _excl = {_OWL_THING, _OWL_NOTHING}
        ancestors = [a for a in data.get("superclasses", []) if a not in _excl]

        _lmap = await version_label_map(db, version_id)
        return {
            "ancestors": [{"iri": a, "label": label_for(_lmap, a)} for a in ancestors],
            "reasoning_available": True,
        }

    # Asserted: SPARQL property path rdfs:subClassOf+
    from ontoexplorer.clients.oxigraph import get_store
    store = get_store()
    g = f"urn:ontology:{ontology_id}:{version_id}"
    query = f"""
        PREFIX owl:  <http://www.w3.org/2002/07/owl#>
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT DISTINCT ?ancestor ?label WHERE {{
            GRAPH <{g}> {{
                <{iri}> rdfs:subClassOf+ ?ancestor .
                ?ancestor a owl:Class .
                FILTER(isIRI(?ancestor))
                FILTER(?ancestor != owl:Thing)
                OPTIONAL {{ ?ancestor rdfs:label ?label }}
            }}
        }}
    """

    def _run(s, q):
        seen: dict[str, tuple[str | None, int]] = {}
        for row in s.query(q):
            iri = row["ancestor"].value
            lbl_node = row["label"]
            label = lbl_node.value if (lbl_node is not None and hasattr(lbl_node, "value")) else None
            lang = (lbl_node.language if hasattr(lbl_node, "language") else None) if lbl_node is not None else None
            score = 2 if lang == "en" else (1 if lang is None or lang == "" else 0)
            prev = seen.get(iri)
            if prev is None or score > prev[1]:
                seen[iri] = (label, score)
        return [{"iri": iri, "label": lbl} for iri, (lbl, _) in seen.items()]

    ancestors_out = await asyncio.to_thread(_run, store, query)
    return {"ancestors": ancestors_out}


class JustificationRequest(BaseModel):
    sub: str
    sup: str | None = None
    type: str | None = None         # "unsatisfiable" when sup is omitted
    max_justifications: int = 1     # 0 = find all


def _dispatch_justification_if_absent(
    version_id: str, ontology_id: str, sub: str, sup: str, max_justifications: int
) -> bool:
    """Dispatch the background justification job unless one is already in flight
    for this (version, sub, sup, max). Returns True (a job is now, or already,
    computing). Deduplicated with a short-lived Redis flag so the frontend's poll
    loop doesn't spawn a fresh multi-minute job on every request."""
    import hashlib
    from ontoexplorer.modules.search.indexer import _get_redis

    h = hashlib.sha256(f"{sub}|{sup}|{max_justifications}".encode()).hexdigest()[:16]
    key = f"justify_inflight:{version_id}:{h}"
    try:
        # First caller wins the dispatch; TTL matches the Celery task hard limit
        # (660s) so a crashed job frees the slot. Once the job caches its result,
        # later polls hit the cache before reaching here and the flag just expires.
        acquired = bool(_get_redis().set(key, "1", nx=True, ex=660))
    except Exception:
        acquired = True  # Redis unavailable → dispatch anyway (better than never)
    if acquired:
        from ontoexplorer.modules.jobs.tasks import compute_justification
        compute_justification.delay(
            version_id=version_id, ontology_id=ontology_id,
            sub=sub, sup=sup, max_justifications=max_justifications,
        )
    return True


@router.get("/{ontology_id}/{version_id}/justification", summary="Justifications for a subclass inference")
async def get_justification(
    ontology_id: str,
    version_id: str,
    sub: str = Query(..., description="Subclass IRI"),
    sup: str = Query(..., description="Superclass IRI"),
    max_justifications: int = Query(3, ge=1, le=5),
    db: AsyncSession = Depends(get_db),
    _ui_only: None = Depends(reject_api_key_auth),
):
    import asyncio
    from ontoexplorer.clients.oxigraph import get_store, graph_iri
    from ontoexplorer.api.ols._entity_source import label_for, version_label_map

    version = await _get_version_or_404(db, ontology_id, version_id)

    _lmap = await version_label_map(db, version_id)

    def _label(iri: str) -> str:
        return label_for(_lmap, iri)

    import re as _re
    _JUST_IRI_RE = _re.compile(r"https?://[^\s()<>\"']+")

    def _labels_for(justs: list[list[str]]) -> dict[str, str]:
        """Resolve a display label for every IRI mentioned in the rendered
        Manchester justification strings, so the UI can show real (incl. OBO)
        labels and clickable links instead of raw IRIs."""
        iris: set[str] = set()
        for just in justs:
            for line in just:
                iris.update(_JUST_IRI_RE.findall(line))
        return {iri: _label(iri) for iri in iris}

    # Justification can take minutes in the reasoner (rustdl re-parses and
    # re-classifies per call, with no reuse API) — far longer than a live HTTP
    # request should block. So this endpoint never computes inline: it peeks the
    # cache, and on a genuine miss dispatches a background job and returns the
    # provisional asserted-chain (BFS) fallback with computing=true. The frontend
    # polls until the real justification lands in the cache.
    computing = False
    try:
        elk_result = await elk_request_justification(
            version_id, sub, sup, max_justifications,
            reasoner=classified_by(version), cache_only=True,
        )
        if elk_result.get("reasoning_available") is False:
            return {
                "justifications": [],
                "format": "manchester",
                "timed_out": False,
                "reasoning_available": False,
                "reason": elk_result.get("reason", "reasoner has no explanations"),
            }
        justifications = elk_result.get("justifications", [])
        if justifications:
            return {
                "justifications": justifications,
                "format": "manchester",
                "timed_out": False,
                "reasoning_available": True,
                "computing": False,
                "labels": _labels_for(justifications),
            }
        # `cached is False` = never computed → dispatch a background job. A cache
        # hit with no justifications is a real "no formal justification" answer,
        # so we don't re-dispatch — we just show the asserted-chain fallback.
        if elk_result.get("cached") is False:
            computing = _dispatch_justification_if_absent(
                version_id, ontology_id, sub, sup, max_justifications)
    except Exception:
        pass  # reasoner-service unreachable → provisional BFS only, no polling

    # Provisional fallback: BFS over asserted subClassOf edges in Oxigraph so the
    # user sees the asserted chain immediately while the reasoner works.
    store  = get_store()
    g_iri  = graph_iri(ontology_id, version_id)
    paths  = await asyncio.to_thread(_find_subclass_path, store, g_iri, sub, sup, _label)
    rendered = _bfs_as_manchester(paths)

    return {"justifications": rendered, "format": "manchester", "timed_out": False,
            "reasoning_available": True, "computing": computing,
            "provisional": computing, "labels": _labels_for(rendered)}


@router.post("/{ontology_id}/{version_id}/justification", summary="Request async justification computation")
async def request_justification(
    ontology_id: str,
    version_id: str,
    body: JustificationRequest,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
    _ui_only: None = Depends(reject_api_key_auth),
):
    await _get_version_or_404(db, ontology_id, version_id)
    from ontoexplorer.modules.jobs.justification_limits import enforce_justification_limits
    await enforce_justification_limits(db, user)
    from ontoexplorer.modules.jobs.tasks import compute_justification
    task = compute_justification.delay(
        version_id=version_id,
        ontology_id=ontology_id,
        sub=body.sub,
        sup=body.sup,
        max_justifications=body.max_justifications,
        user_id=user.id,
    )
    return {"job_id": task.id, "status": "queued", "sub": body.sub, "sup": body.sup}


@router.get("/{ontology_id}/{version_id}/justification/{job_id}", summary="Retrieve justification result")
async def get_justification_result(
    ontology_id: str,
    version_id: str,
    job_id: str,
    db: AsyncSession = Depends(get_db),
):
    from ontoexplorer.modules.jobs.tracker import get_job
    job = await get_job(db, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job.status in ("pending", "running"):
        return {"job_id": job_id, "status": job.status}
    if job.status == "failed":
        raise HTTPException(500, f"Justification job failed: {job.error}")
    # Job done — result is stored in ELK Redis; retrieve via Celery result backend
    from ontoexplorer.modules.jobs.tasks import celery_app
    result = celery_app.AsyncResult(job_id)
    if result.ready():
        return result.get()
    raise HTTPException(202, "Job complete but result not yet available — retry shortly")


# ── Deprecate ──────────────────────────────────────────────────────────────────

@router.delete("/{ontology_id}/{version_id}",
               summary="Deprecate a version (soft delete), or purge it (hard delete)")
async def deprecate_version(
    ontology_id: str,
    version_id: str,
    purge: bool = Query(
        False,
        description="Hard-delete: permanently remove the version and all its artifacts "
                    "(Postgres rows, Oxigraph graphs, MinIO object, caches). Irreversible. "
                    "Default false = reversible soft deprecate.",
    ),
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    version = await _get_version_or_404(db, ontology_id, version_id)
    from ontoexplorer.modules.auth.permissions import can_edit_ontology_id
    if not await can_edit_ontology_id(db, user, ontology_id):
        raise HTTPException(status_code=403, detail="You are not allowed to modify this version")

    if purge:
        return await _purge_version(db, ontology_id, version)

    if version.status == "deprecated":
        raise HTTPException(status_code=409, detail="Version is already deprecated")

    await db.execute(
        update(OntologyVersion)
        .where(OntologyVersion.id == version_id)
        .values(status="deprecated")
    )
    await db.commit()

    # Invalidate ELK classification cache for this version
    try:
        from ontoexplorer.clients.reasoning import invalidate_cache
        await invalidate_cache(version_id)
    except Exception:
        pass  # Non-fatal — TTL will expire anyway

    # Invalidate search entity index for this version
    try:
        import asyncio
        from ontoexplorer.modules.search.indexer import invalidate_index
        await asyncio.to_thread(invalidate_index, version_id)
    except Exception:
        pass  # Non-fatal

    # Invalidate stats cache for this version
    try:
        from ontoexplorer.modules.search.indexer import _get_redis, _stats_cache_key
        _get_redis().delete(_stats_cache_key(version_id))
    except Exception:
        pass  # Non-fatal

    # Drop entity_index rows for the deprecated version so they don't waste
    # space (the SQL search filter excludes them anyway, but the rows persist).
    try:
        await db.execute(
            text("DELETE FROM entity_index WHERE version_id = :vid"),
            {"vid": version_id},
        )
        await db.commit()
    except Exception:
        pass  # Non-fatal

    # Drop shared cross-process search caches so deprecated results disappear immediately.
    try:
        from ontoexplorer.modules.search.indexer import _get_redis
        _r = _get_redis()
        for _pattern in ("search:result:*", "search:autocomplete:*", "search:term:*"):
            for _k in _r.scan_iter(_pattern, count=500):
                _r.delete(_k)
    except Exception:
        pass

    return {"detail": f"Version {version_id} deprecated"}


async def _purge_version(db: AsyncSession, ontology_id: str, version: OntologyVersion):
    """Hard-delete a single version: queue its artifacts for removal, then drop the
    row (every version-FK table is ondelete=CASCADE). Mirrors delete_ontology's
    purge-before-row-drop ordering and its 503-on-enqueue-failure guard so we never
    orphan Oxigraph graphs / MinIO objects. Disallows deleting the only version.
    """
    version_id = str(version.id)

    all_versions = (await db.execute(
        select(OntologyVersion).where(OntologyVersion.ontology_id == ontology_id)
    )).scalars().all()
    if len(all_versions) <= 1:
        raise HTTPException(
            status_code=409,
            detail="Cannot delete the only version of an ontology. "
                   "Delete the ontology instead.",
        )

    # Queue the per-version artifact purge BEFORE dropping the row (Postgres is only
    # one of five stores). Refuse with 503 rather than orphan if the broker is down —
    # once the row is gone nothing records which graph/object belonged to it.
    from ontoexplorer.modules.jobs.tasks import purge_version_artifacts
    try:
        purge_version_artifacts.delay(ontology_id, version_id, version.minio_key)
    except Exception as exc:
        log.error("purge_dispatch_failed", ontology_id=ontology_id,
                  version_id=version_id, error=str(exc))
        raise HTTPException(
            status_code=503,
            detail="Cannot delete right now: the cleanup queue is unavailable. "
                   "Nothing was removed; try again once it recovers.",
        ) from exc

    # Classification / ELK caches aren't covered by purge_version_artifacts.
    try:
        from ontoexplorer.clients.reasoning import invalidate_cache
        await invalidate_cache(version_id)
    except Exception:
        pass  # Non-fatal — TTL will expire anyway

    # If this was the pinned default, re-point to the real predecessor (nicer than
    # the FK's SET NULL → "automatic"); None if there's no earlier ready version.
    ontology = await _get_ontology_or_404(db, ontology_id)
    if ontology.current_version_id == version_id:
        from ontoexplorer.modules.search.versions import version_predecessor
        pred = version_predecessor(all_versions, version_id)
        ontology.current_version_id = str(pred.id) if pred else None

    # Drop the row — imports/jobs/profiles/diffs/comparisons/term_embeddings/
    # entity_index/hierarchy_edge/inferred_root all cascade.
    await db.delete(version)
    await db.commit()

    try:
        from ontoexplorer.modules.search.versions import invalidate_latest_ready_versions_cache
        invalidate_latest_ready_versions_cache()
    except Exception:
        pass

    return Response(status_code=204)


@router.delete("/{ontology_id}", summary="Delete an ontology and all its versions")
async def delete_ontology(
    ontology_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    ontology = await _get_ontology_or_404(db, ontology_id)
    from ontoexplorer.modules.auth.permissions import can_edit_ontology_id
    if not await can_edit_ontology_id(db, user, ontology_id):
        raise HTTPException(status_code=403, detail="You are not allowed to delete this ontology")

    # Postgres is only one of five stores. Queue the artifacts of every version
    # for removal before dropping the rows that name them — the triples in
    # Oxigraph stay anonymously queryable otherwise, and the object stays in
    # MinIO. Queued rather than done inline because the API opens Oxigraph
    # read-only; worker-heavy holds the sole read-write handle.
    versions = (await db.execute(
        select(OntologyVersion).where(OntologyVersion.ontology_id == ontology_id)
    )).scalars().all()
    from ontoexplorer.modules.jobs.tasks import purge_version_artifacts
    try:
        for v in versions:
            purge_version_artifacts.delay(ontology_id, str(v.id), v.minio_key)
    except Exception as exc:
        # Refuse rather than orphan. Once the rows are gone nothing records which
        # graphs and objects belonged to this ontology, so they would stay in
        # Oxigraph and MinIO — anonymously queryable — with no way to find them.
        log.error("purge_dispatch_failed", ontology_id=ontology_id, error=str(exc))
        raise HTTPException(
            status_code=503,
            detail="Cannot delete right now: the cleanup queue is unavailable. "
                   "Nothing was removed; try again once it recovers.",
        ) from exc

    await db.delete(ontology)
    await db.commit()
    return Response(status_code=204)


# ── Helpers ────────────────────────────────────────────────────────────────────

async def _get_ontology_or_404(db: AsyncSession, ontology_id: str) -> Ontology:
    result = await db.execute(select(Ontology).where(Ontology.id == ontology_id))
    ontology = result.scalar_one_or_none()
    if not ontology:
        raise HTTPException(status_code=404, detail="Ontology not found")
    return ontology


async def _resolve_ontology_or_404(db: AsyncSession, ident: str) -> Ontology:
    """Resolve an ontology by UUID id OR by shortname (the URL slug).

    The SPA links to /ontologies/{shortname} and shortname is unique + NOT NULL,
    so a server-side lookup here resolves every app-generated link regardless of
    how large the catalogue is — the client used to scan its (500-capped) list,
    which broke for any ontology past the cap.
    """
    from sqlalchemy import func as _func, or_ as _or
    result = await db.execute(
        select(Ontology).where(
            _or(Ontology.id == ident, _func.lower(Ontology.shortname) == ident.lower())
        )
        # Prefer an exact id match if both somehow matched (ids are UUIDs, so a
        # slug can't collide with one in practice).
        .order_by((Ontology.id == ident).desc())
    )
    ontology = result.scalars().first()
    if not ontology:
        raise HTTPException(status_code=404, detail="Ontology not found")
    return ontology


async def _get_version_or_404(db: AsyncSession, ontology_id: str, version_id: str) -> OntologyVersion:
    result = await db.execute(
        select(OntologyVersion).where(
            OntologyVersion.id == version_id,
            OntologyVersion.ontology_id == ontology_id,
        )
    )
    version = result.scalar_one_or_none()
    if not version:
        raise HTTPException(status_code=404, detail="Version not found")
    return version


def _owner_public_fields(owner: User | None) -> dict:
    """Public-safe uploader identity for the Info page.

    Never exposes email (the Info/list endpoints are unauthenticated). Returns
    the display name and, if the uploader linked ORCID, their ORCID id so the
    frontend can link to https://orcid.org/<id>. Requires owner.oauth_accounts
    to be eager-loaded.
    """
    if owner is None:
        return {"owner_display_name": None, "owner_orcid": None}
    orcid = None
    for acct in (owner.oauth_accounts or []):
        if acct.provider == "orcid" and acct.provider_user_id and acct.provider_user_id != "None":
            orcid = acct.provider_user_id
            break
    return {"owner_display_name": owner.display_name, "owner_orcid": orcid}


def _ontology_dict(o: Ontology, owner: User | None = None) -> dict:
    _checked = getattr(o, "resolve_checked_at", None)
    return {"id": o.id, "iri": o.iri, "shortname": o.shortname, "title": o.title, "groups": o.groups or [], "auto_sync": o.auto_sync, "current_version_id": o.current_version_id, "created_at": o.created_at.isoformat(), "resolvable": getattr(o, "resolvable", None), "resolve_checked_at": _checked.isoformat() if _checked else None, "update_available": bool(getattr(o, "update_available", False)), "update_detail": getattr(o, "update_detail", None), **_owner_public_fields(owner)}


def _version_dict(v: OntologyVersion) -> dict:
    return {
        "id": v.id,
        "ontology_id": v.ontology_id,
        "version_iri": v.version_iri,
        "format": v.format,
        "status": v.status,
        "sha256": v.sha256,
        "triple_count": v.triple_count,
        "download_url": f"/api/v1/ontologies/{v.ontology_id}/{v.id}/download",
        "created_at": v.created_at.isoformat(),
        "license": v.license,
        "license_raw": v.license_raw,
        "license_compliant": v.license_compliant,
        "declared_license": v.declared_license,
        "reasoner": v.reasoner,
        # Input repairs the reasoner applied so horned-owl could parse this
        # version (e.g. {"injected_class_declarations": 13}). {} = nothing to
        # repair; null = not yet reasoned on a build that records repairs.
        "reason_repairs": v.reason_repairs,
    }


def _negotiate_response(request: Request, data: dict, subject_iri: str | None = None) -> Response:
    accept = request.headers.get("accept", "application/json")
    if "text/turtle" in accept or "application/rdf+xml" in accept:
        import rdflib
        from rdflib import Literal, URIRef
        from rdflib.namespace import DCTERMS
        g = rdflib.Graph()
        subj = URIRef(subject_iri or data.get("iri", "urn:unknown"))
        for k, v in data.items():
            # can_edit is a per-viewer UI flag, not ontology metadata — keep it out of RDF.
            if v is not None and k != "can_edit":
                g.add((subj, DCTERMS[k], Literal(str(v))))
        fmt = "turtle" if "text/turtle" in accept else "xml"
        ct = "text/turtle" if fmt == "turtle" else "application/rdf+xml"
        return Response(content=g.serialize(format=fmt), media_type=ct)
    return JSONResponse(data)
