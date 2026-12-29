import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from pgvector.sqlalchemy import Vector

from ontoexplorer.database import Base


def _uuid() -> str:
    return str(uuid.uuid4())


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    email: Mapped[str | None] = mapped_column(String, unique=True, nullable=True)
    display_name: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    preferred_lang: Mapped[str | None] = mapped_column(String, nullable=True)
    lang_fallback_strategy: Mapped[str] = mapped_column(String, nullable=False, default="silent", server_default="silent")
    # Global grant: may add NEW ontologies (in addition to admins + the
    # UPLOAD_ALLOWED_EMAILS env allowlist). Set when an "uploader" maintainer
    # request is approved. See can_upload().
    is_uploader: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Whether the user's email is verified (from the identity provider's
    # email_verified claim — Keycloak, once auth routes through it, #368). Will
    # gate granting upload rights; informational until Keycloak populates it.
    email_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    oauth_accounts: Mapped[list["OAuthAccount"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    sessions: Mapped[list["Session"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    ontologies: Mapped[list["Ontology"]] = relationship(back_populates="owner")
    api_keys: Mapped[list["ApiKey"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    webhooks: Mapped[list["Webhook"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    saved_queries: Mapped[list["SavedQuery"]] = relationship(back_populates="user", cascade="all, delete-orphan")


class OAuthAccount(Base):
    __tablename__ = "oauth_accounts"
    __table_args__ = (UniqueConstraint("provider", "provider_user_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    provider: Mapped[str] = mapped_column(String)  # "orcid" | "github" | "google"
    provider_user_id: Mapped[str] = mapped_column(String)
    access_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    refresh_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="oauth_accounts")


class Session(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(String, unique=True)  # SHA-256 of refresh token
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship(back_populates="sessions")


class Ontology(Base):
    __tablename__ = "ontologies"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    iri: Mapped[str] = mapped_column(String, unique=True)
    shortname: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    title: Mapped[str | None] = mapped_column(String, nullable=True)

    def __init__(self, **kwargs):
        """Auto-derive shortname from IRI when not provided.

        The DB column is NOT NULL; callers that have no shortname in hand
        (typically tests) get a best-effort inference rather than a crash.
        For production ingest, callers should pass an explicit shortname
        produced by `unique_shortname` to avoid collisions.
        """
        if "shortname" not in kwargs or kwargs["shortname"] is None:
            from ontoexplorer.modules.ingestion.shortname import (
                infer_shortname_from_iri,
            )
            iri = kwargs.get("iri", "")
            inferred = infer_shortname_from_iri(iri)
            if inferred is None:
                # Synthesize a unique fallback so the NOT NULL + UNIQUE
                # constraints both hold even when called without an id.
                seed = kwargs.get("id") or _uuid()
                kwargs.setdefault("id", seed)
                inferred = f"ont-{seed[:8]}"
            kwargs["shortname"] = inferred
        super().__init__(**kwargs)

    groups: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    owner_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    auto_sync: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Admin-pinned default version. When set (and still ready), it overrides the
    # automatic version-aware "latest" selection. Nullable FK; SET NULL so
    # deleting the pinned version falls back to automatic selection.
    current_version_id: Mapped[str | None] = mapped_column(
        ForeignKey("versions.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Resolvability: does the canonical IRI dereference to RDF via content
    # negotiation? NULL = not yet checked. Set by the conneg check task.
    resolvable: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    resolve_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolve_detail: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )

    # Upstream-update polling (Stage 2). The daily catalogue poll re-checks each
    # ontology's canonical IRI and, when a newer release is found, records it here
    # ("notify by default"); auto-ingest happens only when auto_sync is set.
    # upstream_etag / upstream_last_modified enable conditional GETs so an
    # unchanged upstream costs a ~0-byte 304. last_polled_at drives fair rotation.
    update_available: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false")
    update_detail: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    upstream_etag: Mapped[str | None] = mapped_column(String(), nullable=True)
    upstream_last_modified: Mapped[str | None] = mapped_column(String(), nullable=True)

    owner: Mapped[User | None] = relationship(back_populates="ontologies")
    # `foreign_keys` is explicit because there are now two FKs between ontologies
    # and versions (versions.ontology_id and ontologies.current_version_id); this
    # relationship is the ontology_id one.
    versions: Mapped[list["OntologyVersion"]] = relationship(
        back_populates="ontology",
        cascade="all, delete-orphan",
        foreign_keys="OntologyVersion.ontology_id",
    )


class OntologyVersion(Base):
    __tablename__ = "versions"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    ontology_id: Mapped[str] = mapped_column(ForeignKey("ontologies.id", ondelete="CASCADE"))
    version_iri: Mapped[str | None] = mapped_column(String, nullable=True)
    minio_key: Mapped[str] = mapped_column(String)           # path in MinIO
    sha256: Mapped[str] = mapped_column(String, unique=True) # content hash for dedup
    format: Mapped[str] = mapped_column(String)              # "owl", "turtle", "obo", etc.
    status: Mapped[str] = mapped_column(String, default="ingested")  # ingested | reasoning | ready | needs_review | deprecated
    # Declared license, canonicalized to an SPDX id (#364); null = none detected /
    # unrecognized. license_compliant = is it on the platform allowlist; feeds the
    # pre-publish quality gate (ingested->ready).
    license: Mapped[str | None] = mapped_column(String, nullable=True)
    license_compliant: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # The license exactly as the CONTENT declares it (pre-canonicalization), or null
    # if the content declares none. `license` above is its SPDX form (null when the
    # raw value is unrecognized). Keeping the raw value lets the gate treat a
    # present-but-unrecognized license as "present" (not an absence the overlay may
    # fill), lets the UI say "we can't host <X>", and lets reevaluate trust the
    # immutable content license without a store re-read.
    license_raw: Mapped[str | None] = mapped_column(String, nullable=True)
    # Contributor-asserted license overlay (#364 "Add Ontology" flow): an SPDX id a
    # contributor picks when the content declares NO license, so they can clear the
    # quality gate without rewriting triples. Fills an ABSENCE only — it never
    # overrides a license the content DOES declare (anti-laundering), so a declared
    # non-compliant content license still holds. declared_by/at carry provenance.
    declared_license: Mapped[str | None] = mapped_column(String, nullable=True)
    declared_by: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    declared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Held-draft lifecycle marker (#364 Phase 3): set when a needs_review version is
    # first nudged (keeps the one-time reminder from re-firing) and retained when it
    # is auto-deprecated past the retire window, so an auto-retired held draft is
    # distinguishable (and reactivatable) from an ordinary deprecate. NULL = never
    # entered the lifecycle.
    held_nudged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when the owner was emailed that this version's OWL 2 profile couldn't be
    # computed (actionable categories only). NULL = not yet notified — dedups so a
    # re-ingest/backfill never re-emails. See modules/notifications/email.py.
    profile_error_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reasoner: Mapped[str] = mapped_column(String, nullable=False, server_default="rustdl")
    # Reference-binding to the reasoner profile chosen at add/reindex time; each
    # (re)reason resolves the profile's current params. `reasoner` stays the
    # denormalized effective backend name. Null = no profile (raw reasoner + auto).
    reasoner_profile_id: Mapped[str | None] = mapped_column(
        ForeignKey("reasoner_profiles.id", ondelete="SET NULL"), nullable=True)
    source_url: Mapped[str | None] = mapped_column(String, nullable=True)
    # Provenance: id/name of the peer MOD-API catalogue this version was harvested
    # from (project2 harvest). NULL for upload/url/iri/webhook ingests.
    source_catalogue: Mapped[str | None] = mapped_column(String, nullable=True)
    triple_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Denormalised count of this version's term_embeddings rows, maintained by
    # embed_ontology at completion. Lets /admin/overview read the per-version embed
    # count from this row instead of a ~2s GROUP BY over all term_embeddings.
    embed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # Materialized {lang: count} of entities carrying a label in each language
    # (#286), written at index time = the same value version_lang_counts aggregates
    # from entity_index.labels. NULL = not yet computed (readers fall back to the
    # aggregation until backfilled). Avoids a per-request jsonb_object_keys agg over
    # the whole catalogue on filtered /ontologies requests.
    lang_counts: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True)
    # Materialized graph-level VoID counts {triple_count, class_count,
    # object_property_count, datatype_property_count, annotation_property_count,
    # individual_count}, written at index time by the same SPARQL the stats
    # endpoint used to run live. Serving from here turns /stats from six
    # O(graph-size) Oxigraph COUNT queries (13-30s cold on large ontologies,
    # HTTP 500 on the biggest) into an O(1) row read. NULL = not yet computed →
    # the endpoint falls back to the live compute and self-heals this row. See
    # modules/search/graph_stats.py.
    graph_counts: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True)
    # Materialized per-version coverage payload {by_type: {<type>: {total,
    # with_label, with_definition, multilingual, by_lang}}, version_id, indexed_at}
    # — the same shape the indexer writes to Redis, recomputed from entity_index.
    # Coverage used to live only in a 30-day-TTL Redis cache, so the fleet rollup
    # silently dropped every version indexed > 30 days ago (2009 of 2013 → only 4
    # shown). Persisting it here makes it durable. NULL = not yet computed → the
    # endpoints fall back to Redis, then recompute and self-heal. See
    # modules/search/coverage.py::compute_coverage_from_index.
    coverage: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True)
    # Materialized OWL 2 profile classification payload {el,ql,rl,dl: {in_profile,
    # total_violations,...}, language: {tier,...}, indexed_at} — the content-based
    # horned-profile result, written at index time by the same compute the Redis
    # cache used. Like coverage, it lived only in a 30-day-TTL Redis cache, so the
    # /owl-profile/public fleet rollup and the profile/language catalogue filters
    # silently dropped every version whose key had aged out. Persisting it here
    # makes it durable. NULL = not yet computed → endpoints fall back to Redis.
    # See modules/owl_profile/compute.py::compute_owl_profile_payload.
    owl_profile: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True)
    # Materialized reuse report {imports, mireot_terms, term_iri_reuse, mappings,
    # ...} — the detect_reuse result, written at index time by the same compute the
    # Redis cache used. Same 30-day-TTL failure mode as coverage/owl_profile: the
    # /reuse/fleet rollup and the reuse catalogue filter silently dropped aged
    # versions (only 4 of 2013 keys survived). NULL = not yet computed → endpoints
    # fall back to Redis. See modules/reuse/compute.py::compute_reuse_payload.
    reuse: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True)
    # Materialized FAIR assessment (#423 scoring) for this version: the four
    # principle sub-scores + overall, each a 0..1 fraction, plus fair_checks =
    # {check_id: score} for the 19 FOOPS!-aligned checks. compute_fair_report is a
    # pure function of already-durable signals (owl_profile/reuse/coverage/license*/
    # version_iri + the ontology row + the meta profile), so these are a derived
    # cache: written at index time, set NULL when any input changes (license
    # declare/backfill, owl_profile/reuse refresh), and self-healed on read by the
    # fleet endpoint. Storing them turns /fair/fleet from ~1,900 live
    # compute_fair_report calls per request into a column read (fast mean/stddev/
    # histogram), and feeds the fairness-over-time snapshots. NULL = not yet
    # computed. See modules/fair/score.py and api/fair.py.
    fair_overall: Mapped[float | None] = mapped_column(Float, nullable=True)
    fair_f: Mapped[float | None] = mapped_column(Float, nullable=True)
    fair_a: Mapped[float | None] = mapped_column(Float, nullable=True)
    fair_i: Mapped[float | None] = mapped_column(Float, nullable=True)
    fair_r: Mapped[float | None] = mapped_column(Float, nullable=True)
    fair_checks: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True)
    # Input repairs the reasoner applied to this version's graph so horned-owl's
    # strict reader could parse it (work-arounds for non-conformant published
    # content). Maps a repair kind to a count, e.g. {"stripped_ontology_types": 2,
    # "injected_class_declarations": 13}. Written by reason_ontology from the
    # classification result's `repairs`; NULL = not yet reasoned on a build that
    # records repairs, {} = reasoned with nothing to repair. Surfaced on the
    # version detail so curators can see the ontology was patched to reason. Also
    # holds run markers: "partial" (result is missing links),
    # "consistency_undetermined" (the consistency check gave up),
    # "all_unsatisfiable" (ontology probably inconsistent), and which fallback gave the
    # result: "rustdl_fallback", "km_fallback", "robot_fallback", "el_saturation".
    reason_repairs: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Set by index_ontology when the version flips to "ready". The other pipeline
    # times derive from existing tables; only the index time had no SQL home.
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    ontology: Mapped[Ontology] = relationship(
        back_populates="versions", foreign_keys="OntologyVersion.ontology_id")
    imports: Mapped[list["OntologyImport"]] = relationship(back_populates="version", cascade="all, delete-orphan")
    jobs: Mapped[list["Job"]] = relationship(back_populates="version", passive_deletes=True)


class OntologyImport(Base):
    __tablename__ = "imports"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    version_id: Mapped[str] = mapped_column(ForeignKey("versions.id", ondelete="CASCADE"))
    import_iri: Mapped[str] = mapped_column(String)
    resolved_minio_key: Mapped[str | None] = mapped_column(String, nullable=True)  # None if fetch failed

    version: Mapped[OntologyVersion] = relationship(back_populates="imports")


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    # Nullable: an "ingestion" job is created from the Celery task id before any
    # version exists, so a submission that fails early (unreachable IRI,
    # oversized source, unparseable file) still leaves a queryable row. Filled
    # in once ingestion produces a version.
    version_id: Mapped[str | None] = mapped_column(
        ForeignKey("versions.id", ondelete="CASCADE"), nullable=True
    )
    # Who submitted this. Nullable: rows created before attribution existed, and
    # work the system starts on its own (beat-scheduled re-ingestion), have no
    # submitter. The jobs listing treats NULL as admin-only rather than public.
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    type: Mapped[str] = mapped_column(String)    # "ingestion" | "reason" | "indexing" | ...
    status: Mapped[str] = mapped_column(String, default="pending")  # pending | running | done | failed
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Provenance for reasoning runs: the effective {reasoner, params, profile_id}
    # actually used (reference-binding resolves params at run time, so we snapshot).
    meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    version: Mapped[OntologyVersion | None] = relationship(back_populates="jobs", passive_deletes=True)


class Webhook(Base):
    __tablename__ = "webhooks"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    url: Mapped[str] = mapped_column(String)
    events: Mapped[list[str]] = mapped_column(JSON)  # ["ontology.ingested", ...]
    secret: Mapped[str | None] = mapped_column(String, nullable=True)  # HMAC signing secret
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped[User] = relationship(back_populates="webhooks")
    deliveries: Mapped[list["WebhookDelivery"]] = relationship(back_populates="webhook", cascade="all, delete-orphan")


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    webhook_id: Mapped[str] = mapped_column(ForeignKey("webhooks.id", ondelete="CASCADE"))
    event: Mapped[str] = mapped_column(String)
    payload: Mapped[str] = mapped_column(Text)   # JSON string
    status: Mapped[str] = mapped_column(String, default="pending")  # pending | delivered | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)

    webhook: Mapped[Webhook] = relationship(back_populates="deliveries")


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    key_hash: Mapped[str] = mapped_column(String, unique=True)  # SHA-256 of the raw key
    name: Mapped[str] = mapped_column(String)
    scopes: Mapped[list[str]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="api_keys")


class OntologyProfile(Base):
    __tablename__ = "ontology_profiles"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    version_id: Mapped[str] = mapped_column(
        ForeignKey("versions.id", ondelete="CASCADE"), unique=True
    )
    label_props: Mapped[list] = mapped_column(JSON, default=list)
    definition_props: Mapped[list] = mapped_column(JSON, default=list)
    elucidation_props: Mapped[list] = mapped_column(JSON, default=list)
    synonym_props: Mapped[list] = mapped_column(JSON, default=list)
    deprecated_props: Mapped[list] = mapped_column(JSON, default=list)
    example_props: Mapped[list] = mapped_column(JSON, default=list)
    candidates_data: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String, default="auto_detected")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    version: Mapped["OntologyVersion"] = relationship(passive_deletes=True)


class OntologyMetaProfile(Base):
    __tablename__ = "ontology_meta_profiles"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    version_id: Mapped[str] = mapped_column(
        ForeignKey("versions.id", ondelete="CASCADE"), unique=True
    )
    title_props: Mapped[list] = mapped_column(JSON, default=list)
    shortname_props: Mapped[list] = mapped_column(JSON, default=list)
    description_props: Mapped[list] = mapped_column(JSON, default=list)
    creator_props: Mapped[list] = mapped_column(JSON, default=list)
    contributor_props: Mapped[list] = mapped_column(JSON, default=list)
    publisher_props: Mapped[list] = mapped_column(JSON, default=list)
    license_props: Mapped[list] = mapped_column(JSON, default=list)
    homepage_props: Mapped[list] = mapped_column(JSON, default=list)
    version_info_props: Mapped[list] = mapped_column(JSON, default=list)
    version_iri_props: Mapped[list] = mapped_column(JSON, default=list)
    prefix_props: Mapped[list] = mapped_column(JSON, default=list)
    namespace_uri_props: Mapped[list] = mapped_column(JSON, default=list)
    created_props: Mapped[list] = mapped_column(JSON, default=list)
    modified_props: Mapped[list] = mapped_column(JSON, default=list)
    language_props: Mapped[list] = mapped_column(JSON, default=list)
    citation_props: Mapped[list] = mapped_column(JSON, default=list)
    funding_props: Mapped[list] = mapped_column(JSON, default=list)
    status_props: Mapped[list] = mapped_column(JSON, default=list)
    syntax_props: Mapped[list] = mapped_column(JSON, default=list)
    see_also_props: Mapped[list] = mapped_column(JSON, default=list)
    is_defined_by_props: Mapped[list] = mapped_column(JSON, default=list)
    competency_question_props: Mapped[list] = mapped_column(JSON, default=list)
    endorsed_by_props: Mapped[list] = mapped_column(JSON, default=list)
    relies_on_props: Mapped[list] = mapped_column(JSON, default=list)
    similar_props: Mapped[list] = mapped_column(JSON, default=list)
    generalizes_props: Mapped[list] = mapped_column(JSON, default=list)
    specializes_props: Mapped[list] = mapped_column(JSON, default=list)
    known_usage_props: Mapped[list] = mapped_column(JSON, default=list)
    used_in_project_props: Mapped[list] = mapped_column(JSON, default=list)
    resolved: Mapped[dict] = mapped_column(JSON, default=dict)
    candidates_data: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String, default="auto_detected")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    version: Mapped["OntologyVersion"] = relationship(passive_deletes=True)


class OntologyDiff(Base):
    __tablename__ = "ontology_diffs"
    __table_args__ = (UniqueConstraint("version_from_id", "version_to_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    ontology_id: Mapped[str] = mapped_column(ForeignKey("ontologies.id", ondelete="CASCADE"))
    version_from_id: Mapped[str] = mapped_column(ForeignKey("versions.id", ondelete="CASCADE"))
    version_to_id: Mapped[str] = mapped_column(ForeignKey("versions.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String, default="pending")  # pending | ready | failed
    summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    diff_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    narrative: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OntologyComparison(Base):
    """Cross-ontology comparison between two version IDs from (possibly)
    different ontologies. Mirrors OntologyDiff but carries TWO ontology IDs.
    """
    __tablename__ = "ontology_comparisons"
    __table_args__ = (UniqueConstraint("version_from_id", "version_to_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    from_ontology_id: Mapped[str] = mapped_column(
        ForeignKey("ontologies.id", ondelete="CASCADE")
    )
    to_ontology_id: Mapped[str] = mapped_column(
        ForeignKey("ontologies.id", ondelete="CASCADE")
    )
    version_from_id: Mapped[str] = mapped_column(
        ForeignKey("versions.id", ondelete="CASCADE")
    )
    version_to_id: Mapped[str] = mapped_column(
        ForeignKey("versions.id", ondelete="CASCADE")
    )
    status: Mapped[str] = mapped_column(String, default="pending")  # pending | ready | failed
    summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    diff_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class TermEmbedding(Base):
    __tablename__ = "term_embeddings"
    __table_args__ = (UniqueConstraint("version_id", "entity_iri"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    version_id: Mapped[str] = mapped_column(ForeignKey("versions.id", ondelete="CASCADE"))
    entity_iri: Mapped[str] = mapped_column(Text)
    entity_type: Mapped[str] = mapped_column(String)
    text_hash: Mapped[str] = mapped_column(String)
    embedding: Mapped[list] = mapped_column(Vector(768))
    # Producer stamp; NULL = legacy (pre-GGUF) embedder. See embed_client.MODEL_REV.
    model_rev: Mapped[str | None] = mapped_column(String, nullable=True)


class EntityIndex(Base):
    """Slim per-entity row mirrored from Redis so /search can run as one SQL query.

    Compound primary key (version_id, iri) — the same IRI appears in many ontologies.
    search_tsv is a generated tsvector covering primary label + all labels + synonyms
    so prefix/word-suffix matches behave like the Redis-side sorted-set index.
    """
    __tablename__ = "entity_index"

    version_id: Mapped[str] = mapped_column(ForeignKey("versions.id", ondelete="CASCADE"), primary_key=True)
    iri: Mapped[str] = mapped_column(Text, primary_key=True)
    ontology_id: Mapped[str] = mapped_column(ForeignKey("ontologies.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(String, nullable=False)
    primary_label: Mapped[str] = mapped_column(Text, nullable=False)
    primary_label_norm: Mapped[str] = mapped_column(Text, nullable=False)
    short: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str | None] = mapped_column(Text, nullable=True)
    search_text: Mapped[str] = mapped_column(Text, nullable=False)
    # Mirrored from the indexer's deprecated set so the SQL-backed navigation
    # tree can honour hide_obsolete without consulting Redis or Oxigraph.
    deprecated: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    # No parent in its own hierarchy. Precomputed at index time: as a query-time
    # anti-join this is a LIMIT trap the planner loses badly (26 s on DRON).
    is_root: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    # True for every owl:NamedIndividual, independent of `type`. `type` is
    # single-valued and first-wins, so a punned entity (both Class and
    # NamedIndividual) is typed 'class' and would vanish from the individuals
    # listing without this.
    is_individual: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    # lang -> label, untagged under "". Lets the SQL-backed tree and listings
    # answer a language-specific request instead of falling back to Oxigraph,
    # and lets them report which language a label is actually in.
    # JSON under sqlite (tests), JSONB on Postgres.
    labels: Mapped[dict] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict)
    primary_lang: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Synonyms + definitions, mirrored from the Redis entity hash so readers (OLS
    # API, term detail) can source them from Postgres instead of Redis — the first
    # step of consolidating the per-entity Redis working set into entity_index (#242).
    # Lists of objects, same JSON/JSONB-by-dialect treatment as `labels`.
    synonyms: Mapped[list] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list, server_default="[]")
    definitions: Mapped[list] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list, server_default="[]")
    # rdf:type class IRIs for an individual (minus owl:NamedIndividual), mirrored
    # from the Redis entity hash so the OLS `/types` endpoint and the
    # class→individuals filter can source them from Postgres instead of a
    # per-request SPARQL query (#242 Stage 1 PR 5). Empty list for non-individuals.
    types: Mapped[list] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list, server_default="[]")
    # search_tsv is a generated column; SQLAlchemy reads it but never writes it.


class HierarchyEdge(Base):
    """One asserted named parent edge, mirrored from Oxigraph for the tree.

    `kind` is 'class' (rdfs:subClassOf) or 'property' (rdfs:subPropertyOf), so
    one table serves both hierarchies.

    The four columns are marked as a composite key only because SQLAlchemy
    requires a primary key to map a table; the migration deliberately creates
    none. A graph is a set of triples so an edge cannot repeat anyway (verified
    on DRON — 777,706 edges, 0 duplicates), and the key's index measured 186 MB
    against 84 MB for the narrow (version_id, kind, child) index that serves the
    same lookups.
    """
    __tablename__ = "hierarchy_edge"

    version_id: Mapped[str] = mapped_column(
        ForeignKey("versions.id", ondelete="CASCADE"), primary_key=True)
    child: Mapped[str] = mapped_column(Text, primary_key=True)
    parent: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(String, primary_key=True)


class InferredRoot(Base):
    """A class with no direct inferred parent, for the inferred tree's top level.

    Owned by reasoning, deliberately separate from `entity_index`: indexing
    rebuilds that table with DELETE + INSERT and runs concurrently with
    reasoning on a different queue, so a flag stored there would be erased by
    whichever finished last.
    """
    __tablename__ = "inferred_root"

    version_id: Mapped[str] = mapped_column(
        ForeignKey("versions.id", ondelete="CASCADE"), primary_key=True)
    iri: Mapped[str] = mapped_column(Text, primary_key=True)


class SavedQuery(Base):
    __tablename__ = "saved_queries"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    query_text: Mapped[str] = mapped_column(Text, nullable=False)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    is_public: Mapped[bool] = mapped_column(Boolean, default=False)
    is_starter: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    user: Mapped["User"] = relationship(back_populates="saved_queries")


class OntologyMaintainer(Base):
    """A user granted maintainer rights over a specific existing ontology.
    Created when an 'ontology' maintainer request is approved."""
    __tablename__ = "ontology_maintainers"
    __table_args__ = (UniqueConstraint("user_id", "ontology_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    ontology_id: Mapped[str] = mapped_column(ForeignKey("ontologies.id", ondelete="CASCADE"))
    granted_by: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MaintainerRequest(Base):
    """A user's request for maintainer rights: either over an existing ontology
    (request_type='ontology', ontology_id set) or the global ability to add new
    ontologies (request_type='uploader'). Admins approve/deny with a note."""
    __tablename__ = "maintainer_requests"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    request_type: Mapped[str] = mapped_column(String, nullable=False)  # "ontology" | "uploader"
    ontology_id: Mapped[str | None] = mapped_column(
        ForeignKey("ontologies.id", ondelete="CASCADE"), nullable=True
    )
    note: Mapped[str | None] = mapped_column(Text, nullable=True)          # user rationale
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending", server_default="pending")
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)  # admin rationale (optional)
    reviewed_by: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UsageDaily(Base):
    """Per-ontology daily view/download aggregates.

    Written by the Celery rollup task from Redis counters (absolute counts, so
    the upsert is idempotent). Daily grain so week/month/year trends are all
    derivable on read via date_trunc; no raw event log and no per-visitor rows
    are ever stored (dedup happens ephemerally in Redis). `unique_count` = one
    per visitor per UTC day (deduped); `total_count` = every counted hit.
    """
    __tablename__ = "usage_daily"
    __table_args__ = (
        UniqueConstraint("ontology_id", "kind", "day", name="uq_usage_daily"),
        Index("ix_usage_daily_day", "day"),
        Index("ix_usage_daily_onto_day", "ontology_id", "day"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    ontology_id: Mapped[str] = mapped_column(ForeignKey("ontologies.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String, nullable=False)  # "view" | "download"
    day: Mapped[date] = mapped_column(Date, nullable=False)    # UTC calendar day
    unique_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ReasonerProfile(Base):
    """An admin-defined, named reasoner configuration: a reasoner backend plus the
    parameters passed to it at reasoning time. Selectable when adding an ontology
    (dashboard/admin) and in the re-index control.

    `dashboard_selectable` gates visibility in the user dashboard (admins always
    see all). Exactly one profile should have `is_default` = true (used when none
    is chosen). Deletion is soft (`archived` = true): the row is kept for
    provenance and existing references still resolve, but it is dropped from all
    selection lists. Name uniqueness among non-archived profiles is enforced in
    the API layer.
    """
    __tablename__ = "reasoner_profiles"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String, nullable=False)
    reasoner: Mapped[str] = mapped_column(String, nullable=False)  # backend name (rustdl/konclude/km/rdflib)
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict, server_default="{}")
    dashboard_selectable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class FairSnapshot(Base):
    """One daily snapshot of the fleet-wide FAIR aggregate, for fairness-over-time.

    Written once per UTC day by the ``snapshot_fair_fleet`` beat task from the
    same aggregate the /fair/fleet endpoint serves (the precomputed per-version
    ``fair_*`` cache). ``day`` is unique so the task is idempotent — a re-run
    updates the day's row rather than stacking duplicates. The scalar means are
    columns for cheap charting; ``data`` carries the rest (per-principle means +
    stddevs, histogram, per-check rates) for drill-down without a schema change.
    """
    __tablename__ = "fair_snapshots"
    __table_args__ = (
        UniqueConstraint("day", name="uq_fair_snapshot_day"),
        Index("ix_fair_snapshot_day", "day"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    day: Mapped[date] = mapped_column(Date, nullable=False)  # UTC calendar day
    n: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    overall_mean: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    overall_stddev: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    data: Mapped[dict] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StatsSnapshot(Base):
    """Durable last-good copy of a precomputed aggregate payload (currently the
    home-page /stats/public result, id="public").

    The aggregate normally serves from a TTL'd Redis cache kept warm by a beat
    task, but a cold miss (first boot, eviction, or a Redis wipe) would otherwise
    force a ~110s recompute on the request path. The beat/refresh path upserts the
    payload here so a cold read can return the last-good value instantly and kick
    the recompute into the background. One row per aggregate, keyed by ``id``.
    """
    __tablename__ = "stats_snapshots"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    payload: Mapped[dict] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FederationPeer(Base):
    """An admin-added federated MOD-API peer (Phase 2).

    Config peers (``FEDERATION_PEERS_JSON``) stay in env and are not stored here;
    this table holds only peers added at runtime. A row maps 1:1 to a federation
    ``Peer``. Secrets are never stored: ``auth_secret_ref`` is the NAME of an env
    var (delivered by Vault→VSO), mirroring ``PeerAuth.secret_ref``."""

    __tablename__ = "federation_peers"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    # The federation Peer.id (slug) — unique across config + db (enforced in code).
    peer_id: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    label: Mapped[str] = mapped_column(String, nullable=False)
    base_url: Mapped[str] = mapped_column(String, nullable=False)
    mod_path: Mapped[str] = mapped_column(String, nullable=False, default="/mod", server_default="/mod")
    adapter: Mapped[str] = mapped_column(String, nullable=False, default="mod", server_default="mod")
    ui_url: Mapped[str | None] = mapped_column(String, nullable=True)
    timeout_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=8000, server_default="8000")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # Vault-reference auth (no secret stored). auth_secret_ref = env var NAME.
    auth_kind: Mapped[str | None] = mapped_column(String, nullable=True)      # apikey_header | apikey_param
    auth_secret_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    auth_name: Mapped[str | None] = mapped_column(String, nullable=True)      # query-param name for apikey_param
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)     # user id of the admin who added it
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class FederationPeerOverride(Base):
    """Admin override of a *config* peer's enabled state (Phase 2).

    Config peers (FEDERATION_PEERS_JSON) are immutable, but an admin may disable
    one from the UI. That toggle is stored here (keyed by the config peer_id) —
    the only mutable aspect of a config peer. DB peers carry their own ``enabled``
    on :class:`FederationPeer` and never use this table."""

    __tablename__ = "federation_peer_overrides"

    peer_id: Mapped[str] = mapped_column(String, primary_key=True)
    disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    updated_by: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
