"""
Ingestion pipeline — orchestrates all 10 steps for a submitted ontology.

Steps:
  0. Resolve source (IRI / URL / bytes)
  1. Detect format
  2. Parse to rdflib Graph
  3. Resolve owl:imports closure (cache in MinIO)
  4. Deduplicate (SHA-256 content hash)
  5. Store artifact in MinIO
  6. Load asserted triples into Oxigraph
  7. (Phase 3) Extract FAIR metadata → metadata store
  8. Queue reasoning job (stub)
  9. Queue search indexing (stub)
  10. Deliver webhooks (stub)
"""

from __future__ import annotations

import asyncio
import io
import re
import time
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field

import pyoxigraph
import rdflib
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ontoexplorer.config import get_settings

from ontoexplorer.clients.oxigraph import bulk_load_bytes, load_graph
from ontoexplorer.models.db import Ontology, OntologyImport, OntologyVersion
from ontoexplorer.modules.metadata.dcat import build_dcat_record
from ontoexplorer.modules.metadata.prov import build_ingestion_activity
from ontoexplorer.modules.metadata.metadata_writer import write_version_metadata
from ontoexplorer.modules.metadata.void import compute_void_stats_sparql
from ontoexplorer.modules.ingestion.deduplicator import compute_sha256_bytes
from ontoexplorer.modules.ingestion.format_detect import OntologyFormat, detect_format
from ontoexplorer.modules.ingestion.horned_convert import (
    CONVERTIBLE,
    HornedConvertError,
    to_turtle,
)
from ontoexplorer.modules.ingestion.import_resolver import resolve_imports, resolve_imports_sparql
from ontoexplorer.modules.ingestion.parser import parse_ontology
from ontoexplorer.modules.ingestion.source_resolver import (
    ResolvedSource,
    resolve_bytes,
    resolve_iri,
    resolve_url,
)
from ontoexplorer.modules.storage.minio_client import store_ontology
from ontoexplorer.logging_config import get_logger
from ontoexplorer import metrics

# Formats that Oxigraph can bulk-load natively — no rdflib parse needed.
# OWL/XML (.owl) is almost always RDF/XML serialization, accepted as application/rdf+xml.
_DIRECT_MIME: dict[OntologyFormat, str] = {
    OntologyFormat.OWL_XML:   "application/rdf+xml",
    OntologyFormat.RDF_XML:   "application/rdf+xml",
    OntologyFormat.TURTLE:    "text/turtle",
    OntologyFormat.N_TRIPLES: "application/n-triples",
    OntologyFormat.N_QUADS:   "application/n-quads",
    OntologyFormat.JSON_LD:   "application/ld+json",
    OntologyFormat.TRIG:      "application/trig",
}

log = get_logger(__name__)


@dataclass
class IngestionRequest:
    """One of iri, url, or raw_bytes must be provided."""
    iri: str | None = None
    url: str | None = None
    raw_bytes: bytes | None = None
    filename: str | None = None
    content_type: str | None = None
    # Explicit serialisation, bypassing detection. None => auto-detect.
    format: OntologyFormat | None = None
    owner_id: str | None = None
    groups: list[str] = None  # type: ignore[assignment]
    reasoner: str = "rustdl"
    reasoner_profile_id: str | None = None
    # Contributor-asserted license overlay supplied at submit time by an automated
    # ingest (#364 Phase 3): the API counterpart of the dashboard fix panel's
    # declared_license. Stored on the version so the gate's effective_license() can
    # fill a content-license ABSENCE — it never overrides a license the content
    # declares (anti-laundering), exactly like the UI path. Attributed to owner_id.
    declared_license: str | None = None
    # Provenance: peer MOD-API catalogue this ingest was harvested from (None otherwise).
    source_catalogue: str | None = None
    # Source catalogue's stable per-artefact acronym (e.g. AgroPortal CO_320 / HVDC),
    # used as a high-priority shortname source for harvested ontologies whose content
    # declares no self-IRI. None for non-harvested ingests. Never a secret.
    source_acronym: str | None = None

    def __post_init__(self):
        if self.groups is None:
            self.groups = []


@dataclass
class IngestionResult:
    ontology_id: str
    version_id: str
    sha256: str
    format: OntologyFormat
    triple_count: int
    is_duplicate: bool
    import_results: dict = field(default_factory=dict)  # iri → ResolvedImport
    warnings: list[str] = field(default_factory=list)


async def run_ingestion(db: AsyncSession, request: IngestionRequest) -> IngestionResult:
    """Run the full ingestion pipeline. Returns IngestionResult."""
    _t0 = time.monotonic()

    # ── Step 0: Resolve source ────────────────────────────────────────────────
    source: ResolvedSource
    if request.iri:
        log.info("resolving_iri", iri=request.iri)
        source = resolve_iri(request.iri)
    elif request.url:
        log.info("resolving_url", url=request.url)
        source = resolve_url(request.url)
    elif request.raw_bytes is not None:
        source = resolve_bytes(request.raw_bytes, request.content_type)
    else:
        raise ValueError("IngestionRequest must specify iri, url, or raw_bytes")

    # ── Step 1: Determine format ──────────────────────────────────────────────
    if request.format is not None:
        fmt = request.format
        log.info("format_specified", format=fmt.value)
    else:
        fmt = detect_format(
            source.data,
            filename=request.filename,
            content_type=source.content_type or request.content_type,
        )
        log.info("format_detected", format=fmt.value)

    # ── Step 4: Deduplicate (fast hash on raw bytes) ───────────────────────────
    sha256 = compute_sha256_bytes(source.data)
    existing = await db.execute(select(OntologyVersion).where(OntologyVersion.sha256 == sha256))
    existing_version = existing.scalar_one_or_none()
    if existing_version:
        log.info("duplicate_detected", sha256=sha256, existing_version_id=existing_version.id)
        metrics.ontologies_ingested_total.labels(format=fmt.value, duplicate="true").inc()
        # A byte-identical re-ingest creates no new version, so the post-commit
        # supersede below never runs — a *static* pile of held drafts of this
        # release (the content stopped changing while the quality gate kept
        # holding it, so every re-push is now a dup) would never collapse.
        # Collapse it here too: keep the matched version, drop any OTHER still-
        # held draft of the same version_iri. Best-effort; a cleanup hiccup must
        # never fail the (successful) dedup.
        try:
            await _supersede_stale_held_versions(
                db, existing_version.ontology_id, existing_version.version_iri,
                str(existing_version.id),
            )
        except Exception:
            log.warning("supersede_on_duplicate_failed", exc_info=True)
        return IngestionResult(
            ontology_id=existing_version.ontology_id,
            version_id=existing_version.id,
            sha256=sha256,
            format=fmt,
            triple_count=existing_version.triple_count or 0,
            is_duplicate=True,
        )

    # ── Step 5: Store artifact in MinIO ───────────────────────────────────────
    # Determine provisional ontology IRI before creating the DB record.
    # Identity from the MAIN document, parsed in-memory BEFORE the import closure is
    # loaded — the authoritative owl:Ontology subject. Keep it (fast_iri) to use as
    # the identity below; the post-closure SPARQL must not override it (#318).
    fast_iri = _extract_ontology_iri_fast(source.data, fmt)
    provisional_iri = (
        fast_iri
        or request.iri
        or request.url
        or f"urn:uuid:{uuid.uuid4()}"
    )
    ontology_id, ontology_created = await _ensure_ontology(db, provisional_iri, request)
    version_id = str(uuid.uuid4())
    minio_key = store_ontology(ontology_id, version_id, sha256, fmt.value, source.data)

    # ── Step 2+6: Load into Oxigraph (streaming, horned-convert, or rdflib) ────
    if fmt in CONVERTIBLE:
        # Manchester/OBO/OWL-Functional: no RDF parser in the stack reads these,
        # so convert to Turtle with horned-convert and stream that into Oxigraph
        # via the normal fast path (Turtle so relative IRIs resolve against the
        # loader's base_iri). OBO is also parseable by rdflib (lower fidelity),
        # so fall back to it if conversion fails; the others have no fallback.
        try:
            ttl_bytes = to_turtle(source.data, fmt)
            triple_count = bulk_load_bytes(
                ontology_id, version_id, ttl_bytes, "text/turtle")
            log.info("horned_converted", fmt=fmt.value, triples=triple_count)
            graph = None
        except HornedConvertError as exc:
            if fmt != OntologyFormat.OBO:
                raise
            log.warning("horned_convert_failed_fallback_rdflib",
                        fmt=fmt.value, error=str(exc))
            graph = parse_ontology(source.data, fmt)
            log.info("parsed_triples", count=len(graph))
            triple_count = load_graph(ontology_id, version_id, graph)
    elif fmt in _DIRECT_MIME:
        # Fast path: stream bytes directly into Oxigraph, skip rdflib parse entirely
        mime = _DIRECT_MIME[fmt]
        triple_count = bulk_load_bytes(ontology_id, version_id, source.data, mime)
        log.info("bulk_loaded_bytes", fmt=fmt.value, mime=mime, triples=triple_count)
        graph = None
    else:
        # Slow path: rdflib parse for any remaining non-direct, non-convertible format.
        graph = parse_ontology(source.data, fmt)
        log.info("parsed_triples", count=len(graph))
        triple_count = load_graph(ontology_id, version_id, graph)

    # ── Strip copied-in (bled) title/description from the host subject ────────────
    # A host authored by copying a template (SIO/SKOS/BFO/…) keeps the template's
    # dcterms:title/description on its own ontology node, alongside the template's own
    # declaration — both in the SOURCE file (the twin to detect it by). This MUST run
    # BEFORE the import closure is loaded: an import never writes to the host subject
    # (append loads imports under their own subjects), it only adds false twins —
    # e.g. an ontology that vendors modules sharing its own title would otherwise have
    # its real title wrongly stripped (#318 follow-up). Keyed on fast_iri (the main
    # document's own owl:Ontology). Best-effort.
    from ontoexplorer.modules.ingestion.annotation_cleanup import strip_bled_annotations
    await asyncio.to_thread(strip_bled_annotations, ontology_id, version_id, fast_iri)

    # ── Step 3: Resolve owl:imports and load into Oxigraph ───────────────────
    if graph is not None:
        import_results = resolve_imports(graph)
    else:
        import_results = resolve_imports_sparql(ontology_id, version_id)
    warnings = [f"Failed to fetch import: {iri}" for iri, r in import_results.items() if not r.key]

    # Load each resolved import's triples into the same named graph so the indexer
    # and reasoner see the full import closure, not just the main ontology's axioms.
    from ontoexplorer.clients.oxigraph import append_bytes_to_graph
    for imp_iri, imp in import_results.items():
        if imp.data:
            try:
                append_bytes_to_graph(ontology_id, version_id, imp.data, imp.ext)
                log.info("loaded_import_triples", iri=imp_iri, ext=imp.ext)
            except Exception as exc:
                log.warning("failed_to_load_import_triples", iri=imp_iri, error=str(exc))
                warnings.append(f"Could not load import triples: {imp_iri}")

    # ── Guard: refuse lossy OWL/XML-structural-flatten ingests (#311) ──────────
    # Some sources serve an ontology's OWL/XML structural syntax flattened into RDF
    # (blank nodes typed owl:Declaration/owl:IRI/owl:AbbreviatedIRI, zero IRI-typed
    # subjects). Its entity IRIs/labels aren't present as RDF, so it would index to
    # zero terms and reach "ready" silently invisible — and no converter can recover
    # the names. Refuse it with guidance, after purging the artifacts already written
    # (MinIO object + Oxigraph graph). The provisional Ontology row is only flushed,
    # not committed, so it rolls back with the session on raise. Runs here — after the
    # import closure loads, before any DB-committing refine step — so the reject is
    # the OntologyAccessDenied post-load pattern with nothing committed to undo.
    from ontoexplorer.clients.oxigraph import graph_iri as _lossy_graph_iri
    from ontoexplorer.modules.ingestion.lossy_owlxml import (
        LossyOwlXmlIngest,
        lossy_owlxml_report,
    )

    _lossy = lossy_owlxml_report(_lossy_graph_iri(ontology_id, version_id))
    if _lossy is not None:
        from ontoexplorer.modules.jobs.tasks import purge_version_artifacts
        purge_version_artifacts.delay(ontology_id, version_id, minio_key)
        log.warning(
            "ingest_rejected_lossy_owlxml",
            ontology_id=ontology_id,
            version_id=version_id,
            structural_count=_lossy["structural_count"],
            entity_count=_lossy["entity_count"],
            source_url=source.final_url or request.url or request.iri,
        )
        raise LossyOwlXmlIngest(_lossy["message"])

    # ── Guard: refuse an empty parse (0 triples) ───────────────────────────────
    # A source that parses to zero triples is a failed fetch, not an ontology — an
    # HTML landing page, an empty SPARQL `describe`, a dead mirror. `triple_count`
    # is the main document's size; an empty main document declares no owl:imports
    # (those are triples too), so the import closure is necessarily empty as well
    # and this count is a complete signal — no extra graph scan needed. Reject here
    # like the lossy guard — purge the MinIO object + Oxigraph graph already
    # written, then raise terminally — so no empty draft is ever persisted (the
    # provisional Ontology row is only flushed, so it rolls back on raise).
    if triple_count == 0:
        from ontoexplorer.modules.jobs.tasks import purge_version_artifacts
        purge_version_artifacts.delay(ontology_id, version_id, minio_key)
        log.warning(
            "ingest_rejected_empty",
            ontology_id=ontology_id,
            version_id=version_id,
            source_url=source.final_url or request.url or request.iri,
        )
        raise EmptyIngest(
            "The source parsed to zero RDF triples — it is empty or not an "
            "ontology (an HTML landing page, an empty SPARQL result, or a dead "
            "mirror). Check that the source URL serves RDF."
        )

    # ── Refine ontology IRI from loaded triples (safety net) ──────────────────
    # _extract_ontology_iri_fast already runs an in-memory parse before any DB
    # writes, so this normally agrees with provisional_iri. The SPARQL re-check
    # runs against the persisted store (which now also contains import closure
    # triples) and catches the rare case where the eager parse missed.
    from ontoexplorer.modules.ingestion.shortname import (
        identity_instability_reason,
        select_identity_iri,
    )

    # The owl:Ontology *subject* — used for metadata/version extraction below.
    # Prefer the main document's own owl:Ontology (fast_iri, parsed before imports);
    # the SPARQL re-check runs against the merged closure and is ONLY a fallback for
    # when the eager parse missed. Querying the closure for any owl:Ontology (LIMIT 1)
    # could otherwise pick an IMPORTED ontology's IRI and reconcile this version onto
    # a different ontology (#318: enanomapper re-ingest attached to fabio). The
    # fallback excludes import targets and prefers the submitted IRI.
    subject_iri = fast_iri or _extract_ontology_iri_sparql(
        ontology_id, version_id, prefer=request.iri or request.url
    )
    # Prefer the declared canonical namespace (vann:preferredNamespaceUri) as the
    # IDENTITY key when the subject lives within it — stable across versions, the
    # conneg base (#250 Layer 2). Falls back to the subject.
    preferred_ns = _extract_preferred_namespace_uri(ontology_id, version_id)
    identity_iri = select_identity_iri(subject_iri, preferred_ns) or provisional_iri

    # Instrument the Layer-3 candidate set: Layer 2 produced no clean namespace and
    # the identity still looks version/file-specific. Counts how often an active conneg
    # resolver (#250 Layer 3) would be needed, so we can decide to build it with data.
    if identity_iri != preferred_ns:
        _reason = identity_instability_reason(identity_iri)
        if _reason:
            metrics.ontology_identity_unstable_total.labels(reason=_reason).inc()
            log.info(
                "ontology_identity_unstable",
                ontology_id=ontology_id,
                identity_iri=identity_iri,
                subject_iri=subject_iri,
                had_preferred_ns=bool(preferred_ns),
                reason=_reason,
                source_url=source.final_url or request.url or request.iri,
            )

    if identity_iri and identity_iri != provisional_iri:
        try:
            reconciled_id = await _reconcile_ontology_iri(
                db, bogus_ontology_id=ontology_id, canonical_iri=identity_iri,
                version_id=version_id, request=request,
            )
        except OntologyAccessDenied:
            # Post-load reject: the DB rows (provisional ontology; the version
            # isn't added yet) roll back with the transaction, but the MinIO
            # object + Oxigraph graph are already written — purge them.
            from ontoexplorer.modules.jobs.tasks import purge_version_artifacts
            purge_version_artifacts.delay(ontology_id, version_id, minio_key)
            raise
        # Merged into a pre-existing row → not a fresh ontology; don't rename it.
        if reconciled_id != ontology_id:
            ontology_created = False
        ontology_id = reconciled_id

    # ── Refine the shortname + title from the ontology's own metadata (#249) ──────
    # Only for freshly-created ontologies, so an established (possibly linked)
    # shortname is never changed by a re-ingest. Best-effort. Uses the subject IRI
    # (the owl:Ontology node that carries title/prefix), not the identity key.
    if ontology_created:
        await _refine_ontology_naming(
            db, ontology_id, subject_iri or provisional_iri, version_id,
            acronym=request.source_acronym,
        )

    # ── Persist version record ────────────────────────────────────────────────
    # Metadata + version-IRI extraction key off the owl:Ontology subject; only the
    # catalogue identity (ontologies.iri, dedup) uses the preferred namespace.
    canonical_iri = subject_iri
    effective_iri = subject_iri or provisional_iri
    version_iri = (
        _extract_version_iri(graph, ontology_iri=effective_iri) if graph is not None
        else _extract_version_iri_sparql(ontology_id, version_id, ontology_iri=effective_iri)
    )
    version = OntologyVersion(
        id=version_id,
        ontology_id=ontology_id,
        version_iri=version_iri,
        minio_key=minio_key,
        sha256=sha256,
        format=fmt.value,
        status="ingested",
        triple_count=triple_count,
        source_url=source.final_url or request.url or request.iri,
        source_catalogue=request.source_catalogue,
        reasoner=request.reasoner,
        reasoner_profile_id=request.reasoner_profile_id,
        # Automation-supplied license overlay (#364 Phase 3). Set only when the
        # submitter asserted one; the gate's effective_license() uses it to fill a
        # content-license ABSENCE. Attributed to the submitting account + ingest time.
        declared_license=request.declared_license,
        declared_by=request.owner_id if request.declared_license else None,
        declared_at=datetime.now(timezone.utc) if request.declared_license else None,
    )
    db.add(version)

    for imp_iri, imp in import_results.items():
        db.add(OntologyImport(
            version_id=version_id,
            import_iri=imp_iri,
            resolved_minio_key=imp.key or None,
        ))

    await db.commit()

    # ── Supersede any still-held draft of this exact version_iri ──────────────
    # A re-ingest (update polling / the inbound webhook) of an ontology whose prior
    # version of this version_iri was never published (status needs_review) would
    # otherwise STACK a second held version with the same label; they pile up on every
    # push. Replace instead: drop the prior held draft(s) of this version_iri now that
    # fresher content for the same release has landed. Best-effort; never fails ingest.
    await _supersede_stale_held_versions(db, ontology_id, version_iri, version_id)

    # ── Step 7: Extract FAIR metadata → metadata store ────────────────────────────────
    ontology_iri = canonical_iri or provisional_iri
    await _write_fair_metadata(
        ontology_id=ontology_id,
        version_id=version_id,
        ontology_iri=ontology_iri,
        version=version,
        source=source,
        triple_count=triple_count,
    )

    # ── Step 8: Queue reasoning job ───────────────────────────────────────────
    from ontoexplorer.modules.jobs.tasks import reason_ontology
    reason_ontology.delay(version_id)

    # ── Step 9: Queue profile detection (chains to indexing on completion) ────
    from ontoexplorer.modules.jobs.tasks import detect_profile, detect_meta_profile
    detect_profile.delay(version_id, ontology_id=ontology_id)
    detect_meta_profile.delay(version_id, ontology_id=ontology_id)

    # ── Step 10: Queue diff computation against the version-aware predecessor ──
    # The previous *release* (highest version_iri below this one), NOT the
    # created_at-previous — else a stale snapshot ingested after a newer release
    # becomes the baseline, making the diff a huge, slow, wrong delta that blows
    # past compute_diff's time limit. See modules.search.versions.version_predecessor.
    from ontoexplorer.modules.search.versions import version_predecessor
    all_versions = (await db.execute(
        select(OntologyVersion).where(OntologyVersion.ontology_id == ontology_id)
    )).scalars().all()
    prev_version = version_predecessor(all_versions, version_id)
    if prev_version:
        from ontoexplorer.modules.jobs.tasks import compute_diff as _compute_diff_task
        _compute_diff_task.delay(str(prev_version.id), version_id, ontology_id)

    elapsed = time.monotonic() - _t0
    metrics.ontologies_ingested_total.labels(format=fmt.value, duplicate="false").inc()
    metrics.ingestion_duration_seconds.labels(format=fmt.value).observe(elapsed)
    metrics.ingestion_triples.observe(triple_count)
    log.info("ingestion_complete", ontology_id=ontology_id, version_id=version_id,
             triple_count=triple_count, duration_s=round(elapsed, 2))

    return IngestionResult(
        ontology_id=ontology_id,
        version_id=version_id,
        sha256=sha256,
        format=fmt,
        triple_count=triple_count,
        is_duplicate=False,
        import_results=import_results,
        warnings=warnings,
    )


async def _supersede_stale_held_versions(
    db: AsyncSession, ontology_id: str, version_iri: str | None, keep_version_id: str,
) -> list[str]:
    """Hard-delete any still-held (``needs_review``) version that shares ``version_iri``
    with the version just ingested, so a re-ingest REPLACES a never-published draft of
    that release instead of stacking a duplicate. Without this, repeated pushes (via
    update polling or the inbound GitHub webhook) to an ontology that keeps failing the
    quality gate (e.g. no title) accumulate multiple held versions with the identical
    version label, which the owner can't tell apart.

    Scope is deliberately narrow and safe:
    - **only** ``needs_review`` drafts — never a published ``ready`` version (those are
      protected, as elsewhere), and never an in-flight ``ingested`` one (a concurrent run);
    - **no-op** when the new version has no ``version_iri`` (can't identify a release —
      matching NULLs would sweep unrelated drafts);
    - **best-effort** — a cleanup hiccup must never fail the ingest, and if the artifact
      purge can't be queued the row is left in place rather than orphaning its graph/object.

    Mirrors ``_purge_version``'s ordering (queue artifact purge before dropping the row).
    Returns the superseded version ids. The pinned-default FK is ``ondelete=SET NULL``, so
    deleting a (would-be-odd) pinned draft clears the pin automatically.
    """
    if not version_iri:
        return []
    stale = (await db.execute(
        select(OntologyVersion).where(
            OntologyVersion.ontology_id == ontology_id,
            OntologyVersion.version_iri == version_iri,
            OntologyVersion.status == "needs_review",
            OntologyVersion.id != keep_version_id,
        )
    )).scalars().all()
    if not stale:
        return []

    from ontoexplorer.modules.jobs.tasks import purge_version_artifacts
    superseded: list[str] = []
    for old in stale:
        old_id = str(old.id)
        try:
            purge_version_artifacts.delay(ontology_id, old_id, old.minio_key)
        except Exception as exc:  # broker down — don't orphan artifacts
            log.warning("supersede_purge_dispatch_failed", version_id=old_id, error=str(exc))
            continue
        try:
            from ontoexplorer.clients.reasoning import invalidate_cache
            await invalidate_cache(old_id)
        except Exception:
            pass  # non-fatal; the classification cache TTLs out
        await db.delete(old)
        superseded.append(old_id)

    if superseded:
        await db.commit()
        try:
            from ontoexplorer.modules.search.versions import invalidate_latest_ready_versions_cache
            invalidate_latest_ready_versions_cache()
        except Exception:
            pass
        log.info("superseded_held_versions", ontology_id=ontology_id,
                 version_iri=version_iri, superseded=superseded, kept=keep_version_id)
    return superseded


class EmptyIngest(Exception):
    """The fetched source parsed to zero RDF triples (main document + import
    closure). It is not an ontology — a landing page, an empty SPARQL result, a
    dead mirror — so it is rejected rather than persisted. Terminal: a retry
    re-fetches the same empty content, so callers treat it like
    :class:`OntologyAccessDenied` (fail, don't retry). Without this the quality
    gate would hold the empty draft at ``needs_review`` (below the triple floor),
    and because such re-fetches usually carry no ``version_iri`` the supersede
    path can't replace them — they stack as un-cleanable drafts that update
    polling keeps recreating.
    """


class OntologyAccessDenied(Exception):
    """An upload resolved to an existing ontology the uploader may not edit.

    Ingest identifies the target ontology purely from the IRI declared inside the
    uploaded content, so without a check any authorized uploader could inject a
    version into — and overwrite the displayed content of — another account's
    ontology. This is raised (not merged) when the uploader is not the owner, an
    admin, or an approved maintainer of the matched ontology. Carries the matched
    ontology's id + IRI so the caller can file a maintainer request and surface a
    clear message. Terminal — never retried.
    """

    def __init__(self, ontology_id: str, iri: str):
        self.ontology_id = ontology_id
        self.iri = iri
        super().__init__(f"IRI already registered to another account: {iri}")


async def _assert_can_attach(
    db: AsyncSession, existing: "Ontology", request: IngestionRequest
) -> None:
    """Guard against version-injection into another user's ontology.

    When an upload resolves to an *existing* ontology, the uploader may attach a
    version only if they can edit it (admin / owner / approved maintainer).
    System/backfill ingests carry no owner_id and are trusted, so they skip the
    check. Raises OntologyAccessDenied otherwise.
    """
    if not request.owner_id:
        return
    from ontoexplorer.models.db import User
    from ontoexplorer.modules.auth.permissions import can_edit_ontology
    user = (await db.execute(
        select(User).where(User.id == request.owner_id)
    )).scalar_one_or_none()
    if await can_edit_ontology(db, user, existing):
        return
    raise OntologyAccessDenied(existing.id, existing.iri)


async def _ensure_ontology(
    db: AsyncSession, ontology_iri: str, request: IngestionRequest
) -> tuple[str, bool]:
    """Get or create the Ontology record for the given IRI.

    Returns ``(ontology_id, created)``. For freshly-created rows, derive a unique
    shortname from the catalogue acronym (harvested ontologies) or the IRI tail, so
    the ontology has a canonical user-facing identifier from the moment it lands
    (refined from metadata post-load — see #249).

    Raises OntologyAccessDenied when the IRI matches an existing ontology the
    uploader may not edit (version-injection guard).
    """
    from ontoexplorer.modules.ingestion.shortname import (
        derive_shortname,
        find_ontology_by_canonical_iri,
        unique_shortname,
    )

    # Match on canonical identity, not the exact string, so a file-at-namespace-root
    # or trailing-`#` variant lands on the existing row instead of a new one (#250).
    existing = await find_ontology_by_canonical_iri(db, ontology_iri)
    if existing:
        await _assert_can_attach(db, existing, request)
        return existing.id, False

    # Prefer the catalogue acronym (stable, unique) over the IRI tail when the
    # content has no usable self-IRI; derive_shortname falls back to the IRI tail
    # when acronym is None, so non-harvested ingests are unchanged.
    candidate = derive_shortname(ontology_iri, acronym=request.source_acronym)
    shortname = await unique_shortname(db, candidate) if candidate else None
    ontology = Ontology(
        id=str(uuid.uuid4()),
        iri=ontology_iri,
        shortname=shortname,
        owner_id=request.owner_id,
        groups=request.groups,
    )
    db.add(ontology)
    await db.flush()
    return ontology.id, True


async def _refine_ontology_naming(
    db: AsyncSession,
    ontology_id: str,
    ontology_iri: str,
    version_id: str,
    acronym: str | None = None,
) -> None:
    """Upgrade a freshly-created ontology's shortname + title from its own metadata.

    The pre-load shortname is derived from the IRI tail, which collides badly for
    generic tails (`/v1`, `/vocab`). Once the content is loaded we can prefer the
    vocabulary's declared `vann:preferredNamespacePrefix`, then the source
    catalogue's `acronym` (for harvested ontologies), then its title (#249).
    Best-effort: any failure leaves the IRI-derived name in place.
    """
    from ontoexplorer.modules.ingestion.shortname import (
        derive_shortname,
        infer_shortname_from_iri,
        unique_shortname,
    )
    from ontoexplorer.modules.metadata.dcat import extract_ontology_annotations

    try:
        ann = await asyncio.to_thread(
            extract_ontology_annotations, ontology_id, version_id, ontology_iri
        )
        title = ann.get("title")
        desired = derive_shortname(
            ontology_iri, prefix=ann.get("preferred_prefix"), acronym=acronym, title=title
        )
        row = (await db.execute(
            select(Ontology).where(Ontology.id == ontology_id)
        )).scalar_one_or_none()
        if row is None:
            return
        values: dict = {}
        # Replace the IRI-derived name only when metadata yields something better
        # (i.e. `desired` came from the prefix/title, not the IRI fallback).
        iri_default = infer_shortname_from_iri(ontology_iri)
        if desired and desired != iri_default and desired != row.shortname:
            values["shortname"] = await unique_shortname(
                db, desired, exclude_id=ontology_id
            )
        if title and not row.title:
            values["title"] = title
        elif not title and not row.title:
            # No embedded dcterms:title (common for harvested GitHub ontologies):
            # derive a displayable title so the quality gate's "no title" check does
            # not hold the version. Prefer the refined shortname, else the IRI tail.
            derived = values.get("shortname") or row.shortname or infer_shortname_from_iri(ontology_iri)
            if derived:
                values["title"] = derived
        if values:
            await db.execute(
                update(Ontology).where(Ontology.id == ontology_id).values(**values)
            )
            log.info("ontology_naming_refined", ontology_id=ontology_id, **values)
    except Exception as exc:  # naming is a nicety, never fail ingest for it
        log.warning("ontology_naming_refine_failed", ontology_id=ontology_id, error=str(exc))


async def _reconcile_ontology_iri(
    db: AsyncSession,
    bogus_ontology_id: str,
    canonical_iri: str,
    version_id: str,
    request: IngestionRequest,
) -> str:
    """Reconcile a post-load canonical IRI against the provisional Ontology row.

    Three outcomes:
      1. No row with `canonical_iri` exists → update the provisional row's IRI in place.
      2. Some other row already has `canonical_iri` → MERGE: move the just-loaded
         named graph in Oxigraph to the canonical row's id, reassign this version,
         drop the orphan row. Returns the canonical row's id.
      3. The canonical row IS this row → no-op.

    Replaces the previous handler that silently kept the wrong IRI on conflict.
    """
    from ontoexplorer.modules.ingestion.shortname import find_ontology_by_canonical_iri

    # Canonical-identity match (not exact string): a version that declares a
    # file-at-namespace-root or trailing-`#` IRI merges into the clean row (#250).
    existing = await find_ontology_by_canonical_iri(
        db, canonical_iri, exclude_id=bogus_ontology_id
    )

    if existing is None:
        # IRI changes → re-derive shortname from canonical IRI, BUT only when
        # the current shortname still matches what we'd have inferred from the
        # provisional IRI. That preserves any manual user override.
        from ontoexplorer.modules.ingestion.shortname import (
            infer_shortname_from_iri,
            unique_shortname,
        )

        provisional = (await db.execute(
            select(Ontology).where(Ontology.id == bogus_ontology_id)
        )).scalar_one_or_none()
        new_shortname = provisional.shortname if provisional else None
        if provisional and provisional.shortname == infer_shortname_from_iri(provisional.iri):
            candidate = infer_shortname_from_iri(canonical_iri)
            if candidate:
                new_shortname = await unique_shortname(
                    db, candidate, exclude_id=bogus_ontology_id,
                )

        await db.execute(
            update(Ontology)
            .where(Ontology.id == bogus_ontology_id)
            .values(iri=canonical_iri, shortname=new_shortname)
        )
        log.info(
            "ontology_iri_updated",
            ontology_id=bogus_ontology_id,
            canonical_iri=canonical_iri,
            shortname=new_shortname,
        )
        return bogus_ontology_id

    if existing.id == bogus_ontology_id:
        return bogus_ontology_id

    # Merging into a DIFFERENT, pre-existing ontology — the post-load collision
    # point. Same version-injection guard as _ensure_ontology: only owners /
    # admins / approved maintainers may attach here.
    await _assert_can_attach(db, existing, request)

    await _move_named_graph(bogus_ontology_id, existing.id, version_id)

    # Drop the bogus row only if no other versions point to it (the current
    # version hasn't been added to the session yet, so a brand-new bogus row
    # from this ingestion will have zero versions and is safe to delete).
    other_version = (await db.execute(
        select(OntologyVersion.id)
        .where(OntologyVersion.ontology_id == bogus_ontology_id)
        .limit(1)
    )).scalar_one_or_none()
    if other_version is None:
        await db.execute(delete(Ontology).where(Ontology.id == bogus_ontology_id))

    log.info(
        "ontology_iri_conflict_merged",
        from_id=bogus_ontology_id,
        into_id=existing.id,
        canonical_iri=canonical_iri,
        orphan_deleted=other_version is None,
    )
    return existing.id


async def _move_named_graph(old_ontology_id: str, new_ontology_id: str, version_id: str) -> None:
    """Copy quads from the old named graph to the new one and drop the old."""
    from ontoexplorer.clients.oxigraph import _http_write_endpoint, get_store, graph_iri

    old_iri = graph_iri(old_ontology_id, version_id)
    new_iri = graph_iri(new_ontology_id, version_id)

    ep = _http_write_endpoint()
    if ep:
        # Server owns the volume: rename the graph server-side in one update.
        import httpx
        update = (
            f"INSERT {{ GRAPH <{new_iri}> {{ ?s ?p ?o }} }} "
            f"WHERE {{ GRAPH <{old_iri}> {{ ?s ?p ?o }} }}; "
            f"DROP SILENT GRAPH <{old_iri}>"
        )

        def _do_move_http() -> None:
            with httpx.Client(timeout=120.0, trust_env=False) as client:
                r = client.post(
                    f"{ep.rstrip('/')}/update",
                    content=update.encode(),
                    headers={"Content-Type": "application/sparql-update"},
                )
                r.raise_for_status()

        await asyncio.to_thread(_do_move_http)
        return

    def _do_move() -> None:
        store = get_store()
        old_named = pyoxigraph.NamedNode(old_iri)
        new_named = pyoxigraph.NamedNode(new_iri)
        store.add_graph(new_named)
        for q in store.quads_for_pattern(None, None, None, old_named):
            store.add(pyoxigraph.Quad(q.subject, q.predicate, q.object, new_named))
        store.remove_graph(old_named)

    await asyncio.to_thread(_do_move)


async def _write_fair_metadata(
    *,
    ontology_id: str,
    version_id: str,
    ontology_iri: str,
    version: OntologyVersion,
    source: ResolvedSource,
    triple_count: int,
) -> None:
    """Compute VoID stats via SPARQL, build DCAT + PROV-O graphs, write to the metadata store."""
    # dcat:downloadURL is the app's own download route, not a presigned MinIO
    # URL. Presigned URLs expire in an hour, so a catalogue record built from one
    # advertises a dead link for the rest of its life -- and reaching the object
    # store to mint it put a network call on the metadata path, which is what
    # silently emptied this store for months. The app route never expires, is
    # publicly resolvable, is already what the REST API advertises, and is the
    # chokepoint download statistics are counted at.
    try:
        settings = get_settings()
        download_url = (
            f"{str(settings.app_url).rstrip('/')}"
            f"/api/v1/ontologies/{ontology_id}/{version_id}/download"
        )
        void_stats = compute_void_stats_sparql(ontology_id, version_id)

        # Surface the ontology's own declared title/description/license/creator
        # from the content store into the catalogue record.
        from ontoexplorer.modules.metadata.dcat import extract_ontology_annotations
        ann = extract_ontology_annotations(ontology_id, version_id, ontology_iri)
        _lic = ann["license"]

        dcat_graph = build_dcat_record(
            ontology_id=ontology_id,
            version_id=version_id,
            ontology_iri=ontology_iri,
            version_iri=version.version_iri,
            minio_download_url=download_url,
            format_ext=version.format,
            void_stats=void_stats,
            title=ann["title"],
            description=ann["description"],
            creators=ann["creators"],
            license_url=_lic if (_lic or "").startswith(("http://", "https://")) else None,
            app_base_url=str(settings.app_url),
        )

        prov_graph = build_ingestion_activity(
            version_id=version_id,
            ontology_iri=ontology_iri,
            source_url=source.final_url,
            mode=source.mode.value,
            sha256=version.sha256,
            triple_count=triple_count,
            app_base_url=str(settings.app_url),
        )

        await write_version_metadata(ontology_id, version_id, dcat_graph, prov_graph)
    except Exception as exc:
        # Metadata is written fire-and-forget: ingestion still succeeds. Log at
        # error level so it surfaces -- a silent warning here left the metadata store empty
        # across every ingest without anything flagging it.
        log.error("fair_metadata_failed", version_id=version_id, error=str(exc), exc_info=True)


def _extract_ontology_iri_fast(data: bytes, fmt: OntologyFormat) -> str | None:
    """Find the owl:Ontology declaration.

    Tries a regex over the first 32 KB first (cheap), then falls back to a full
    in-memory parse via pyoxigraph for bulk-loadable formats. Returns None when
    no `?iri a owl:Ontology` triple is present (caller falls back to URL/IRI).

    The previous "any rdf:about that looks like a URL" fallback was removed —
    it grabbed class IRIs from files where the `<owl:Ontology>` element is
    declared after the first class block, producing bogus ontology rows.
    """
    snippet = data[:32768].decode("utf-8", errors="replace")
    if fmt in (OntologyFormat.OWL_XML, OntologyFormat.RDF_XML):
        m = re.search(r'<[^>]*\bOntology\b[^>]+rdf:about="([^"]+)"', snippet)
        if m:
            return m.group(1)
    elif fmt == OntologyFormat.TURTLE:
        m = re.search(r'<([^>]+)>\s+(?:rdf:type|a)\s+(?:owl:Ontology|<http://www\.w3\.org/2002/07/owl#Ontology>)', snippet)
        if m:
            return m.group(1)
    elif fmt == OntologyFormat.MANCHESTER:
        # `Ontology: <iri>` header; pyoxigraph can't parse Manchester, so don't
        # fall through to the parse-based extractor.
        m = re.search(r'Ontology:\s*<([^>]+)>', snippet)
        return m.group(1) if m else None
    elif fmt == OntologyFormat.OWL_FUNCTIONAL:
        # `Ontology(<iri> ...)` header; pyoxigraph can't parse OWL functional.
        m = re.search(r'Ontology\(\s*<([^>]+)>', snippet)
        return m.group(1) if m else None
    elif fmt == OntologyFormat.OBO:
        # The ontology IRI is derived during horned-convert (an OBO PURL); let the
        # post-load SPARQL safety net set it. pyoxigraph can't parse OBO.
        return None
    return _extract_ontology_iri_by_parsing(data, fmt)


def _extract_ontology_iri_by_parsing(data: bytes, fmt: OntologyFormat) -> str | None:
    """Authoritative IRI extraction via in-memory pyoxigraph parse.

    Used when the fast regex misses (e.g. `<owl:Ontology>` declared deep in the
    file, or unusual XML/Turtle syntax). Costs an extra parse pass but happens
    before any DB write, so failures are non-destructive.
    """
    mime = _DIRECT_MIME.get(fmt)
    if not mime:
        return None  # OBO is parsed by rdflib later; can't do it cheaply here
    try:
        tmp = pyoxigraph.Store()
        tmp.bulk_load(io.BytesIO(data), mime)
        results = tmp.query(
            "SELECT ?iri WHERE { ?iri a <http://www.w3.org/2002/07/owl#Ontology> . FILTER(isIRI(?iri)) } LIMIT 1"
        )
        for row in results:
            val = row["iri"].value if hasattr(row["iri"], "value") else str(row["iri"])
            if val.startswith("http"):
                return val
    except Exception as exc:
        log.warning("eager_iri_parse_failed", error=str(exc), fmt=fmt.value)
    return None


def _extract_ontology_iri_sparql(
    ontology_id: str, version_id: str, prefer: str | None = None
) -> str | None:
    """Query Oxigraph for the main ontology's IRI in the loaded (closure-merged) graph.

    Fallback only — callers should prefer the main document's own owl:Ontology parsed
    before the import closure was loaded. Because the graph holds the full closure
    (the host PLUS every imported ontology's owl:Ontology node), this must not pick an
    arbitrary one (#318): it (1) returns `prefer` if that IRI is itself an owl:Ontology
    here, else (2) picks an owl:Ontology that is NOT an owl:imports target, with a
    deterministic ORDER BY so the choice is at least stable across re-ingests.
    """
    from ontoexplorer.clients.oxigraph import sparql_query, graph_iri
    g = graph_iri(ontology_id, version_id)
    owl_ontology = "http://www.w3.org/2002/07/owl#Ontology"
    owl_imports = "http://www.w3.org/2002/07/owl#imports"

    if prefer and prefer.startswith("http"):
        hit = sparql_query(
            f"ASK {{ GRAPH <{g}> {{ <{prefer}> a <{owl_ontology}> }} }}"
        )
        if bool(hit):
            return prefer

    results = sparql_query(f"""
        SELECT ?iri FROM <{g}> WHERE {{
            ?iri a <{owl_ontology}> .
            FILTER(isIRI(?iri))
            FILTER NOT EXISTS {{ ?other <{owl_imports}> ?iri . }}
        }} ORDER BY ?iri LIMIT 1
    """)
    for row in results:
        val = str(row["iri"])
        if val.startswith("http"):
            return val
    return None


def _extract_preferred_namespace_uri(ontology_id: str, version_id: str) -> str | None:
    """The vocabulary's declared canonical namespace (`vann:preferredNamespaceUri`).

    This is the stable identity across versions — SULO 0.2.0 and 0.2.14 both declare
    `https://w3id.org/sulo/` even though their owl:Ontology *subject* IRIs differ
    (a file URL vs the clean namespace). It's also exactly the base IRI that serves
    the latest version via content-negotiation, so it's a better identity key than
    the served file's self-declaration (#250 Layer 2). Returned as a plain string
    (ontologies declare it as either an IRI or a string literal); only accepted when
    it looks like an http(s) URL.
    """
    from ontoexplorer.clients.oxigraph import sparql_query, graph_iri
    g = graph_iri(ontology_id, version_id)
    try:
        results = sparql_query(f"""
            SELECT ?v FROM <{g}> WHERE {{
                ?ont a <http://www.w3.org/2002/07/owl#Ontology> .
                ?ont <http://purl.org/vocab/vann/preferredNamespaceUri> ?v .
            }} LIMIT 1
        """)
    except Exception:
        return None
    for row in results:
        val = (row["v"].value if hasattr(row["v"], "value") else str(row["v"])).strip()
        if val.startswith(("http://", "https://")):
            return val
    return None


def _extract_version_iri(graph: rdflib.Graph, ontology_iri: str | None = None) -> str | None:
    """Return owl:versionIRI scoped to the given ontology IRI when provided.

    Without scoping, an arbitrary owl:versionIRI triple from a merged import
    closure can be returned (e.g. the imported pro ontology's version IRI
    showing up as the pizza ontology's version IRI).
    """
    from rdflib.namespace import OWL
    subject = rdflib.URIRef(ontology_iri) if ontology_iri else None
    for _, _, o in graph.triples((subject, OWL.versionIRI, None)):
        return str(o)
    return None


def _extract_version_iri_sparql(ontology_id: str, version_id: str, ontology_iri: str | None = None) -> str | None:
    """Query Oxigraph for the owl:versionIRI of this ontology in the named graph.

    Scoped to `<ontology_iri>` to avoid grabbing an import's version IRI from
    the merged closure. Falls back to unscoped query only if no ontology IRI
    is known (rare — provisional URI always exists).
    """
    from ontoexplorer.clients.oxigraph import sparql_query, graph_iri
    g = graph_iri(ontology_id, version_id)
    if ontology_iri:
        query = f"""
            SELECT ?v FROM <{g}> WHERE {{
                <{ontology_iri}> <http://www.w3.org/2002/07/owl#versionIRI> ?v .
            }} LIMIT 1
        """
    else:
        query = f"""
            SELECT ?v FROM <{g}> WHERE {{
                ?ont <http://www.w3.org/2002/07/owl#versionIRI> ?v .
            }} LIMIT 1
        """
    results = sparql_query(query)
    for row in results:
        v = row["v"]
        return v.value if hasattr(v, "value") else str(v)
    return None
