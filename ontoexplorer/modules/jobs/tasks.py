"""Celery application and task definitions."""

import asyncio

import pyoxigraph
from celery import Celery
from celery.schedules import crontab

from ontoexplorer.config import get_settings
from ontoexplorer.logging_config import get_logger

log = get_logger(__name__)

# OWL-profile parse-failure categories an owner can actually act on; only these are
# emailed (the rest — e.g. invalid_annotation from voaf:Vocabulary typing — are shown
# on the dashboard/page but never emailed, to avoid noise). See _error_category.
_ACTIONABLE_PROFILE_ERRORS = frozenset({
    "equivalent_class_undeclared", "property_kind",
    "annotation_property_equivalent", "rdf_syntax",
})


async def _maybe_notify_owner_profile_error(db, version_id, ontology_id, payload):
    """Email the owner ONCE when a new version's OWL 2 profile failed for an
    owner-actionable reason. Ingest-path only + dedup via profile_error_notified_at,
    so re-ingests and the re-profile backfill never re-email. Best-effort; never
    raised into the ingest task."""
    if payload.get("profiles_error_category") not in _ACTIONABLE_PROFILE_ERRORS:
        return
    from datetime import datetime, timezone
    from sqlalchemy import select, update
    from ontoexplorer.models.db import OntologyVersion, Ontology, User
    already = (await db.execute(
        select(OntologyVersion.profile_error_notified_at).where(OntologyVersion.id == version_id)
    )).scalar_one_or_none()
    if already is not None:
        return  # dedup — already notified for this version
    owner = (await db.execute(
        select(Ontology.title, Ontology.shortname, User.email, User.display_name)
        .select_from(Ontology)
        .join(User, User.id == Ontology.owner_id, isouter=True)
        .where(Ontology.id == ontology_id)
    )).first()
    if owner is None:
        return
    label = owner.title or owner.shortname or ontology_id
    try:
        from ontoexplorer.modules.notifications.email import notify_owner_profile_uncomputable
        await notify_owner_profile_uncomputable(
            owner_email=owner.email, owner_name=owner.display_name,
            ontology_label=label, detail=payload.get("profiles_error_detail"))
    except Exception as exc:
        log.warning("profile_uncomputable_email_failed", version_id=version_id, error=str(exc))
    # Stamp regardless of send outcome (send is best-effort; don't retry-spam).
    await db.execute(update(OntologyVersion).where(OntologyVersion.id == version_id)
                     .values(profile_error_notified_at=datetime.now(timezone.utc)))
    await db.commit()
settings = get_settings()

celery_app = Celery(
    "ontoexplorer",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    # Redis broker redelivers any task still unacked after visibility_timeout,
    # assuming the worker died. With acks_late=True a task is acked only on
    # completion, so the default (3600s) causes long jobs — reasoning, or
    # embedding a 200k-term ontology — to be redelivered and run as a duplicate
    # every hour. Raise it well above the longest expected task.
    broker_transport_options={"visibility_timeout": 86400},  # 24h
    result_backend_transport_options={"visibility_timeout": 86400},
    task_ignore_result=True,  # use Postgres jobs table for status; avoid blocking on Redis result backend
    task_default_queue="light",
    # Workers split by Oxigraph ACCESS MODE, not by "heavy/light" — see
    # docker-compose.yml. The embedded pyoxigraph (RocksDB) store allows only ONE
    # read-write opener but any number of read-only ones. Route every task that
    # WRITES triples to a dedicated "write" queue drained by a single-concurrency
    # worker, so there is exactly one read-write opener and no LOCK contention.
    # ingest/reason/load_imports are the only writers; everything else reads the
    # store read-only (OXIGRAPH_READ_ONLY=true on the "light" worker) and runs in
    # parallel. Unrouted tasks fall back to `light` via task_default_queue.
    task_routes={
        "ontoexplorer.ingest_ontology": {"queue": "write"},
        "ontoexplorer.reason_ontology": {"queue": "write"},
        "ontoexplorer.load_imports": {"queue": "write"},
        "ontoexplorer.purge_version_artifacts": {"queue": "write"},
        "ontoexplorer.backfill_metadata": {"queue": "write"},
        # index_ontology and embed_ontology are read-only on the store but
        # memory-heavy (search-index build / embedding vectors of large
        # ontologies). Route them to dedicated queues drained by low-concurrency
        # workers so they can't stack up on the "light" read worker and OOM it —
        # the "light" worker can then run reads at high concurrency again. Both
        # read the store read-only, so they stay off the single-RW "write" worker.
        #
        # index_ontology and embed_ontology get SEPARATE queues: index_ontology
        # is what flips a version to status="ready" (keyword search / browse),
        # while embed_ontology builds pgvector term embeddings for semantic
        # search — far slower and strictly optional. Sharing one queue let a
        # backlog of slow embeds starve index_ontology, leaving freshly-ingested
        # ontologies stuck below "ready". Split so indexing (readiness) is never
        # blocked by embedding (a nice-to-have that can lag).
        "ontoexplorer.index_ontology": {"queue": "index"},
        "ontoexplorer.embed_ontology": {"queue": "embed"},
    },
    beat_schedule={
        # Catalogue-wide upstream-update poll: a capped, per-host-spaced batch every
        # 30 min (oldest-polled first) sweeps the whole catalogue about daily.
        # Notify-by-default; auto_sync ontologies auto-ingest. Conditional GETs keep
        # unchanged upstreams to a 304.
        "poll-for-updates-30min": {
            "task": "ontoexplorer.poll_for_updates",
            "schedule": 1800.0,
        },
        "refresh-stale-inferred-diffs-15min": {
            "task": "ontoexplorer.refresh_stale_inferred_diffs",
            "schedule": 900.0,
        },
        "beat-heartbeat-60s": {
            "task": "ontoexplorer.beat_heartbeat",
            "schedule": 60.0,
        },
        # Keep the home-page public-stats cache warm off the request path. The
        # cold recompute is several seconds (SUNIONSTORE over ~1900 sets); refresh
        # it well within its TTL so no home-page visit ever pays for it.
        "refresh-public-stats-4min": {
            "task": "ontoexplorer.refresh_public_stats",
            "schedule": 240.0,
        },
        # Flush Redis view/download counters into usage_daily (absolute upsert).
        "rollup-usage-15min": {
            "task": "ontoexplorer.rollup_usage",
            "schedule": 900.0,
        },
        # Keep each federated peer's browse page-1 + health cache warm (within the
        # 900s overview TTL) so selecting a remote catalogue in /ontologies — e.g.
        # AgroPortal's ~5s cold fetch — renders instantly. No-op if federation off.
        "warm-federation-browse-10min": {
            "task": "ontoexplorer.warm_federation_browse",
            "schedule": 600.0,
        },
        # Self-heal embeddings orphaned by worker restarts: re-dispatch embedding
        # for `ready` versions that still have no term_embeddings. Capped per run so
        # a large gap drains gradually; a normal small gap clears in one interval.
        "reconcile-embeddings-20min": {
            "task": "ontoexplorer.reconcile_embeddings",
            "schedule": 1200.0,
        },
        # Politely recover transient resolvability failures (429/5xx/timeout):
        # a small per-host-spaced batch every 30 min, so throttled shared hosts
        # (w3id.org, OBO PURLs) clear over a few runs without us ever bursting
        # them. Permanent failures (404/200-not-RDF) are never re-checked.
        "recheck-resolvability-30min": {
            "task": "ontoexplorer.recheck_resolvability",
            "schedule": 1800.0,
        },
        # Weekly snapshot of the processed aggregates to MinIO (durability).
        "backup-usage-weekly": {
            "task": "ontoexplorer.backup_usage_daily",
            "schedule": crontab(hour=3, minute=30, day_of_week="sun"),
        },
        # Held-draft lifecycle (#364 Phase 3): once daily, nudge owners of versions
        # held past the nudge window and auto-deprecate (reversibly) those past the
        # retire window. Daily cadence is ample for day-granularity windows.
        "sweep-held-drafts-daily": {
            "task": "ontoexplorer.sweep_held_drafts",
            "schedule": crontab(hour=4, minute=0),
        },
        # Daily fleet-wide FAIR snapshot for fairness-over-time. One row per UTC
        # day (idempotent); reads the precomputed per-version fair_* cache.
        "snapshot-fair-fleet-daily": {
            "task": "ontoexplorer.snapshot_fair_fleet",
            "schedule": crontab(hour=4, minute=15),
        },
    },
)


# Cross-worker mutex serializing the two Postgres write-heavy sections that run on
# separate workers against the one (Longhorn-backed) database: index_ontology's
# entity_index mirror and embed_ontology's term_embeddings upserts. Measured on
# dev (#185): the same 11.8k-row entity_index write took 38s alone but 94-117s
# while embed was streaming pgvector writes concurrently — a 2.5-3x penalty from
# overlapping index-maintenance IO (both backends IO|DataFileRead-bound), not a
# lock and not buffer size. Holding this while each side writes keeps them from
# overlapping. embed takes it per-BATCH (short holds) so a short index write can
# interleave between batches instead of waiting behind the whole embed.
_PG_WRITE_LOCK = "ontoexplorer:pg_write_serialize"


from contextlib import contextmanager


@contextmanager
def _pg_write_lock(ttl: int, wait: int, *, label: str = ""):
    """Acquire the pg-write mutex, fail-open. A Redis error or a wait-timeout logs
    and proceeds UNLOCKED rather than failing the task — correctness of the write
    never depends on the lock, only its contention behaviour does."""
    from ontoexplorer.modules.search.indexer import _get_redis

    lock = None
    acquired = False
    try:
        lock = _get_redis().lock(_PG_WRITE_LOCK, timeout=ttl, blocking_timeout=wait)
        acquired = bool(lock.acquire(blocking=True))
        if not acquired:
            log.warning("pg_write_lock_timeout", label=label, wait_s=wait)
    except Exception as exc:  # redis down / misconfigured — never block the task
        log.warning("pg_write_lock_error", label=label, error=str(exc))
        lock, acquired = None, False
    try:
        yield
    finally:
        if lock is not None and acquired:
            try:
                lock.release()
            except Exception:
                pass


@celery_app.task(name="ontoexplorer.beat_heartbeat")
def beat_heartbeat() -> None:
    """Write the current UTC timestamp to Redis so the admin health check can detect a dead beat."""
    from datetime import UTC, datetime
    import redis as redis_sync
    r = redis_sync.from_url(get_settings().redis_url, decode_responses=True)
    r.set("beat:heartbeat", datetime.now(UTC).isoformat(), ex=300)


@celery_app.task(name="ontoexplorer.refresh_public_stats")
def refresh_public_stats() -> dict:
    """Recompute the home-page public-stats cache off the request path.

    The cold recompute (5x SUNIONSTORE over ~1900 per-version sets to de-dup
    millions of IRIs) is several seconds; it used to land on the first home-page
    visit after each cache expiry. Running it here on a beat keeps the cache warm
    so /stats/public is always a fast cache read.
    """
    import asyncio

    from ontoexplorer.database import make_celery_db_session
    from ontoexplorer.modules.stats.public_stats import refresh_public_stats_cache

    async def _run() -> dict:
        async with make_celery_db_session()() as db:
            return await refresh_public_stats_cache(db)

    return asyncio.run(_run())


@celery_app.task(name="ontoexplorer.warm_federation_browse")
def warm_federation_browse() -> dict:
    """Pre-warm each enabled federated peer's browse page-1 + health cache.

    Selecting a federated catalogue (e.g. AgroPortal) in the /ontologies list browses
    its MOD-API collection; AgroPortal's cold fetch is ~5s. Warming page 1 (and the
    health probe the overview reads) into Redis within its TTL keeps the first click
    instant for everyone. No-op when federation is disabled or there are no peers;
    never fails on a peer (each is warmed independently)."""
    from ontoexplorer.database import make_celery_db_session
    from ontoexplorer.modules.federation.catalogues import warm_peer_browse
    from ontoexplorer.modules.federation.registry import effective_peers, get_managed_peers

    if not get_settings().federation_enabled:
        return {"status": "disabled"}

    async def _run() -> dict:
        async with make_celery_db_session()() as db:
            peers = effective_peers(await get_managed_peers(db))
        warmed: dict[str, str] = {}
        for p in peers:
            try:
                r = await warm_peer_browse(p)
                warmed[p.id] = r["browse_status"]
            except Exception as exc:  # a peer must never break the sweep
                log.warning("warm_federation_browse_peer_failed", peer=p.id, error=str(exc))
                warmed[p.id] = "error"
        return warmed

    try:
        warmed = asyncio.run(_run())
        log.info("warm_federation_browse_done", peers=len(warmed))
        return {"status": "done", "peers": warmed}
    except Exception as exc:
        log.error("warm_federation_browse_failed", error=str(exc))
        return {"status": "error", "error": str(exc)}


@celery_app.task(name="ontoexplorer.rollup_usage")
def rollup_usage() -> dict:
    """Flush today's + yesterday's Redis usage counters into usage_daily.

    Both days each run: yesterday is re-flushed to capture any hits recorded
    just before the UTC boundary. Upserts are absolute counts → idempotent.
    """
    try:
        from datetime import UTC, datetime, timedelta

        import redis as redis_sync

        from ontoexplorer.database import make_celery_db_session
        from ontoexplorer.modules.usage.rollup import flush_day

        r = redis_sync.from_url(get_settings().redis_url, decode_responses=True)
        now = datetime.now(UTC)
        days = [now.strftime("%Y%m%d"), (now - timedelta(days=1)).strftime("%Y%m%d")]

        async def _run() -> int:
            written = 0
            async with make_celery_db_session()() as db:
                for d in days:
                    written += await flush_day(db, r, d)
            return written

        n = asyncio.run(_run())
        log.info("rollup_usage_done", rows=n)
        return {"status": "done", "rows": n}
    except Exception as exc:
        log.error("rollup_usage_failed", error=str(exc))
        return {"status": "error", "error": str(exc)}


@celery_app.task(name="ontoexplorer.backup_usage_daily")
def backup_usage_daily() -> dict:
    """Snapshot the whole usage_daily table to MinIO as JSON (durability)."""
    try:
        from datetime import UTC, datetime

        from ontoexplorer.clients.minio import ensure_bucket, upload_bytes
        from ontoexplorer.database import make_celery_db_session
        from ontoexplorer.modules.usage.rollup import export_usage_daily

        async def _run() -> bytes:
            async with make_celery_db_session()() as db:
                return await export_usage_daily(db)

        blob = asyncio.run(_run())
        bucket = get_settings().minio_backups_bucket
        ensure_bucket(bucket)
        key = f"usage-backups/usage_daily_{datetime.now(UTC).strftime('%Y-%m-%d')}.json"
        upload_bytes(bucket, key, blob, content_type="application/json")
        log.info("backup_usage_daily_done", key=key, bytes=len(blob))
        return {"status": "done", "key": key, "bytes": len(blob)}
    except Exception as exc:
        log.error("backup_usage_daily_failed", error=str(exc))
        return {"status": "error", "error": str(exc)}


@celery_app.on_after_finalize.connect
def setup_signals(sender, **kwargs):
    from celery.signals import worker_ready
    worker_ready.connect(_reset_orphaned_jobs)


def _suppress_http_client_logs(sender=None, **kwargs):
    """Keep httpx/httpcore request-line logging off INFO on the worker.

    httpx logs the full request URL at INFO, and federation peers may carry an
    apikey_param key in it (harvest + gated ingestion downloads). Only these two
    loggers are touched; root logging is left alone.
    """
    import logging
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _connect_worker_process_init():
    from celery.signals import worker_process_init
    worker_process_init.connect(_suppress_http_client_logs)


_connect_worker_process_init()


INTERRUPTED_ERROR = "Interrupted: worker restarted"


def _reset_orphaned_jobs(sender=None, **kwargs):
    """Mark any jobs stuck in 'running' as failed — they were interrupted by a worker restart."""
    import asyncio
    from sqlalchemy import text
    from ontoexplorer.database import make_celery_db_session
    Session = make_celery_db_session()

    async def _reset():
        async with Session() as db:
            result = await db.execute(
                text("""
                    UPDATE jobs SET status='failed', finished_at=now(),
                        error=:error
                    WHERE status='running'
                    RETURNING id
                """),
                {"error": INTERRUPTED_ERROR},
            )
            ids = [r[0] for r in result.fetchall()]
            await db.commit()
            if ids:
                log.warning("orphaned_jobs_reset", count=len(ids), job_ids=ids)

    asyncio.run(_reset())



@celery_app.task(name="ontoexplorer.purge_version_artifacts", time_limit=600)
def purge_version_artifacts(ontology_id: str, version_id: str, minio_key: str | None = None) -> dict:
    """Erase one version's artifacts from every store outside Postgres.

    Deleting an ontology used to remove only its Postgres rows. The triples
    stayed in Oxigraph and remained anonymously queryable through
    /api/v1/sparql/content, the DCAT and PROV records stayed in the metadata store's shared
    catalogue graphs, and the uploaded file stayed in MinIO — so a "deleted"
    ontology was still fully readable, and a withdrawal request could not
    actually be honoured. `clients.oxigraph.delete_graph` existed the whole time
    and had no callers.

    Runs on the write queue because the API opens Oxigraph read-only; only
    worker-heavy holds the read-write handle.

    Best-effort per store: one unreachable backend must not strand the rest, so
    each step is attempted and failures are collected rather than raised.
    """
    import asyncio

    removed: dict[str, str] = {}

    def _step(name, fn):
        try:
            fn()
            removed[name] = "ok"
        except Exception as exc:
            removed[name] = f"failed: {exc}"
            log.warning("purge_step_failed", step=name, version_id=version_id, error=str(exc))

    from ontoexplorer.clients.oxigraph import delete_graph as _drop_content_graph

    _step("oxigraph_asserted", lambda: _drop_content_graph(ontology_id, version_id, inferred=False))
    _step("oxigraph_inferred", lambda: _drop_content_graph(ontology_id, version_id, inferred=True))

    def _drop_metadata():
        from ontoexplorer.modules.metadata.metadata_writer import delete_version_metadata
        asyncio.run(delete_version_metadata(ontology_id, version_id))

    _step("metadata_store", _drop_metadata)

    if minio_key:
        def _drop_object():
            from ontoexplorer.clients.minio import remove_object
            from ontoexplorer.config import get_settings as _gs
            remove_object(_gs().minio_ontologies_bucket, minio_key)

        _step("minio_object", _drop_object)

    def _drop_redis():
        # Delete this version's Redis keys by ENUMERATION, not a keyspace SCAN.
        # scan_iter(match=f"*{version_id}*") is O(total keyspace) — ~5.8M keys, ~40s
        # measured — because SCAN examines every key regardless of the match. The
        # keys are all known builders, so construct them directly (O(entities)): the
        # bulk per-entity `:iri:` hashes are enumerated from the type/individual sets
        # (which hold the IRIs), plus owl:Thing and the handful of fixed keys. Keys
        # carry a 30-day TTL, so a miss self-heals eventually — but NOTE: any NEW
        # per-version Redis key builder MUST be added here to free it promptly.
        # The one exception is terms_root (below), whose key embeds the running app
        # version and so is cleared by its per-version prefix scan, not reconstructed.
        from ontoexplorer.modules.search.indexer import (
            _get_redis, _iri_key, _type_key, _prefix_key, _individuals_key,
            _meta_key, _deprecated_key, _langs_key, _stats_cache_key,
        )
        from ontoexplorer.modules.owl_profile.cache import owl_profile_cache_key
        from ontoexplorer.modules.reuse.cache import reuse_cache_key
        from ontoexplorer.modules.search.coverage import coverage_cache_key
        _OWL_THING_IRI = "http://www.w3.org/2002/07/owl#Thing"
        _TYPES = ("class", "object_property", "data_property", "annotation_property", "individual", "concept")
        r = _get_redis()
        iris: set[str] = {_OWL_THING_IRI}
        for _t in _TYPES:
            iris |= set(r.smembers(_type_key(version_id, _t)))
        iris |= set(r.smembers(_individuals_key(version_id)))
        keys = [_iri_key(version_id, _iri) for _iri in iris]
        keys += [
            _prefix_key(version_id), _individuals_key(version_id), _meta_key(version_id),
            _deprecated_key(version_id), _langs_key(version_id), _stats_cache_key(version_id),
            *(_type_key(version_id, _t) for _t in _TYPES),
            f"embed:attempts:{version_id}",
            # Per-version API response caches (exact-key builders).
            owl_profile_cache_key(version_id), coverage_cache_key(version_id),
            reuse_cache_key(version_id),
        ]
        # UNLINK (non-blocking reclaim) in batches so one version-delete can't issue
        # a single multi-hundred-thousand-arg command.
        for _i in range(0, len(keys), 1000):
            _batch = keys[_i:_i + 1000]
            if _batch:
                r.unlink(*_batch)
        # terms_root cache is the one family we cannot reconstruct by key: its key
        # embeds the running app version and pagination variant
        # (`terms_root:{vid}:{app_version}:{type}:{limit}:…`). Drop every variant via
        # the canonical per-version prefix scan — the same one re-index already runs.
        from ontoexplorer.modules.hierarchy.roots import invalidate_root_cache
        invalidate_root_cache(r, version_id)

    _step("redis_index", _drop_redis)

    log.info("purged_version_artifacts", version_id=version_id, result=removed)
    return removed

@celery_app.task(name="ontoexplorer.detect_profile")
def detect_profile(version_id: str, ontology_id: str = "") -> dict:
    """Detect annotation profile from Oxigraph, write to DB, then enqueue indexing."""
    try:
        from ontoexplorer.database import make_celery_db_session
        from ontoexplorer.modules.profile.detector import run_detection

        async def _run():
            async with make_celery_db_session()() as db:
                await run_detection(db, version_id, ontology_id)

        asyncio.run(_run())
        log.info("detect_profile_done", version_id=version_id)
    except Exception as exc:
        log.error("detect_profile_failed", version_id=version_id, error=str(exc))
    finally:
        index_ontology.delay(version_id, ontology_id=ontology_id)
    return {"status": "done", "version_id": version_id}


@celery_app.task(name="ontoexplorer.detect_meta_profile")
def detect_meta_profile(version_id: str, ontology_id: str = "") -> dict:
    """Detect ontology-level metadata profile from Oxigraph and write to DB."""
    try:
        from ontoexplorer.database import make_celery_db_session
        from ontoexplorer.modules.meta_profile.detector import run_meta_detection

        async def _run():
            async with make_celery_db_session()() as db:
                await run_meta_detection(db, version_id, ontology_id)

        asyncio.run(_run())
        log.info("detect_meta_profile_done", version_id=version_id)
    except Exception as exc:
        log.error("detect_meta_profile_failed", version_id=version_id, error=str(exc))
    return {"status": "done", "version_id": version_id}


@celery_app.task(name="ontoexplorer.compute_diff", time_limit=300, soft_time_limit=270)
def compute_diff(version_from_id: str, version_to_id: str, ontology_id: str) -> dict:
    """Compute diff between two ontology versions and store results in the DB."""
    import uuid
    from ontoexplorer.database import make_celery_db_session

    async def _run() -> None:
        from sqlalchemy import select
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from ontoexplorer.models.db import OntologyDiff
        from ontoexplorer.modules.diff.compute import (
            collect_inferred_status,
            run_diff as _run_diff,
        )
        from ontoexplorer.clients.oxigraph import get_store

        async with make_celery_db_session()() as db:
            existing = await db.scalar(
                select(OntologyDiff).where(
                    OntologyDiff.version_from_id == version_from_id,
                    OntologyDiff.version_to_id == version_to_id,
                )
            )
            if existing and existing.status == "ready":
                return

            # Upsert pending row — ON CONFLICT DO NOTHING handles concurrent workers
            await db.execute(
                pg_insert(OntologyDiff)
                .values(
                    id=str(uuid.uuid4()),
                    ontology_id=ontology_id,
                    version_from_id=version_from_id,
                    version_to_id=version_to_id,
                    status="pending",
                )
                .on_conflict_do_nothing()
            )
            await db.commit()

            diff_row = await db.scalar(
                select(OntologyDiff).where(
                    OntologyDiff.version_from_id == version_from_id,
                    OntologyDiff.version_to_id == version_to_id,
                )
            )
            if diff_row is None:
                return  # should not happen, but guard

            try:
                store = get_store()
                # Pre-compute reasoning status in the async context so the
                # synchronous diff core never has to touch the DB itself.
                inferred_status = await collect_inferred_status(
                    db, version_from_id, version_to_id,
                )
                summary, diff_data = await asyncio.to_thread(
                    _run_diff, store, ontology_id, version_from_id, version_to_id,
                    inferred_status=inferred_status,
                )
                diff_row.summary = summary
                diff_row.diff_data = diff_data
                diff_row.status = "ready"
            except Exception as exc:
                diff_row.status = "failed"
                log.error("compute_diff_failed", from_vid=version_from_id,
                          to_vid=version_to_id, error=str(exc))
            await db.commit()

    try:
        asyncio.run(_run())
        log.info("compute_diff_done", from_vid=version_from_id, to_vid=version_to_id)
    except Exception as exc:
        log.error("compute_diff_task_error", error=str(exc))
        raise  # let Celery record the failure
    return {"status": "done"}


@celery_app.task(name="ontoexplorer.compute_ontology_comparison", time_limit=600)
def compute_ontology_comparison(version_from_id: str, version_to_id: str) -> dict:
    """Compute a cross-ontology comparison between two version IDs.

    Resolves each version's ontology_id from the DB, runs run_comparison,
    and persists results to the ontology_comparisons table.
    """
    import uuid
    from ontoexplorer.database import make_celery_db_session

    async def _run() -> None:
        from sqlalchemy import select
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from ontoexplorer.clients.oxigraph import get_store
        from ontoexplorer.models.db import OntologyComparison, OntologyVersion
        from ontoexplorer.modules.compare.compute import run_comparison as _run_comparison

        async with make_celery_db_session()() as db:
            from_ver = await db.scalar(
                select(OntologyVersion).where(OntologyVersion.id == version_from_id)
            )
            to_ver = await db.scalar(
                select(OntologyVersion).where(OntologyVersion.id == version_to_id)
            )
            if from_ver is None or to_ver is None:
                log.error(
                    "compute_ontology_comparison_missing_version",
                    from_vid=version_from_id, to_vid=version_to_id,
                )
                return

            existing = await db.scalar(
                select(OntologyComparison).where(
                    OntologyComparison.version_from_id == version_from_id,
                    OntologyComparison.version_to_id == version_to_id,
                )
            )
            if existing and existing.status == "ready":
                return

            await db.execute(
                pg_insert(OntologyComparison)
                .values(
                    id=str(uuid.uuid4()),
                    from_ontology_id=from_ver.ontology_id,
                    to_ontology_id=to_ver.ontology_id,
                    version_from_id=version_from_id,
                    version_to_id=version_to_id,
                    status="pending",
                )
                .on_conflict_do_nothing()
            )
            await db.commit()

            row = await db.scalar(
                select(OntologyComparison).where(
                    OntologyComparison.version_from_id == version_from_id,
                    OntologyComparison.version_to_id == version_to_id,
                )
            )
            if row is None:
                return  # should not happen, but guard

            try:
                store = get_store()
                from ontoexplorer.modules.diff.compute import collect_inferred_status
                inferred_status = await collect_inferred_status(
                    db, version_from_id, version_to_id,
                )
                summary, diff_data = await asyncio.to_thread(
                    _run_comparison,
                    store,
                    str(from_ver.ontology_id), version_from_id,
                    str(to_ver.ontology_id),   version_to_id,
                    inferred_status=inferred_status,
                )
                row.summary = summary
                row.diff_data = diff_data
                row.status = "ready"
            except Exception as exc:
                row.status = "failed"
                log.error(
                    "compute_ontology_comparison_failed",
                    from_vid=version_from_id, to_vid=version_to_id, error=str(exc),
                )
            await db.commit()

    try:
        asyncio.run(_run())
        log.info(
            "compute_ontology_comparison_done",
            from_vid=version_from_id, to_vid=version_to_id,
        )
    except Exception as exc:
        log.error("compute_ontology_comparison_task_error", error=str(exc))
        raise
    return {"status": "done"}


async def _ingest_tracked(request, job_id: str | None, session_factory):
    """Run the ingestion pipeline, mirroring its progress into the jobs table.

    The row is keyed by the Celery task id, so the `task_id` POST /ontologies
    hands back is exactly the id GET /jobs/{id} answers to. Without this, a
    submission that fails before the pipeline produces an OntologyVersion —
    unreachable IRI, source over the download cap, unparseable file — left no
    trace outside the worker log, and the caller saw a queued submission that
    simply never appeared.

    Each jobs update runs in its own session so it is unaffected by the state
    of the (possibly failed) ingestion transaction, and a tracking failure is
    logged rather than allowed to mask the real outcome.
    """
    from ontoexplorer.modules.ingestion.pipeline import OntologyAccessDenied, run_ingestion
    from ontoexplorer.modules.jobs import tracker

    async def _track(fn) -> None:
        if not job_id:
            return
        try:
            async with session_factory() as db:
                await fn(db)
        except Exception:
            log.exception("ingest_job_tracking_failed", job_id=job_id)

    await _track(lambda db: tracker.start_job(db, job_id, "ingestion",
                                              user_id=getattr(request, "owner_id", None)))
    try:
        async with session_factory() as db:
            result = await run_ingestion(db, request)
    except OntologyAccessDenied as exc:
        # Terminal: the uploader is not owner/admin/approved-maintainer of the
        # ontology this upload's IRI resolves to (version-injection guard). File a
        # maintainer request — in its own session, so it survives the rolled-back
        # ingest transaction — and fail the job with guidance.
        uid = getattr(request, "owner_id", None)
        oid = exc.ontology_id
        await _track(lambda db: _file_ontology_maintainer_request(db, uid, oid))
        msg = ("This ontology's IRI is already registered to another account. A "
               "maintainer request has been filed — the owner or an admin can grant "
               "you access, after which you can upload this version.")
        await _track(lambda db: tracker.mark_failed(db, job_id, msg))
        raise
    except Exception as exc:
        # Bind the text now: Python unbinds `exc` at the end of the except block,
        # so a lambda closing over it would be reading a name about to vanish.
        message = str(exc)[:1000]
        await _track(lambda db: tracker.mark_failed(db, job_id, message))
        raise
    await _track(lambda db: tracker.mark_done(db, job_id, version_id=result.version_id))
    return result


async def _file_ontology_maintainer_request(db, user_id: str | None, ontology_id: str | None) -> None:
    """Auto-file a pending 'ontology' maintainer request so a rejected uploader can
    be granted access. Deduped: no-op if they already maintain it or already have a
    pending request. Runs in its own session (survives the rolled-back ingest)."""
    if not user_id or not ontology_id:
        return
    from sqlalchemy import select as _select
    from ontoexplorer.models.db import MaintainerRequest, OntologyMaintainer
    already = (await db.execute(_select(OntologyMaintainer).where(
        OntologyMaintainer.user_id == user_id,
        OntologyMaintainer.ontology_id == ontology_id,
    ))).scalar_one_or_none()
    if already is not None:
        return
    pending = (await db.execute(_select(MaintainerRequest).where(
        MaintainerRequest.user_id == user_id,
        MaintainerRequest.request_type == "ontology",
        MaintainerRequest.ontology_id == ontology_id,
        MaintainerRequest.status == "pending",
    ))).scalar_one_or_none()
    if pending is not None:
        return
    db.add(MaintainerRequest(
        user_id=user_id, request_type="ontology", ontology_id=ontology_id,
        note="Auto-filed: you uploaded a version whose IRI is already registered to another account.",
    ))
    await db.commit()


@celery_app.task(bind=True, name="ontoexplorer.ingest_ontology", max_retries=3)
def ingest_ontology(
    self,
    *,
    iri: str | None = None,
    url: str | None = None,
    raw_bytes_hex: str | None = None,
    upload_key: str | None = None,
    filename: str | None = None,
    content_type: str | None = None,
    format: str | None = None,
    owner_id: str | None = None,
    groups: list[str] | None = None,
    reasoner: str | None = None,
    reasoner_profile_id: str | None = None,
    declared_license: str | None = None,
    source_catalogue: str | None = None,
    source_acronym: str | None = None,
) -> dict:
    """Celery task: run the full ingestion pipeline for one ontology submission."""
    from ontoexplorer.database import make_celery_db_session
    from ontoexplorer.modules.ingestion.format_detect import parse_format
    from ontoexplorer.modules.ingestion.pipeline import IngestionRequest

    # File uploads are staged in MinIO and referenced by key (see submit_ontology),
    # so the bytes never travel through the broker. Fall back to the legacy
    # inline-hex path for backward compatibility.
    from ontoexplorer.modules.ingestion.pipeline import EmptyIngest, OntologyAccessDenied
    from ontoexplorer.modules.ingestion.lossy_owlxml import LossyOwlXmlIngest

    if upload_key:
        from ontoexplorer.modules.storage.minio_client import fetch_staged_upload
        raw_bytes = fetch_staged_upload(upload_key)
    else:
        raw_bytes = bytes.fromhex(raw_bytes_hex) if raw_bytes_hex else None
    # Celery args are JSON, so the format arrives as a string; the API has
    # already validated it, and re-parsing here keeps the task callable directly.
    request = IngestionRequest(
        iri=iri, url=url, raw_bytes=raw_bytes,
        filename=filename, content_type=content_type, format=parse_format(format),
        owner_id=owner_id, groups=groups or [],
        # Auto-sync, inbound and discovery ingests name no reasoner.
        reasoner=reasoner or get_settings().default_reasoner,
        reasoner_profile_id=reasoner_profile_id,
        declared_license=declared_license,
        source_catalogue=source_catalogue,
        source_acronym=source_acronym,
    )

    session_factory = make_celery_db_session()

    async def _run():
        return await _ingest_tracked(request, self.request.id, session_factory)

    try:
        result = asyncio.run(_run())
        if upload_key:
            # Ingestion stored the file under the ontologies bucket; drop the
            # staging copy. Only on success — retries re-fetch the same key.
            from ontoexplorer.modules.storage.minio_client import delete_staged_upload
            delete_staged_upload(upload_key)
        return {
            "ontology_id": result.ontology_id,
            "version_id": result.version_id,
            "sha256": result.sha256,
            "format": result.format.value,
            "triple_count": result.triple_count,
            "is_duplicate": result.is_duplicate,
            "warnings": result.warnings,
        }
    except (OntologyAccessDenied, LossyOwlXmlIngest, EmptyIngest):
        # Terminal, not transient: a permission rejection (version-injection guard),
        # a structurally-lossy OWL/XML-flatten source (#311), or a fetch that parsed
        # to zero triples all re-reject on every retry. The job is already marked
        # failed with guidance in _ingest_tracked; don't retry. Re-raise so the task
        # ends in FAILURE.
        raise
    except Exception as exc:
        log.exception("ingestion_task_failed", error=str(exc))
        raise self.retry(exc=exc, countdown=60) from exc


@celery_app.task(bind=True, name="ontoexplorer.reason_ontology", max_retries=2)
def reason_ontology(self, version_id: str, user_id: str | None = None) -> dict:
    """
    Run OWL-EL classification for an ingested ontology version.

    Steps:
    1. Fetch asserted triples from Oxigraph named graph
    2. POST to ELK reasoning service
    3. Store inferred triples in Oxigraph under :inferred named graph
    4. Update job status in Postgres
    5. Deliver reasoning.completed / reasoning.failed webhook
    """
    import time
    from ontoexplorer.database import make_celery_db_session

    # Set by the broker when an earlier delivery of this same message was never acked.
    redelivered = bool((self.request.delivery_info or {}).get("redelivered"))

    async def _run():
        async with make_celery_db_session()() as db:
            return await _run_reasoning(db, version_id, user_id=user_id,
                                        redelivered=redelivered)

    t0 = time.monotonic()
    try:
        result = asyncio.run(_run())
        elapsed = time.monotonic() - t0
        from ontoexplorer import metrics
        metrics.reasoning_jobs_total.labels(status="completed").inc()
        metrics.reasoning_duration_seconds.observe(elapsed)
        log.info("reasoning_complete", version_id=version_id,
                 inferred_count=result["inferred_count"], duration_s=round(elapsed, 2))
        return result
    except Exception as exc:
        from ontoexplorer import metrics
        metrics.reasoning_jobs_total.labels(status="failed").inc()
        log.error("reasoning_failed", version_id=version_id, error=str(exc))
        # Deterministic failures shouldn't retry — retrying just re-runs the same
        # doomed classification. TimeoutError = the ontology is too large/hard for
        # this reasoner within reasoner_service_timeout; ReasoningFailed = the
        # reasoner-service recorded a backend crash/OOM/unsupported-axiom/timeout
        # error. Both fail fast (the job row is already marked failed by
        # _run_reasoning). Other errors may be transient (worker/service blip) and
        # still retry.
        from ontoexplorer.clients.reasoning import ReasoningFailed
        if isinstance(exc, (TimeoutError, ReasoningFailed)):
            raise
        raise self.retry(exc=exc, countdown=120) from exc


async def _interrupted_reason_runs(db, version_id: str) -> int:
    """How many reason runs of this version were interrupted since one last succeeded."""
    from sqlalchemy import func, select

    from ontoexplorer.models.db import Job

    of_version = (Job.version_id == version_id, Job.type == "reason")
    last_done = (await db.execute(
        select(func.max(Job.created_at)).where(*of_version, Job.status == "done")
    )).scalar()
    query = select(func.count()).select_from(Job).where(
        *of_version, Job.status == "failed", Job.error == INTERRUPTED_ERROR)
    if last_done is not None:
        query = query.where(Job.created_at > last_done)
    return (await db.execute(query)).scalar_one()


async def _run_reasoning(db, version_id: str, user_id: str | None = None,
                         redelivered: bool = False) -> dict:
    """Async body of the reasoning task.

    ``redelivered`` marks a message whose earlier delivery died with its worker.
    Such a job is refused once it has been interrupted too often: raising acks the
    message, which ends the kill-and-redeliver loop.
    """
    from sqlalchemy import select

    from ontoexplorer.models.db import OntologyVersion
    from ontoexplorer.modules.jobs import tracker

    # Look up the version so we have ontology_id
    result = await db.execute(select(OntologyVersion).where(OntologyVersion.id == version_id))
    version = result.scalar_one_or_none()
    if not version:
        raise ValueError(f"OntologyVersion {version_id} not found")

    ontology_id = version.ontology_id

    # Create / mark job as running
    job = await tracker.create_job(db, version_id=version_id, job_type="reason",
                                   user_id=user_id)
    await tracker.mark_running(db, job.id)

    try:
        if redelivered:
            interrupted = await _interrupted_reason_runs(db, version_id)
            if interrupted >= get_settings().reason_max_interruptions:
                from ontoexplorer.clients.reasoning import ReasoningFailed
                raise ReasoningFailed(
                    f"Not retried: the worker was killed during {interrupted} earlier runs, "
                    "probably out of memory. Request reasoning again to force a new run.")
        return await _reason_and_persist(db, version, version_id, ontology_id, job.id)
    except Exception as exc:
        # Mark this attempt failed so a crash/timeout doesn't leave a zombie
        # 'running' row (e.g. classify_v2 TimeoutError on very large ontologies
        # such as GO). The outer task may still retry; each attempt then ends
        # 'failed' rather than lingering forever as 'running'.
        try:
            await tracker.mark_failed(db, job.id, str(exc)[:1000])
        except Exception:
            log.exception("reason_mark_failed_failed", version_id=version_id)
        raise


def _is_timeout_failure(exc: Exception) -> bool:
    """True if a reasoner-service failure denotes a TIMEOUT (the full tableau
    exceeded a deadline) rather than a parse/backend crash.

    The reasoner-service reports its own inner deadline as HTTP 500
    'Classification failed: classification timed out after Ns', which surfaces to
    the task as ``ReasoningFailed`` — indistinguishable *by type* from a crash
    (also ReasoningFailed) — so we match the message. Kept deliberately narrow:
    only a timeout signature qualifies. A real parse/backend crash
    ('classifier process exited N', 'invalid annotation', punning/restriction
    errors, …) does NOT — EL saturation shares the same parser and would just
    fail again, so retrying it would waste a run and mask the real error.

    Used to broaden the EL-saturation fallback beyond ``TimeoutError`` (the
    client-side give-up at reasoner_service_timeout) to also cover the
    service-internal deadline, which previously stranded ontologies the tableau
    can't finish but EL closure can (e.g. intervals: 82 classes, full DL times
    out at 3300s, EL completes in ~0.1s).
    """
    msg = str(exc).lower()
    return "timed out" in msg or "timeout" in msg or "did not complete within" in msg


def _rustdl_fallback(exc: Exception, *, reasoner: str, saturation_only: bool) -> str:
    """Decide how to recover a failed rustdl classification.

    Returns one of:
      ``'raise'`` — do not retry (a non-rustdl reasoner, or we are already in a
                    fallback run);
      ``'el'``    — a timeout: retry rustdl in EL saturation (sound, complete for
                    EL ontologies);
      ``'km'``    — a genuine crash (usually rustdl's horned-owl RDF/XML reader
                    choking): retry with km, whose independent RDF/XML reader is
                    faithful (km >= v1.9.2) and which is a sound DL reasoner.

    A crash used to be re-raised, because EL saturation shares rustdl's parser and
    would fail the same way. km parses independently, so it is the right recovery
    for the RDF/XML read crashes that dominate classification failures.
    """
    from ontoexplorer.clients import reasoning as _rc
    if reasoner != "rustdl" or saturation_only:
        return "raise"
    if isinstance(exc, _rc.ReasoningFailed) and not _is_timeout_failure(exc):
        return "km"
    return "el"


def _km_fallback_next(exc: Exception) -> str:
    """After the km fallback ALSO fails, decide the next step.

    Returns:
      ``'robot'`` — a parse/validity failure: the ontology is non-conformant for
                    BOTH Rust readers (horned-owl). ROBOT's OWL-API loads it
                    leniently (dropping unparseable triples) and hands clean OWL
                    back to rustdl, which then classifies it DL-complete.
      ``'raise'`` — a timeout: a scale problem no parser fixes. Give up and
                    surface the original rustdl error.
    """
    if isinstance(exc, TimeoutError) or _is_timeout_failure(exc):
        return "raise"
    return "robot"


def _named_classes_in_store(ontology_id: str, version_id: str) -> set[str]:
    """Every named class declared in a version's asserted graph.

    Read from Oxigraph rather than the Redis search index so the inferred
    hierarchy does not depend on indexing having already run. Blank nodes are
    excluded: anonymous class expressions are not navigable tree nodes.
    """
    from ontoexplorer.clients.oxigraph import graph_iri, sparql_query

    g = graph_iri(ontology_id, version_id)
    try:
        solutions = sparql_query(f"""
            SELECT DISTINCT ?c FROM <{g}> WHERE {{
                {{ ?c a <http://www.w3.org/2002/07/owl#Class> }}
                UNION {{ ?c a <http://www.w3.org/2000/01/rdf-schema#Class> }}
                FILTER(isIRI(?c))
            }}
        """)
        return {row["c"].value for row in solutions}
    except Exception as exc:
        # Best-effort: the Redis union below still covers the common case.
        log.warning("named_class_lookup_failed", version_id=version_id, error=str(exc))
        return set()


async def _classify_with_fallbacks(classify, *, reasoner: str, params: dict,
                                   version_id: str) -> tuple[dict, dict]:
    """Classify with ``reasoner`` and recover from failures.

    ``classify(params, reasoner)`` runs one classification and returns its result.
    Returns ``(classification, markers)``; the markers go into ``reason_repairs`` and
    say which fallback produced the result (see ``reasoning.classified_by``).

    km runs first when it is the version's reasoner. Its answer is kept when complete.
    If km fails or gives an incomplete answer, rustdl runs with its own fallbacks. If
    rustdl then fails too, an incomplete km answer is better than none.
    """
    from ontoexplorer.clients.reasoning import ReasoningFailed

    # A profile that forces another km route asks for that route, not for any answer.
    if reasoner != "km" or (params.get("route") or "auto") != "auto":
        return await _classify_rustdl_chain(
            classify, reasoner=reasoner, params=params, version_id=version_id)

    km_partial, km_error = None, None
    try:
        km_result = await classify(params, "km")
        if km_result.get("complete") is not False:
            return km_result, {}
        km_partial = km_result
        log.warning("reasoning_km_incomplete", version_id=version_id,
                    repairs=km_result.get("repairs"))
    except (TimeoutError, ReasoningFailed) as exc:
        km_error = exc
        log.warning("reasoning_km_failed", version_id=version_id, error=str(exc)[:200])

    try:
        classification, markers = await _classify_rustdl_chain(
            classify, reasoner="rustdl", params={}, version_id=version_id,
            km_tried=True, km_error=km_error)
    except (TimeoutError, ReasoningFailed) as exc:
        if km_partial is None:
            raise
        log.warning("reasoning_km_partial_kept", version_id=version_id, error=str(exc)[:200])
        return km_partial, {}
    return classification, {**markers, "rustdl_fallback": 1}


async def _classify_rustdl_chain(classify, *, reasoner: str, params: dict, version_id: str,
                                 km_tried: bool = False, km_error: Exception | None = None,
                                 ) -> tuple[dict, dict]:
    """One run of ``reasoner``; if that is rustdl and it fails, its fallbacks.

    ``km_tried`` and ``km_error`` describe a km run that came before, so that a rustdl
    crash does not start the same km run again.
    """
    from ontoexplorer.clients.reasoning import ReasoningFailed

    try:
        return await classify(params, reasoner), {}
    except (TimeoutError, ReasoningFailed) as exc:
        # rustdl's full SROIQ tableau times out on some ontologies (EL saturation
        # recovers those: sound, complete for EL), and its horned-owl RDF/XML reader
        # crashes on others (km's independent reader recovers those). Both reach us as
        # TimeoutError or ReasoningFailed; the message discriminates.
        plan = _rustdl_fallback(
            exc, reasoner=reasoner, saturation_only=bool(params.get("saturation_only")))
        if plan == "raise":
            raise
        if plan == "el":
            log.warning("reasoning_el_fallback", version_id=version_id, error=str(exc)[:200])
            # May raise again -> genuine failure.
            result = await classify({**params, "saturation_only": True}, reasoner)
            _require_complete(result, "EL saturation", version_id)
            return result, {"el_saturation": 1}

        # Genuine rustdl crash (usually RDF/XML parsing).
        if not km_tried:
            log.warning("reasoning_km_fallback", version_id=version_id, error=str(exc)[:200])
            try:
                result = await classify(params, "km")
            except (TimeoutError, ReasoningFailed) as km_exc:
                km_error = km_exc
            else:
                _require_complete(result, "km", version_id)
                return result, {"km_fallback": 1}
        # km failed too. A TIMEOUT is a scale problem no parser fixes, so give up. A
        # parse/validity failure means the ontology is non-conformant for BOTH Rust
        # readers (horned-owl): ROBOT's OWL-API loads it leniently (dropping the
        # unparseable triples) and hands clean OWL back to rustdl. Last resort; if ROBOT
        # also fails, surface the ORIGINAL rustdl error, not km's or ROBOT's.
        if km_error is not None and _km_fallback_next(km_error) == "raise":
            raise exc
        log.warning("reasoning_robot_fallback", version_id=version_id,
                    error=str(km_error or exc)[:200])
        try:
            result = await classify(params, "robot")
        except (TimeoutError, ReasoningFailed):
            raise exc
        _require_complete(result, "robot", version_id)
        return result, {"robot_fallback": 1}


def _require_complete(classification: dict, fallback: str, version_id: str) -> None:
    """A fallback must not trade a failure for a silently partial hierarchy: fail, so
    the job is visibly unclassified instead."""
    from ontoexplorer.clients.reasoning import ReasoningFailed
    if classification.get("complete") is False:
        raise ReasoningFailed(
            f"{fallback} fallback did not complete for {version_id} (partial result)")


async def _reason_and_persist(db, version, version_id: str, ontology_id: str, job_id: str) -> dict:
    """Classify the asserted graph, persist inferred triples, and mark the job done.

    Split out from _run_reasoning so its caller can mark the job 'failed' on any
    exception instead of leaving it 'running'.
    """
    from ontoexplorer.clients import reasoning as reasoning_client
    from ontoexplorer.clients.oxigraph import fetch_graph_ntriples, get_store, graph_iri
    from ontoexplorer.modules.jobs import tracker
    from ontoexplorer.modules.webhooks.delivery import broadcast_event

    # Fetch asserted triples from Oxigraph, already serialized as N-Triples.
    asserted_nt = fetch_graph_ntriples(ontology_id, version_id)
    if not asserted_nt:
        log.warning("reasoning_empty_graph", version_id=version_id,
                    graph=graph_iri(ontology_id, version_id))

    # Resolve the version's reasoner profile (reference-binding) into the effective
    # parameter dict passed to the reasoner. EL saturation is not chosen from the OWL
    # profile: on the 394 EL-profile versions, full rustdl always finished, took no
    # longer, and found unsatisfiable classes in two of them that EL saturation missed.
    from sqlalchemy import select as _select
    from ontoexplorer.models.db import Job, ReasonerProfile
    params: dict = {}
    if version.reasoner_profile_id:
        prof = (await db.execute(
            _select(ReasonerProfile).where(ReasonerProfile.id == version.reasoner_profile_id)
        )).scalar_one_or_none()
        if prof:
            params = dict(prof.params or {})

    # Record the effective run on the job for provenance (reference-binding
    # resolves params at run time, so snapshot what was actually used).
    from sqlalchemy import update as _update
    await db.execute(_update(Job).where(Job.id == job_id).values(
        meta={"reasoner": version.reasoner, "params": params,
              "profile_id": version.reasoner_profile_id}))
    await db.commit()
    log.info("reasoning_params", version_id=version_id, reasoner=version.reasoner,
             params=params, profile_id=version.reasoner_profile_id)

    import httpx as _httpx
    from ontoexplorer.config import get_settings as _get_settings

    async def _classify(p: dict, r: str) -> dict:
        await reasoning_client.classify_v2(
            asserted_nt, version_id, reasoner=r, params=p, force=True
        )
        # Fetch the full classification result for Oxigraph persistence.
        async with _httpx.AsyncClient(timeout=reasoning_client.RESULT_TIMEOUT_S) as client:
            resp = await client.get(
                f"{_get_settings().reasoner_service_url}/classify/{version_id}?reasoner={r}"
            )
            resp.raise_for_status()
        return resp.json()

    classification, markers = await _classify_with_fallbacks(
        _classify, reasoner=version.reasoner, params=params, version_id=version_id)

    # Record the input repairs the reasoner applied to parse this version
    # (stripped ontology-node types, injected class declarations, …) as version
    # metadata, so the fact that the published ontology was patched to reason is
    # visible to curators. {} = reasoned with nothing to repair. Flushed by the
    # mark_done commit below. Older reasoner builds omit `repairs` → {}.
    # The markers say which fallback produced the result, so curators can see that a
    # hierarchy came from another reasoner, from EL closure, or from a repaired parse.
    version.reason_repairs = {**(classification.get("repairs") or {}), **markers}
    # A partial result (e.g. rustdl's global timeout) is sound but misses links. Keep
    # it, visibly flagged: replacing it with EL saturation could lose non-EL links.
    if classification.get("complete") is False:
        log.warning("reasoning_partial_result", version_id=version_id,
                    reasoner=version.reasoner)
        version.reason_repairs = {**version.reason_repairs, "partial": 1}
    # The reasoner gave up on the consistency check. The links are still valid, but the
    # ontology may be inconsistent. `complete` does not cover this.
    if classification.get("consistency_undetermined"):
        log.warning("reasoning_consistency_undetermined", version_id=version_id,
                    reasoner=version.reasoner)
        version.reason_repairs = {**version.reason_repairs, "consistency_undetermined": 1}
    # Every class unsatisfiable: almost always an inconsistent ontology. There are no
    # useful links to store, so say why instead of reporting a silent success.
    unsatisfiable = set(classification.get("unsatisfiable") or ())
    if unsatisfiable and len(unsatisfiable) >= classification.get("class_count", float("inf")):
        log.warning("reasoning_all_unsatisfiable", version_id=version_id,
                    reasoner=version.reasoner, classes=len(unsatisfiable))
        version.reason_repairs = {**version.reason_repairs, "all_unsatisfiable": 1}

    # Build inferred N-Triples from superclasses index
    inferred_nt_lines = []
    for sub, supers in classification.get("superclasses", {}).items():
        for sup in supers:
            inferred_nt_lines.append(
                f"<{sub}> <http://www.w3.org/2000/01/rdf-schema#subClassOf> <{sup}> ."
            )
    inferred_nt = "\n".join(inferred_nt_lines).encode()
    inferred_count = len(inferred_nt_lines)

    # Load inferred triples into Oxigraph under :inferred named graph
    inferred_iri = graph_iri(ontology_id, version_id, inferred=True)
    if inferred_nt.strip():
        from ontoexplorer.clients.oxigraph import _http_load_graph, _http_write_endpoint
        _ep = _http_write_endpoint()
        if _ep:
            # Server owns the volume: replace the inferred graph over HTTP.
            _http_load_graph(_ep, inferred_iri, inferred_nt, "application/n-triples", replace=True)
        else:
            import io as _io
            store = get_store()
            inferred_named = pyoxigraph.NamedNode(inferred_iri)
            store.remove_graph(inferred_named)
            store.add_graph(inferred_named)
            store.bulk_load(
                _io.BytesIO(inferred_nt),
                "application/n-triples",
                to_graph=inferred_named,
            )
    else:
        # Nothing inferred this time: drop the links left by an earlier run.
        from ontoexplorer.clients.oxigraph import delete_graph
        delete_graph(ontology_id, version_id, inferred=True)

    # Materialise the inferred hierarchy for the navigation tree. Deriving it
    # per request meant fetching and parsing the whole classification (12 s on
    # DRON) and reducing 771,507 classes to direct parents (1 s) to return two
    # terms. Best-effort: /inferred-children falls back for versions with no
    # inferred edges. Scoped to the 'inferred' kind so it cannot clear the
    # asserted edges, which indexing writes concurrently on another queue.
    try:
        import time as _t
        from ontoexplorer.modules.hierarchy.edges import (
            INFERRED_KIND,
            reduce_direct_inferred,
            replace_edges,
            replace_inferred_roots,
        )

        _t0 = _t.monotonic()
        # Not get_classification(): its in-process cache kept every result in the
        # worker's memory and could return the previous run's result.
        _c = classification
        # Union in every named class: EL reasoners omit classes with no
        # non-trivial subsumptions, and those are exactly the top-level classes
        # that must still appear as inferred roots.
        _all = set(_c.get("direct_superclasses", {})) | set(_c.get("superclasses", {}))
        for _parents in _c.get("direct_superclasses", {}).values():
            _all.update(_parents)
        for _parents in _c.get("superclasses", {}).values():
            _all.update(_parents)
        # The named classes come from the RDF store, not from the Redis type
        # set alone. Redis is written by indexing, which the pipeline queues
        # *after* reasoning (step 9 vs step 8) and on a different queue, so
        # reasoning routinely wins the race and reads an empty set. When that
        # happened, `_all` held only the classes the reasoner mentioned, and
        # every class with no non-trivial subsumption silently vanished from
        # the inferred tree -- e.g. SKOS lost skos:Concept and
        # skos:ConceptScheme, keeping only skos:Collection.
        #
        # entity_index stays in the union: it is authoritative once indexing has
        # run, and covers anything indexing derives that a plain type assertion
        # does not (#242 Stage 2 — was the Redis type:class set). Classes actually
        # declared in this ontology (owl:Class / rdfs:Class) — exactly the
        # entity_index node set. These are the only navigable tree nodes; external
        # classes the ontology merely references as inferred superclasses must not
        # become inferred roots (they render as nothing and orphan their native
        # subtree — see issue #180).
        from sqlalchemy import select as _select
        from ontoexplorer.models.db import EntityIndex as _EI
        _ei_classes = {
            row[0] for row in (await db.execute(
                _select(_EI.iri).where(_EI.version_id == version_id, _EI.type == "class")
            )).all()
        }
        _declared = _named_classes_in_store(str(version.ontology_id), version_id) | _ei_classes
        _all |= _declared
        _edges, _roots = reduce_direct_inferred(
            _c.get("direct_superclasses", {}), _c.get("superclasses", {}),
            _c.get("unsatisfiable", []), _all, declared_classes=_declared,
        )
        await replace_edges(db, version_id, _edges, kinds=(INFERRED_KIND,))
        await replace_inferred_roots(db, version_id, _roots)
        log.info("inferred_hierarchy_materialised", version_id=version_id,
                 edges=len(_edges), roots=len(_roots),
                 duration_s=round(_t.monotonic() - _t0, 2))
    except Exception as exc:
        log.warning("inferred_hierarchy_failed", version_id=version_id, error=str(exc))

    # Update job status
    await tracker.mark_done(db, job_id)

    # Fire webhook
    await broadcast_event(db, "reasoning.completed", {
        "version_id": version_id,
        "ontology_id": ontology_id,
        "inferred_axiom_count": inferred_count,
    }, ontology_id=ontology_id)

    # Re-queue any diffs whose inferred half is stale for this version.
    try:
        await _requeue_stale_diffs_for_version(db, version_id)
    except Exception:
        log.exception("requeue_stale_diffs_failed", version_id=version_id)
        # Don't fail the reasoning task — the beat safety net will catch missed
        # re-queues.

    return {"version_id": version_id, "inferred_count": inferred_count}


async def _requeue_stale_diffs_for_version(db, version_id: str) -> None:
    """Re-queue compute_diff / compute_ontology_comparison for any row whose
    stored inferred_status for this version isn't 'ready'.

    Covers both OntologyDiff (intra-ontology version diff) and OntologyComparison
    (cross-ontology comparison; includes same-ontology version comparisons from /compare).
    """
    from sqlalchemy import or_, select
    from ontoexplorer.models.db import OntologyComparison, OntologyDiff

    diffs = (await db.execute(
        select(OntologyDiff).where(
            or_(
                OntologyDiff.version_from_id == version_id,
                OntologyDiff.version_to_id == version_id,
            ),
            OntologyDiff.status == "ready",
        )
    )).scalars().all()
    for row in diffs:
        inferred_status = (row.summary or {}).get("inferred_status", {})
        side = "from_version" if row.version_from_id == version_id else "to_version"
        if inferred_status.get(side) == "ready":
            continue
        log.info(
            "requeuing_stale_diff",
            diff_id=row.id,
            version_id=version_id,
            side=side,
            current_status=inferred_status.get(side),
        )
        compute_diff.delay(row.version_from_id, row.version_to_id, row.ontology_id)

    comparisons = (await db.execute(
        select(OntologyComparison).where(
            or_(
                OntologyComparison.version_from_id == version_id,
                OntologyComparison.version_to_id == version_id,
            ),
            OntologyComparison.status == "ready",
        )
    )).scalars().all()
    for row in comparisons:
        inferred_status = (row.summary or {}).get("inferred_status", {})
        side = "from_version" if row.version_from_id == version_id else "to_version"
        if inferred_status.get(side) == "ready":
            continue
        log.info(
            "requeuing_stale_comparison",
            comparison_id=row.id,
            version_id=version_id,
            side=side,
            current_status=inferred_status.get(side),
        )
        compute_ontology_comparison.delay(row.version_from_id, row.version_to_id)


@celery_app.task(name="ontoexplorer.load_imports", bind=True, max_retries=1)
def load_imports(self, version_id: str, ontology_id: str) -> dict:
    """
    Load all resolved owl:imports for a version into Oxigraph (backfill task).

    Safe to re-run: appends triples without clearing the named graph, so it is
    idempotent if the same triples are already present (Oxigraph deduplicates).
    """
    async def _run():
        from sqlalchemy import select
        from ontoexplorer.clients.oxigraph import append_bytes_to_graph
        from ontoexplorer.database import make_celery_db_session
        from ontoexplorer.models.db import OntologyImport
        from ontoexplorer.modules.storage.minio_client import get_import_bytes

        loaded = 0
        async with make_celery_db_session()() as db:
            result = await db.execute(
                select(OntologyImport).where(OntologyImport.version_id == version_id)
            )
            imports = result.scalars().all()

        for imp in imports:
            if not imp.resolved_minio_key:
                continue
            try:
                data, ext = get_import_bytes(imp.resolved_minio_key)
                append_bytes_to_graph(ontology_id, version_id, data, ext)
                loaded += 1
                log.info("import_loaded", version_id=version_id, iri=imp.import_iri)
            except Exception as exc:
                log.warning("import_load_failed", version_id=version_id,
                            iri=imp.import_iri, error=str(exc))

        return {"version_id": version_id, "imports_loaded": loaded}

    try:
        return asyncio.run(_run())
    except Exception as exc:
        log.error("load_imports_failed", version_id=version_id, error=str(exc))
        raise self.retry(exc=exc, countdown=30)


@celery_app.task(name="ontoexplorer.index_ontology", bind=True, max_retries=2)
def index_ontology(self, version_id: str, ontology_id: str = "") -> dict:
    """Build the Redis entity search index for a version and mark it ready."""
    log.info("index_ontology_start", version_id=version_id)
    try:
        from ontoexplorer.database import make_celery_db_session
        from ontoexplorer.modules.profile.detector import load_profile

        # Derive ontology_id from the version when the caller omitted it. Passing
        # ontology_id="" makes populate_entity_index insert rows with an empty
        # ontology_id → an entity_index FK violation that is only caught and logged
        # as a WARNING (entity_index_populate_failed), so the task looks fine but
        # writes 0 search rows. reason_ontology derives it from the version; do the
        # same here so callers can't trip that silent-failure trap.
        async def _fetch_profile_and_oid():
            async with make_celery_db_session()() as db:
                prof = await load_profile(db, version_id)
                from sqlalchemy import select as _sel
                from ontoexplorer.models.db import OntologyVersion as _OV
                oid = ontology_id
                if not oid:
                    _row = (
                        await db.execute(_sel(_OV.ontology_id).where(_OV.id == version_id))
                    ).first()
                    oid = _row.ontology_id if _row else ""
                # Registered self-IRI → the most-trusted host-identity signal for
                # native-term detection (coverage R5/R6). Falls back cleanly to ""
                # when absent, leaving the store-detected IRI as the only signal.
                reg_iri = ""
                if oid:
                    from ontoexplorer.models.db import Ontology as _O
                    _orow = (
                        await db.execute(_sel(_O.iri).where(_O.id == oid))
                    ).first()
                    reg_iri = (_orow.iri if _orow else "") or ""
                return prof, oid, reg_iri

        profile, ontology_id, registered_iri = asyncio.run(_fetch_profile_and_oid())
        if not ontology_id:
            log.warning("index_ontology_missing_ontology_id", version_id=version_id)
        import time as _phase_t
        from ontoexplorer.modules.search.indexer import build_index
        _bt = _phase_t.monotonic()
        stats = build_index(version_id, ontology_id, profile=profile,
                            registered_iri=registered_iri)
        # Per-phase timing so a slow re-index shows where it goes (build_index vs
        # entity_index vs hierarchy vs owl-profile) without guessing (#185).
        log.info("build_index_done", version_id=version_id,
                 duration_s=round(_phase_t.monotonic() - _bt, 2))

        # Mirror the asserted hierarchy so the navigation tree is served from
        # SQL rather than re-deriving roots from the whole graph on every cache
        # miss. Runs before entity_index so the child set can be written there
        # as is_root. Best-effort: list_terms falls back to SPARQL for any
        # version with no edge rows.
        _non_roots: set[str] | None = None
        try:
            import time as _t
            from ontoexplorer.clients.oxigraph import get_store, graph_iri
            from ontoexplorer.database import make_celery_db_session as _mk
            from ontoexplorer.modules.hierarchy.edges import (
                extract_edges,
                non_root_iris,
                replace_edges,
            )

            _t0 = _t.monotonic()
            _edges = extract_edges(get_store(), graph_iri(ontology_id, version_id))
            _non_roots = non_root_iris(_edges)

            async def _store_edges():
                async with _mk()() as _db:
                    return await replace_edges(_db, version_id, _edges)

            _n = asyncio.run(_store_edges())
            _edges_ready = _n > 0
            log.info("hierarchy_edges_populated", version_id=version_id, edges=_n,
                     duration_s=round(_t.monotonic() - _t0, 2))
        except Exception as exc:
            _edges_ready = False
            log.warning("hierarchy_edges_failed", version_id=version_id, error=str(exc))

        # Mirror the Redis index into Postgres `entity_index` for the SQL-backed
        # /search path. Best-effort: keyword search falls back to Redis if this fails.
        try:
            from ontoexplorer.modules.search.pg_indexer import populate_entity_index_sync
            _et = _phase_t.monotonic()
            # Serialize against concurrent embed writes (#185). Held across the whole
            # write (a single DELETE+bulk-insert txn, ~38-120s); ttl comfortably
            # exceeds that, and a stuck lock fails open after `wait`.
            with _pg_write_lock(ttl=600, wait=600, label="entity_index"):
                # Populate entity_index DIRECTLY from build_index's in-memory output
                # (#242 Workstream B) instead of pg_indexer re-reading the Redis
                # hashes/sets — same records, so the rows are identical.
                pg_rows = populate_entity_index_sync(
                    version_id, ontology_id, _non_roots,
                    entities_in=stats.entities,
                    deprecated_in=stats.deprecated,
                    individuals_in=stats.individuals)
            # Release the per-entity dicts now the rows are written — they can be
            # ~1 GB on the largest ontologies and aren't needed past this point.
            stats.entities = stats.deprecated = stats.individuals = None
            log.info("entity_index_populated", version_id=version_id, rows=pg_rows,
                     duration_s=round(_phase_t.monotonic() - _et, 2))
        except Exception as exc:
            log.warning("entity_index_populate_failed", version_id=version_id, error=str(exc))

        # OWL 2 profile classification (EL/QL/RL/DL) via the native horned-profile
        # checker over the stored ontology file. Runs here — not in build_index —
        # for the async DB + object-store access, and best-effort so a parse
        # failure never blocks the version reaching "ready". No class-count gate:
        # horned-profile is fast at every size (#149).
        try:
            import json as _json
            import time as _pt
            from ontoexplorer.models.db import OntologyVersion as _OVp
            from ontoexplorer.modules.owl_profile.cache import owl_profile_cache_key
            from ontoexplorer.modules.owl_profile.compute import compute_owl_profile_payload
            from ontoexplorer.modules.search.indexer import _get_redis, _SEARCH_TTL

            _t0 = _pt.monotonic()

            async def _compute_persist_notify():
                # Single source of truth for the payload (compute.py): the language tier
                # survives a strict-parser rejection, and the error is captured +
                # categorized. On failure it returns a tier-only payload with
                # profiles_error* instead of skipping, so the fleet rollup and the
                # owner dashboard see the reason.
                async with make_celery_db_session()() as _db:
                    payload = await compute_owl_profile_payload(_db, version_id, ontology_id)
                    if payload is None:
                        return None
                    from sqlalchemy import update as _upd_prof
                    await _db.execute(
                        _upd_prof(_OVp).where(_OVp.id == version_id).values(owl_profile=payload))
                    await _db.commit()
                    # Owner email for an actionable profile failure — ingest-path only,
                    # once per version (dedup via profile_error_notified_at), so a
                    # re-ingest or the re-profile backfill never re-emails.
                    if payload.get("profiles_unavailable"):
                        await _maybe_notify_owner_profile_error(_db, version_id, ontology_id, payload)
                    return payload

            _payload = asyncio.run(_compute_persist_notify())
            if _payload is not None:
                _get_redis().setex(
                    owl_profile_cache_key(version_id), _SEARCH_TTL, _json.dumps(_payload)
                )
                log.info(
                    "owl_profile_populated", version_id=version_id,
                    duration_s=round(_pt.monotonic() - _t0, 2),
                    dl=_payload.get("dl", {}).get("in_profile"),
                    unavailable=_payload.get("profiles_unavailable", False),
                )
        except Exception as exc:
            log.warning("owl_profile_populate_failed", version_id=version_id, error=str(exc))

        from sqlalchemy import update as _sa_update
        from ontoexplorer.models.db import OntologyVersion as _OV

        async def _mark_ready():
            from datetime import datetime as _dt, timezone as _tz
            from sqlalchemy import select as _sa_select
            from ontoexplorer.api.ols._entity_source import version_lang_counts
            from ontoexplorer.config import get_settings as _gs2
            from ontoexplorer.models.db import Ontology as _Ont
            from ontoexplorer.modules.ingestion.license import (
                decide_publish_status as _decide,
                effective_license as _eff_lic,
                is_newly_held as _is_newly_held,
            )
            # Set inside the session when a version is newly held; the owner email is
            # sent AFTER the session closes so SMTP's timeout can't pin the DB conn.
            _held_email: dict | None = None
            async with make_celery_db_session()() as db:
                ver = (await db.execute(_sa_select(_OV).where(_OV.id == version_id))).scalar_one_or_none()
                if ver is None or ver.status == "deprecated":
                    return
                ont = (await db.execute(_sa_select(_Ont).where(_Ont.id == ontology_id))).scalar_one_or_none()

                # Content license -> SPDX + platform compliance, applying the
                # contributor-asserted overlay (#364). The overlay fills an absence
                # only, so a declared non-compliant content license still holds.
                _spdx = None
                _lic_ok = False
                _lic_raw = None
                try:
                    from ontoexplorer.modules.metadata.dcat import extract_ontology_annotations
                    _ann = extract_ontology_annotations(ontology_id, version_id, ont.iri if ont else "")
                    _lic_raw = _ann.get("license") or None
                    _spdx, _, _lic_ok = _eff_lic(_lic_raw, ver.declared_license)
                except Exception as _e:
                    log.warning("license_detect_failed", version_id=version_id, error=str(_e))

                # Pre-publish quality gate. NEVER demotes an already-ready version
                # (re-index): only first publication (ingested/needs_review) is judged.
                _new_status, _reasons = _decide(
                    ver.status,
                    license_compliant=_lic_ok,
                    triple_count=ver.triple_count,
                    title=(ont.title if ont else None),
                    min_triples=_gs2().min_triples_for_publish,
                )
                # Email the owner only on the TRANSITION into needs_review (first
                # publication), never on a re-index of an already-held version.
                _newly_held = _is_newly_held(ver.status, _new_status)
                if _new_status == "needs_review":
                    log.info("version_held_for_review", version_id=version_id, reasons=_reasons)

                # Capture the email payload inside the session (the row objects don't
                # survive it); the send itself happens after the block.
                if _newly_held and ont and ont.owner_id:
                    from ontoexplorer.models.db import User as _User
                    _owner = (await db.execute(
                        _sa_select(_User).where(_User.id == ont.owner_id)
                    )).scalar_one_or_none()
                    if _owner is not None and _owner.email:
                        _held_email = {
                            "owner_email": _owner.email,
                            "owner_name": _owner.display_name,
                            "ontology_label": (ont.title or ont.shortname or ontology_id),
                            "reasons": _reasons,
                        }

                try:
                    _lc = await version_lang_counts(db, version_id)
                except Exception:
                    _lc = None
                # Graph-level VoID counts for /stats — computed once here (the
                # same six SPARQL the endpoint used to run live) so no visitor
                # pays the 13-30s cold cost on a large ontology. Best-effort: a
                # stats hiccup must never fail indexing; NULL just leaves the
                # endpoint's self-healing fallback to compute it on first view.
                _gc = None
                try:
                    from ontoexplorer.clients.oxigraph import (
                        get_store as _get_store, graph_iri as _graph_iri)
                    from ontoexplorer.modules.search.graph_stats import (
                        compute_graph_counts as _cgc)
                    _gc = await asyncio.to_thread(
                        _cgc, _get_store(), _graph_iri(ontology_id, version_id))
                except Exception:
                    log.warning("graph_counts_compute_failed", version_id=version_id, exc_info=True)
                    _gc = None
                _now = _dt.now(_tz.utc)
                # Durable per-version coverage, recomputed from entity_index (just
                # written above, same source version_lang_counts reads). Mirrors
                # the indexer's Redis payload but survives the 30-day TTL. Best-
                # effort; NULL leaves the endpoints' self-heal to fill it.
                _cov = None
                try:
                    from ontoexplorer.modules.search.coverage import (
                        compute_coverage_from_index as _ccfi)
                    _cov = await _ccfi(db, version_id, _now.isoformat())
                except Exception:
                    log.warning("coverage_compute_failed", version_id=version_id, exc_info=True)
                    _cov = None
                _vals = {"status": _new_status, "indexed_at": _now,
                         "license": _spdx, "license_raw": _lic_raw, "license_compliant": _lic_ok}
                if _lc is not None:
                    _vals["lang_counts"] = _lc
                if _gc is not None:
                    _vals["graph_counts"] = _gc
                if _cov is not None:
                    _vals["coverage"] = _cov
                # Invalidate the derived FAIR cache — its inputs (license, owl
                # profile, coverage, meta) just changed, so the fleet endpoint
                # recomputes from this fresh row on next read (self-heal).
                _vals.update(fair_overall=None, fair_f=None, fair_a=None,
                             fair_i=None, fair_r=None, fair_checks=None)
                await db.execute(
                    _sa_update(_OV)
                    .where(_OV.id == version_id, _OV.status != "deprecated")
                    .values(**_vals)
                )
                await db.commit()
                # Drop the per-version stats cache so the next /stats rebuilds
                # from the freshly written row (O(1) delete, not a keyspace scan).
                if _gc is not None:
                    try:
                        from ontoexplorer.modules.search.indexer import (
                            _get_redis as _gr, _stats_cache_key as _sck)
                        _gr().delete(_sck(version_id))
                    except Exception:
                        pass

            # Outside the session: best-effort owner notification (never raises).
            if _held_email is not None:
                from ontoexplorer.modules.notifications.email import (
                    notify_owner_version_held,
                )
                await notify_owner_version_held(**_held_email)

        asyncio.run(_mark_ready())
        # The Celery worker invalidates only its own in-process cache; the API
        # process picks up the new version on its own 30s TTL expiry. That's
        # acceptable — ingest is not a low-latency path.
        try:
            from ontoexplorer.modules.search.versions import invalidate_latest_ready_versions_cache
            invalidate_latest_ready_versions_cache()
        except Exception:
            pass
        # The shared /search, /autocomplete, /terms response caches are short-TTL
        # (60s, see global_search._SEARCH_CACHE_TTL) and self-expire, so newly-indexed
        # entities surface within ~60s. We deliberately DO NOT flush them here:
        # the previous approach SCANned the three `search:*` patterns, which sweeps
        # the ENTIRE Redis keyspace (~5.8M keys — mostly the legacy `search:entities:*`
        # sets) on every index. That is O(keyspace), not O(ontology): ~30s per task
        # measured, flat regardless of ontology size (~35s/ontology total, ~18h for a
        # full re-index on the concurrency-1 index worker). A full `--scan` sweep of
        # one pattern alone is ~41s and matches 0 keys. 60s of post-reindex cache
        # staleness is a fine trade for ~5x faster indexing. If immediate invalidation
        # is ever required, use an O(1) cache-epoch counter (INCR here, fold into the
        # cache keys) — never a keyspace scan.
        # Precompute the navigation tree's root level. Root detection compares
        # the whole entity set against the whole child set, which on a
        # DRON-sized ontology (~800k classes) takes ~13 s — the indexing worker
        # pays it once here so no visitor does. Also drops the pre-index cached
        # variants, which the long TTL would otherwise preserve.
        try:
            import time as _time
            from ontoexplorer.modules.search.indexer import _get_redis
            _t0 = _time.monotonic()
            if _edges_ready:
                # Cheap path: the edges were just written, so reuse them rather
                # than re-deriving roots from the whole graph (~0.7 s vs ~17 s).
                from ontoexplorer.database import make_celery_db_session as _mk2
                from ontoexplorer.modules.hierarchy.edges import warm_root_cache_sql

                async def _warm():
                    async with _mk2()() as _db:
                        return await warm_root_cache_sql(_db, _get_redis(), version_id)

                _n = asyncio.run(_warm())
                _via = "sql"
            else:
                from ontoexplorer.clients.oxigraph import get_store, graph_iri
                from ontoexplorer.modules.hierarchy.roots import warm_root_cache
                _n = warm_root_cache(
                    get_store(), _get_redis(), version_id,
                    graph_iri(ontology_id, version_id),
                    deprecated_filter=(
                        'FILTER NOT EXISTS { ?class owl:deprecated ?_d . '
                        'FILTER(str(?_d) = "true") }'
                    ),
                )
                _via = "sparql"
            log.info("root_cache_warmed", version_id=version_id, roots=_n, via=_via,
                     duration_s=round(_time.monotonic() - _t0, 2))
        except Exception as exc:
            # Non-fatal: the endpoint still computes on demand.
            log.warning("root_cache_warm_failed", version_id=version_id, error=str(exc))
        embed_ontology.delay(version_id, ontology_id=ontology_id)
        _dispatch_resolvability_check(ontology_id)
        log.info("index_ontology_done", version_id=version_id,
                 class_count=stats.class_count, property_count=stats.property_count)
        return {"status": "done", "version_id": version_id,
                "class_count": stats.class_count, "property_count": stats.property_count}
    except Exception as exc:
        log.error("index_ontology_failed", version_id=version_id, error=str(exc))
        raise self.retry(exc=exc, countdown=30)


@celery_app.task(bind=True, name="ontoexplorer.compute_justification", max_retries=1,
                 time_limit=660)  # 11 min hard limit (matches ELK 300s + buffer)
def compute_justification(
    self,
    *,
    version_id: str,
    ontology_id: str,
    sub: str,
    sup: str | None,
    max_justifications: int = 1,
    user_id: str | None = None,
) -> dict:
    """
    Compute justification(s) for a subclass inference or unsatisfiability.

    Calls ELK service synchronously (ELK does the work), stores the result,
    updates job status, and fires justification.completed / justification.failed.
    """

    async def _run():
        from sqlalchemy import select

        from ontoexplorer.clients import reasoning as reasoning_client
        from ontoexplorer.database import make_celery_db_session
        from ontoexplorer.models.db import OntologyVersion
        from ontoexplorer.modules.jobs import tracker
        from ontoexplorer.modules.webhooks.delivery import broadcast_event

        async with make_celery_db_session()() as db:
            job = await tracker.create_job(db, version_id=version_id, job_type="justification", user_id=user_id)
            await tracker.mark_running(db, job.id)
            try:
                version_result = await db.execute(
                    select(OntologyVersion).where(OntologyVersion.id == version_id)
                )
                version = version_result.scalar_one_or_none()
                reasoner = reasoning_client.classified_by(version) if version else "rustdl"
                result = await reasoning_client.request_justification(
                    version_id, sub, sup, max_justifications, reasoner=reasoner
                )
                await tracker.mark_done(db, job.id)
                await broadcast_event(db, "justification.completed", {
                    "version_id": version_id,
                    "ontology_id": ontology_id,
                    "sub": sub,
                    "sup": sup,
                    "justifications_found": result.get("justifications_found", 0),
                }, ontology_id=ontology_id)
                return result
            except Exception as exc:
                await tracker.mark_failed(db, job.id, str(exc))
                await broadcast_event(db, "justification.failed", {
                    "version_id": version_id,
                    "ontology_id": ontology_id,
                    "sub": sub,
                    "sup": sup,
                    "error": str(exc),
                }, ontology_id=ontology_id)
                raise

    try:
        return asyncio.run(_run())
    except Exception as exc:
        log.error("justification_task_failed", version_id=version_id, sub=sub, error=str(exc))
        raise self.retry(exc=exc, countdown=30) from exc


async def _poll_one(db, ont) -> str:
    """Poll one ontology's canonical IRI for a newer release and update its state.

    Notify-by-default: a newer release sets ``update_available`` + ``update_detail``
    (and broadcasts an event on the false->true edge); auto-ingest happens only when
    ``auto_sync`` is set. A conditional GET (stored ETag/Last-Modified) makes an
    unchanged upstream a ~0-byte 304. Compares against the *version-aware* default.
    Returns the resulting status (for logging/tests). Does not commit."""
    from datetime import datetime, timezone

    from sqlalchemy import select
    from ontoexplorer.models.db import OntologyVersion
    from ontoexplorer.modules.ingestion.update_check import check_for_update
    from ontoexplorer.modules.search.versions import _choose
    from ontoexplorer.modules.webhooks.delivery import broadcast_event

    versions = (await db.execute(
        select(OntologyVersion).where(OntologyVersion.ontology_id == ont.id)
    )).scalars().all()
    default = _choose(versions, ont.current_version_id)
    if default is None and not ont.iri:
        ont.last_polled_at = datetime.now(timezone.utc)
        return "no_source"

    result = await check_for_update(
        ont, default, etag=ont.upstream_etag, last_modified=ont.upstream_last_modified)
    ont.last_polled_at = datetime.now(timezone.utc)
    status = result["status"]

    if status == "fetch_error":
        log.warning("poll_fetch_failed", ontology_id=ont.id,
                    url=result.get("fetch_url"), error=result.get("detail"))
        return status  # leave update_available/validators untouched on a transient error

    # Persist conditional-GET validators for next time (absent -> cleared).
    ont.upstream_etag = result.get("etag")
    ont.upstream_last_modified = result.get("last_modified")

    if status in ("up_to_date", "no_source", "older_skipped"):
        # Current default already satisfies upstream -> no outstanding update.
        ont.update_available = False
        ont.update_detail = None
        return status

    # update_available | unversioned_change — something changed upstream.
    detail = {"detected_version": result.get("fetched_version"),
              "current_version": result.get("current_version"),
              "fetch_url": result["fetch_url"],
              "detected_at": datetime.now(timezone.utc).isoformat()}

    # Opt-in auto-ingest fires ONLY for a confirmed, VERSIONED newer release. An
    # unversioned byte change is never auto-materialised: it can't be confirmed as a
    # real update and is the shape a junk re-fetch takes (HTML landing page, empty
    # SPARQL result), so pre-#433 it piled up empty/stub held drafts. Hold it for the
    # owner to review instead, regardless of auto_sync.
    if status == "update_available" and ont.auto_sync:
        # Opt-in auto-ingest: pull it now; the flag stays off (we're handling it).
        log.info("poll_auto_ingest", ontology_id=ont.id, detected=result.get("fetched_version"))
        ingest_ontology.delay(
            iri=result["fetch_url"] if result["use_conneg"] else None,
            url=result["fetch_url"] if not result["use_conneg"] else None,
            owner_id=ont.owner_id, groups=list(ont.groups or []))
        ont.update_available = False
        ont.update_detail = {**detail, "action": "auto_ingesting"}
        return "auto_ingesting"

    if status == "unversioned_change":
        detail = {**detail, "unversioned": True,
                  "fetched_triple_count": result.get("fetched_triple_count"),
                  "current_triple_count": result.get("current_triple_count"),
                  "note": "upstream changed but declares no version; held from "
                          "auto-sync — review before ingesting"}

    # Notify: record the available update; announce on the false->true transition.
    was = bool(ont.update_available)
    ont.update_available = True
    ont.update_detail = detail
    if not was:
        log.info("poll_update_available", ontology_id=ont.id,
                 detected=result.get("fetched_version"), kind=status)
        try:
            await broadcast_event(db, "ontology.update_available",
                                  {"ontology_id": str(ont.id), **detail},
                                  ontology_id=str(ont.id))
        except Exception as exc:  # noqa: BLE001 — a webhook failure must not fail the poll
            log.warning("poll_broadcast_failed", ontology_id=ont.id, error=str(exc))
    return status


async def _poll_catalogue_batch(db, *, limit, min_host_interval_s, sleep, clock=None) -> int:
    """Poll a capped batch of the catalogue, oldest-polled first, spacing requests
    to the same host by >= ``min_host_interval_s`` (never burst a shared host like
    w3id.org / OBO PURLs). Sized with the beat cadence so every ontology is checked
    about daily. ``sleep``/``clock`` are injected for testability. Returns the count
    polled."""
    import time as _t
    from urllib.parse import urlparse

    from sqlalchemy import select
    from ontoexplorer.models.db import Ontology

    clock = clock or _t.monotonic
    ontologies = (await db.execute(
        select(Ontology).order_by(Ontology.last_polled_at.asc().nulls_first()).limit(limit)
    )).scalars().all()
    if not ontologies:
        return 0

    last_hit: dict[str, float] = {}
    for ont in ontologies:
        host = (urlparse(ont.iri or "").hostname or "").lower()
        if host and host in last_hit:
            wait = min_host_interval_s - (clock() - last_hit[host])
            if wait > 0:
                sleep(wait)
        try:
            await _poll_one(db, ont)
        except Exception as exc:  # noqa: BLE001 — one bad ontology must not abort the batch
            log.warning("poll_one_error", ontology_id=ont.id, error=str(exc))
        await db.commit()
        if host:
            last_hit[host] = clock()
    return len(ontologies)


@celery_app.task(name="ontoexplorer.poll_for_updates", time_limit=600)
def poll_for_updates(limit: int = 80, min_host_interval_s: float = 2.0) -> dict:
    """Beat task: poll a polite, capped batch of the catalogue for upstream updates.

    Notify-by-default (records update_available); auto_sync ontologies auto-ingest.
    A bounded batch per run, oldest-polled first, so the whole catalogue is swept
    about daily without ever bursting a shared host."""
    import time

    from ontoexplorer.database import make_celery_db_session

    async def _run() -> int:
        async with make_celery_db_session()() as db:
            return await _poll_catalogue_batch(
                db, limit=limit, min_host_interval_s=min_host_interval_s, sleep=time.sleep)

    n = asyncio.run(_run())
    return {"polled": n}


@celery_app.task(bind=True, name="ontoexplorer.harvest_peer", time_limit=900)
def harvest_peer(self, peer_id: str | None = None, limit: int | None = None,
                 dry_run: bool = True) -> dict:
    """Gated MOD-API harvest of one federation peer (OFF unless harvest_enabled).

    Dry-run by default: reports what would be enqueued without enqueuing. Live runs
    enqueue admitted candidates via ingest_ontology with source_catalogue provenance."""
    from ontoexplorer.database import make_celery_db_session
    from ontoexplorer.modules.discovery.mod_harvest import ModApiHarvestSource
    from ontoexplorer.modules.discovery.runner import run_harvest
    from ontoexplorer.modules.discovery.throttle import PeerRateLimiter, RunBudget
    from ontoexplorer.modules.federation.config import get_federation_peers

    settings = get_settings()
    if not settings.harvest_enabled:
        return {"status": "disabled"}

    wanted = peer_id or settings.harvest_peer_id
    peer = next((p for p in get_federation_peers() if p.id == wanted), None)
    if peer is None:
        return {"status": "unknown_peer", "peer_id": wanted}

    source = ModApiHarvestSource(
        peer, rate_limiter=PeerRateLimiter(settings.harvest_min_interval_ms))
    budget = RunBudget(limit or settings.harvest_max_candidates)

    async def _run() -> dict:
        async with make_celery_db_session()() as db:
            report = await run_harvest(
                db, source, budget=budget, dry_run=dry_run,
                source_catalogue=peer.id, groups=["mod-harvest", peer.id])
        return report.as_dict()

    result = asyncio.run(_run())
    log.info("harvest_peer_complete", peer=peer.id, dry_run=dry_run,
             seen=result["seen"], admitted=result["admitted"], enqueued=result["enqueued"])
    return result


def _split_csv(value: str) -> list[str]:
    """Split a comma-separated setting into a trimmed, empty-dropped list."""
    return [item.strip() for item in (value or "").split(",") if item.strip()]


@celery_app.task(bind=True, name="ontoexplorer.discover_github", time_limit=900)
def discover_github(self, limit: int | None = None, dry_run: bool = True) -> dict:
    """Gated GitHub ontology discovery (OFF unless github_discovery_enabled).

    Enumerates GitHub-hosted ontology files (curated seeds + code search), gates
    each candidate, and — unless dry_run — enqueues admitted ones via
    ingest_ontology with source_catalogue="github". Dry-run by default."""
    from ontoexplorer.database import make_celery_db_session
    from ontoexplorer.modules.discovery.github_client import GithubClient
    from ontoexplorer.modules.discovery.github_source import GithubDiscoverySource
    from ontoexplorer.modules.discovery.runner import run_harvest
    from ontoexplorer.modules.discovery.throttle import PeerRateLimiter, RunBudget

    settings = get_settings()
    if not settings.github_discovery_enabled:
        return {"status": "disabled"}
    if not settings.github_api_token:
        return {"status": "no_token"}

    client = GithubClient(
        settings.github_api_token,
        rate_limiter=PeerRateLimiter(settings.github_min_interval_ms),
        rest_rate_limiter=PeerRateLimiter(settings.github_rest_interval_ms),
    )
    source = GithubDiscoverySource(
        client,
        seed_repos=_split_csv(settings.github_seed_repos),
        # None => the source's built-in defaults; a set value overrides.
        topics=_split_csv(settings.github_topics) or None,
        queries=_split_csv(settings.github_search_queries) or None,
        require_compliant_license=settings.github_require_compliant_license,
        max_file_bytes=settings.github_max_file_bytes,
        max_repos_per_topic=settings.github_max_repos_per_topic,
        max_files_per_repo=settings.github_max_files_per_repo,
    )
    budget = RunBudget(limit or settings.harvest_max_candidates)

    async def _run() -> dict:
        async with make_celery_db_session()() as db:
            report = await run_harvest(
                db, source, budget=budget, dry_run=dry_run,
                source_catalogue="github", groups=["github"])
        return report.as_dict()

    result = asyncio.run(_run())
    log.info("github_discover_complete", dry_run=dry_run,
             seen=result["seen"], admitted=result["admitted"], enqueued=result["enqueued"])
    return result


def _filter_unchanged_records(records, existing: dict) -> list:
    """Drop records whose embedding text is unchanged (same text_hash already
    stored for the entity), keeping only new or changed ones.

    `records` are (iri, entity_type, text, text_hash); `existing` maps
    entity_iri -> stored text_hash. Re-embedding a version is otherwise a full
    model re-run over every entity (embed_texts), even though the DB upsert then
    skips unchanged rows — pure wasted compute that choked worker-embed. This
    makes an unchanged re-embed near-free (no model inference)."""
    return [r for r in records if existing.get(r[0]) != r[3]]


def build_version_records(version_id: str, ontology_id: str) -> list[tuple[str, str, str, str]]:
    """Enumerate a version's embeddable entities as (iri, entity_type, text, text_hash).

    Single source of truth for embedding text, shared by ``embed_ontology`` and
    ``scripts/reembed_backfill.py`` so vectors/text_hash can never diverge.
    Synchronous (drives its own short asyncio.run for the DB read)."""
    from ontoexplorer.clients.oxigraph import graph_iri, sparql_query
    from ontoexplorer.modules.search.embedder import build_entity_text, text_hash
    from ontoexplorer.database import make_celery_db_session

    named_graph = graph_iri(ontology_id, version_id)

    from ontoexplorer.models.db import EntityIndex as _EI
    from ontoexplorer.api.ols._shapes import entity_index_to_legacy_dict as _adapt_ei
    from sqlalchemy import select as _select

    async def _load_ents() -> dict[str, dict]:
        async with make_celery_db_session()() as _db:
            _rows = (await _db.execute(
                _select(_EI).where(_EI.version_id == version_id))).scalars().all()
        return {rr.iri: _adapt_ei(rr) for rr in _rows}

    _ent_map = asyncio.run(_load_ents())
    all_entities: dict[str, str] = {iri: e.get("type", "class") for iri, e in _ent_map.items()}

    if not all_entities:
        return []

    _SKIP_IRIS = {
        "http://www.w3.org/2002/07/owl#Thing",
        "http://www.w3.org/2002/07/owl#topObjectProperty",
        "http://www.w3.org/2002/07/owl#topDataProperty",
    }
    parents_by_iri: dict[str, list[str]] = {iri: [] for iri in all_entities}
    children_by_iri: dict[str, list[str]] = {iri: [] for iri in all_entities}

    try:
        for sol in sparql_query(f"""
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT ?entity ?parent WHERE {{
                GRAPH <{named_graph}> {{
                    ?entity rdfs:subClassOf ?parent .
                    FILTER(isIRI(?entity) && isIRI(?parent))
                }}
            }}
        """):
            iri = sol["entity"].value
            parent = sol["parent"].value
            if iri in parents_by_iri and parent not in _SKIP_IRIS:
                parents_by_iri[iri].append(parent)
        for sol in sparql_query(f"""
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT ?child ?entity WHERE {{
                GRAPH <{named_graph}> {{
                    ?child rdfs:subClassOf ?entity .
                    FILTER(isIRI(?child) && isIRI(?entity))
                }}
            }}
        """):
            iri = sol["entity"].value
            child = sol["child"].value
            if iri in children_by_iri:
                children_by_iri[iri].append(child)
    except Exception as exc:
        log.warning("embed_ontology_sparql_warn", version_id=version_id, error=str(exc))

    def _label(iri: str) -> str:
        e = _ent_map.get(iri)
        return (e.get("primary_label") if e else None) or iri.split("/")[-1].split("#")[-1]

    records: list[tuple[str, str, str, str]] = []
    for iri, etype in all_entities.items():
        entity = _ent_map.get(iri)
        if not entity:
            continue
        p_labels = [_label(p) for p in parents_by_iri.get(iri, [])[:5]]
        c_labels = [_label(c) for c in children_by_iri.get(iri, [])[:10]]
        t = build_entity_text(entity, p_labels, c_labels)
        records.append((iri, etype, t, text_hash(t)))
    return records


@celery_app.task(name="ontoexplorer.embed_ontology", bind=True)
def embed_ontology(self, version_id: str, ontology_id: str = "") -> dict:
    """Compute pgvector embeddings for all indexed entities in a version."""
    # Guard: embed_ontology must run on the `embed` queue (worker-embed), never the
    # `index` queue. A legacy pre-queue-split embed once got stuck redelivering on
    # `index` under acks_late and starved ALL indexing (worker-index is
    # concurrency-1). If we're ever delivered off the embed queue, skip + ack
    # immediately so a stray embed can't monopolize the index worker. #185
    _rk = (getattr(self.request, "delivery_info", None) or {}).get("routing_key")
    if _rk and _rk != "embed":
        log.warning("embed_ontology_wrong_queue", version_id=version_id, routing_key=_rk)
        return {"status": "skip", "reason": "wrong_queue", "version_id": version_id}
    log.info("embed_ontology_start", version_id=version_id)
    try:
        import uuid as _uuid_mod
        from ontoexplorer.modules.search.indexer import _get_redis
        from ontoexplorer.modules.search.embedder import embed_texts
        from ontoexplorer.modules.search.embed_client import MODEL_REV
        from ontoexplorer.database import make_celery_db_session
        from ontoexplorer.models.db import OntologyVersion, TermEmbedding
        from ontoexplorer.modules.jobs import tracker
        from sqlalchemy import text as _sa_text, update as _sa_update
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        r = _get_redis()

        # Guard: cap attempts per version. A giant embed that OOMs mid-run
        # redelivers under acks_late and restarts from 0 — an infinite loop that
        # ties up worker-embed (or worse, the index worker). Count deliveries and
        # give up after a few so a persistently-failing embed stops looping; the
        # counter is cleared on success below and self-expires after 24h. #185
        _attempt_key = f"embed:attempts:{version_id}"
        _attempts = r.incr(_attempt_key)
        # Anchor the 24h window to the FIRST attempt only. Refreshing the TTL on
        # every delivery let the 20-min reconcile beat re-ping a gave-up counter
        # faster than it could expire, pinning it above the cap forever — so a
        # version that failed 3x (e.g. worker restarts during a deploy burst) was
        # never retried again and its embedding stayed wedged for weeks (#229).
        # Anchored to the first attempt, the window actually expires and a later
        # deliberate re-dispatch gets a fresh set of tries, while a tight
        # acks_late redelivery loop is still capped within the 24h window.
        if _attempts == 1:
            r.expire(_attempt_key, 86400)
        if _attempts > 3:
            log.warning("embed_ontology_gave_up", version_id=version_id, attempts=_attempts)
            return {"status": "gave_up", "attempts": _attempts, "version_id": version_id}

        records = build_version_records(version_id, ontology_id)
        if not records:
            log.info("embed_ontology_skip_empty", version_id=version_id)
            return {"status": "skip", "version_id": version_id}

        # Existing (entity_iri -> text_hash) for this version, so we re-embed only
        # new/changed entities instead of re-running the model over everything.
        async def _load_existing_hashes() -> dict[str, str]:
            async with make_celery_db_session()() as _db:
                _rows = (await _db.execute(_sa_text(
                    "SELECT entity_iri, text_hash FROM term_embeddings "
                    "WHERE version_id = :v AND model_rev = :rev"
                ), {"v": version_id, "rev": MODEL_REV})).all()
            return {r.entity_iri: r.text_hash for r in _rows}

        existing_hashes = asyncio.run(_load_existing_hashes())

        # Re-embed only new/changed entities — skip those already stored with the
        # same text_hash so a re-embed of an unchanged version runs no model
        # inference. This is the fix for the mass-re-embed backlog that pegged
        # worker-embed recomputing embeddings it would never even write.
        _all_n = len(records)
        records = _filter_unchanged_records(records, existing_hashes)
        if not records:
            log.info("embed_ontology_skip_unchanged", version_id=version_id, entities=_all_n)
            return {"status": "skip", "reason": "unchanged", "version_id": version_id}
        if len(records) != _all_n:
            log.info("embed_ontology_incremental", version_id=version_id,
                     changed=len(records), total=_all_n)

        # Larger batches amortize HTTP call overhead and cut DB-commit frequency.
        # embed_texts POSTs these to the embeddings endpoint in sub-batches of batch_size.
        BATCH = 256
        total = len(records)

        async def _embed_and_store() -> None:
            async with make_celery_db_session()() as db:
                job = await tracker.create_job(db, version_id=version_id, job_type="embedding")
                await tracker.mark_running(db, job.id)
                try:
                    for i in range(0, total, BATCH):
                        batch = records[i : i + BATCH]
                        embeddings = embed_texts([rec[2] for rec in batch])
                        # One multi-row upsert per batch, not a per-row execute
                        # loop. The per-row form issued BATCH single-row INSERTs,
                        # each an HNSW index-maintenance write with its own client
                        # round-trip; that sustained IO starved concurrent
                        # entity_index writes on the shared store (~1s → 48–75s).
                        # A single statement collapses the round-trips and WAL/IO
                        # churn. entity_iri is unique within a batch (all_entities
                        # is keyed by iri), so no row conflicts with itself. #185
                        rows = [
                            {
                                "id": str(_uuid_mod.uuid4()),
                                "version_id": version_id,
                                "entity_iri": iri,
                                "entity_type": etype,
                                "text_hash": h,
                                "embedding": emb,
                                "model_rev": MODEL_REV,
                            }
                            for (iri, etype, _, h), emb in zip(batch, embeddings)
                        ]
                        ins = pg_insert(TermEmbedding).values(rows)
                        # excluded.* = the row proposed for insert, so each conflict
                        # updates from its own new values (a literal set_ can't span
                        # a multi-row insert).
                        stmt = ins.on_conflict_do_update(
                            index_elements=["version_id", "entity_iri"],
                            set_={
                                "entity_type": ins.excluded.entity_type,
                                "text_hash": ins.excluded.text_hash,
                                "embedding": ins.excluded.embedding,
                                "model_rev": ins.excluded.model_rev,
                            },
                            # Also refresh when only the producer stamp differs, so a
                            # legacy (NULL model_rev) row with unchanged text is re-stamped.
                            where=(
                                (TermEmbedding.text_hash != ins.excluded.text_hash)
                                | TermEmbedding.model_rev.is_distinct_from(ins.excluded.model_rev)
                            ),
                        )
                        # Serialize the DB write (not the CPU embed_texts above)
                        # against a concurrent entity_index write (#185). Per-batch
                        # hold (short) so an index write interleaves between batches.
                        # Sync lock inside this single-coroutine asyncio.run is fine.
                        with _pg_write_lock(ttl=120, wait=600, label="embed_batch"):
                            await db.execute(stmt)
                            await db.commit()
                        done = min(i + BATCH, total)
                        if done % 1000 < BATCH or done == total:
                            log.info("embed_ontology_progress", version_id=version_id,
                                     done=done, total=total)
                    # Denormalise the final per-version embedding count onto the
                    # version row. /admin/overview (polled every 10s) can then read
                    # it from its existing version query instead of a ~2s GROUP BY
                    # over the whole term_embeddings table on every refresh.
                    final_n = (await db.execute(
                        _sa_text("SELECT count(*) FROM term_embeddings WHERE version_id = :v"),
                        {"v": version_id},
                    )).scalar() or 0
                    await db.execute(
                        _sa_update(OntologyVersion)
                        .where(OntologyVersion.id == version_id)
                        .values(embed_count=int(final_n))
                    )
                    await db.commit()
                    await tracker.mark_done(db, job.id)
                except Exception as exc:
                    await tracker.mark_failed(db, job.id, str(exc))
                    raise

        asyncio.run(_embed_and_store())
        r.delete(_attempt_key)  # completed cleanly — reset the attempt counter
        log.info("embed_ontology_done", version_id=version_id, total=total)
        return {"status": "done", "version_id": version_id, "total": total}
    except Exception as exc:
        log.error("embed_ontology_failed", version_id=version_id, error=str(exc))
        return {"status": "failed", "version_id": version_id, "error": str(exc)}


async def _reconcile_embeddings(db, *, limit: int, dispatch) -> int:
    """Re-dispatch embedding for `ready` versions that have no term_embeddings.

    Embeds that are interrupted by a worker restart leave the version indexed but
    un-embedded (all observed embedding failures are restart interruptions, never
    genuine errors), and acks_late redelivery does not reliably resume them. This
    self-heals that gap: it finds un-embedded ready versions, skips any with an
    in-flight ('running') embedding job so a slow embed isn't double-queued, and
    re-dispatches up to `limit` per run so a large gap drains gradually rather than
    flooding the serial embed worker. `dispatch(version_id, ontology_id)` is
    injected for testing; production passes `embed_ontology.delay`. Returns the
    number dispatched.
    """
    from sqlalchemy import text
    rows = (await db.execute(text("""
        SELECT v.id AS version_id, v.ontology_id
        FROM versions v
        WHERE v.status = 'ready'
          AND NOT EXISTS (SELECT 1 FROM term_embeddings te WHERE te.version_id = v.id)
          AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.version_id = v.id
                          AND j.type = 'embedding' AND j.status = 'running')
        ORDER BY v.created_at DESC
        LIMIT :lim
    """), {"lim": limit})).all()
    for r in rows:
        dispatch(str(r.version_id), str(r.ontology_id))
    return len(rows)


@celery_app.task(name="ontoexplorer.reconcile_embeddings")
def reconcile_embeddings(limit: int = 50) -> dict:
    """Beat task: re-dispatch embedding for ready-but-unembedded versions so an
    embed orphaned by a worker restart self-corrects within the beat interval."""
    import asyncio
    from ontoexplorer.database import make_celery_db_session

    def _dispatch(version_id: str, ontology_id: str) -> None:
        embed_ontology.delay(version_id, ontology_id=ontology_id)

    async def _run() -> int:
        async with make_celery_db_session()() as db:
            return await _reconcile_embeddings(db, limit=limit, dispatch=_dispatch)

    n = asyncio.run(_run())
    log.info("reconcile_embeddings", dispatched=n)
    return {"dispatched": n}


@celery_app.task(name="ontoexplorer.sweep_held_drafts")
def sweep_held_drafts() -> dict:
    """Beat task (#364 Phase 3): nudge owners of long-held needs_review versions once,
    and auto-deprecate (reversibly) those held past the retire window. Emails are sent
    AFTER the DB session closes so an SMTP timeout can't pin the connection."""
    import asyncio
    from ontoexplorer.config import get_settings
    from ontoexplorer.database import make_celery_db_session
    from ontoexplorer.modules.ingestion.held_lifecycle import sweep_held_drafts as _sweep
    from ontoexplorer.modules.notifications.email import (
        notify_owner_held_nudge,
        notify_owner_held_retired,
    )

    s = get_settings()

    async def _run() -> dict:
        async with make_celery_db_session()() as db:
            result = await _sweep(
                db, nudge_days=s.held_nudge_days, retire_days=s.held_retire_days
            )
        for p in result["nudged"]:
            await notify_owner_held_nudge(**p)
        for p in result["retired"]:
            await notify_owner_held_retired(**p)
        return result

    result = asyncio.run(_run())
    log.info("sweep_held_drafts", nudged=len(result["nudged"]),
             retired=len(result["retired"]), scanned=result["scanned"])
    return {"nudged": len(result["nudged"]), "retired": len(result["retired"]),
            "scanned": result["scanned"]}


async def _apply_resolvability(db, ontology_id: str, *, client_factory=None) -> None:
    """Check whether the ontology's IRI dereferences to RDF (conneg) and store
    the result. Best-effort: a check that can't run leaves resolvable=False."""
    from datetime import datetime, timezone

    from sqlalchemy import select, update

    from ontoexplorer.models.db import Ontology
    from ontoexplorer.modules.resolve.conneg import check_resolvable

    onto = (await db.execute(select(Ontology).where(Ontology.id == ontology_id))).scalar_one_or_none()
    if onto is None:
        return
    # check_resolvable does blocking HTTP; run it off the event loop.
    res = await asyncio.to_thread(check_resolvable, onto.iri, client_factory=client_factory)
    await db.execute(
        update(Ontology).where(Ontology.id == ontology_id).values(
            resolvable=res.resolvable,
            resolve_checked_at=datetime.now(timezone.utc),
            resolve_detail={
                "final_url": res.final_url, "http_status": res.http_status,
                "content_type": res.content_type, "error": res.error,
                "retry_after": res.retry_after,
            },
        )
    )
    await db.commit()


# HTTP statuses worth retrying: rate-limit + the 5xx family (incl. common Cloudflare
# edge codes). Anything else that produced a definite answer (404/403/401/400/406,
# or a 2xx that simply wasn't RDF) is permanent and never re-checked.
_RETRYABLE_STATUSES = ("429", "500", "502", "503", "504", "520", "522", "524")


async def _retryable_resolvability_ids(db, *, limit: int, now=None) -> list[str]:
    """Ontology ids whose last resolvability check was a TRANSIENT failure
    (429/5xx, or a fetch error with no HTTP status) and that are not inside a
    Retry-After cooldown. Oldest-checked first so the backlog rotates fairly.

    Permanent failures (404/403/200-not-RDF) and already-resolvable rows are
    excluded, so the re-check loop only ever retries recoverable states.
    """
    from datetime import datetime, timezone

    from sqlalchemy import bindparam, text

    now = now or datetime.now(timezone.utc)
    bind = db.get_bind()
    is_pg = bind is not None and bind.dialect.name == "postgresql"
    # The retry_after cooldown compares an ISO timestamp stored in JSON against
    # `now`. On Postgres cast to timestamptz; on sqlite compare the ISO strings
    # lexically (correct for UTC ISO-8601) and bind `now` as its ISO string.
    if is_pg:
        cooldown = "(resolve_detail->>'retry_after')::timestamptz <= :now"
        now_param = now
    else:
        cooldown = "resolve_detail->>'retry_after' <= :now"
        now_param = now.isoformat()
    stmt = text(f"""
        SELECT id FROM ontologies
        WHERE resolvable IS FALSE
          AND (
            resolve_detail->>'http_status' IN :statuses
            OR (resolve_detail->>'http_status' IS NULL AND resolve_detail->>'error' IS NOT NULL)
          )
          AND (resolve_detail->>'retry_after' IS NULL OR {cooldown})
        ORDER BY resolve_checked_at ASC NULLS FIRST
        LIMIT :lim
    """).bindparams(bindparam("statuses", expanding=True))
    rows = (await db.execute(
        stmt, {"statuses": list(_RETRYABLE_STATUSES), "now": now_param, "lim": limit}
    )).all()
    return [str(r.id) for r in rows]


async def _recheck_batch(db, *, limit, min_host_interval_s, sleep, apply, clock=None) -> int:
    """Re-check a capped batch of transient-failure ontologies, spacing requests
    to the same host by >= `min_host_interval_s` so we never burst a shared host
    (w3id.org, OBO PURLs). Requests to *different* hosts are not spaced.

    `sleep(seconds)`, `apply(db, ontology_id)`, and `clock()` are injected for
    testability; production passes `time.sleep`, `_apply_resolvability`, and
    `time.monotonic`. Using a real monotonic clock credits the seconds each HTTP
    check already took toward the per-host interval, so we only sleep the
    remainder. Returns the number of ontologies re-checked.
    """
    import time as _t
    from urllib.parse import urlparse

    from sqlalchemy import select

    from ontoexplorer.models.db import Ontology

    clock = clock or _t.monotonic
    ids = await _retryable_resolvability_ids(db, limit=limit)
    if not ids:
        return 0
    rows = (await db.execute(
        select(Ontology.id, Ontology.iri).where(Ontology.id.in_(ids))
    )).all()
    last_hit: dict[str, float] = {}
    for oid, iri in rows:
        host = (urlparse(iri).hostname or "").lower()
        if host in last_hit:
            wait = min_host_interval_s - (clock() - last_hit[host])
            if wait > 0:
                sleep(wait)
        await apply(db, str(oid))
        last_hit[host] = clock()
    return len(rows)


@celery_app.task(name="ontoexplorer.recheck_resolvability", time_limit=600)
def recheck_resolvability(limit: int = 60, min_host_interval_s: float = 2.0) -> dict:
    """Beat task: politely re-check transient-failure ontologies (429/5xx/timeout),
    spacing same-host requests so we never rate-limit ourselves again. A single
    serial worker drains a small capped batch per run; over a few runs the
    throttled hosts clear and the ontologies flip to their true resolvable state."""
    import time

    from ontoexplorer.database import make_celery_db_session

    async def _run() -> int:
        async with make_celery_db_session()() as db:
            return await _recheck_batch(
                db, limit=limit, min_host_interval_s=min_host_interval_s,
                sleep=time.sleep, apply=_apply_resolvability,
            )

    n = asyncio.run(_run())
    log.info("recheck_resolvability", rechecked=n)
    return {"rechecked": n}


@celery_app.task(name="ontoexplorer.snapshot_fair_fleet", time_limit=300)
def snapshot_fair_fleet() -> dict:
    """Daily: capture the fleet-wide FAIR aggregate into fair_snapshots for
    fairness-over-time. Idempotent per UTC day. Reads the precomputed per-version
    fair_* cache (self-healing any NULL rows), so this is cheap."""
    async def _run():
        from ontoexplorer.database import AsyncSessionLocal
        from ontoexplorer.modules.fair.snapshot import capture_fair_snapshot
        async with AsyncSessionLocal() as db:
            return await capture_fair_snapshot(db)

    result = asyncio.run(_run())
    log.info("snapshot_fair_fleet", **result)
    return result


@celery_app.task(name="ontoexplorer.check_ontology_resolvable", time_limit=60)
def check_ontology_resolvable(ontology_id: str) -> dict:
    """Celery entry point: dereference-check one ontology's IRI via conneg."""
    from ontoexplorer.database import make_celery_db_session

    async def _run():
        async with make_celery_db_session()() as db:
            await _apply_resolvability(db, ontology_id)

    asyncio.run(_run())
    return {"ontology_id": ontology_id}


def _dispatch_resolvability_check(ontology_id: str) -> None:
    """Fire the IRI resolvability (conneg) check; never let a dispatch error block
    the ingest-ready path."""
    try:
        check_ontology_resolvable.delay(ontology_id)
    except Exception:
        log.warning("resolvability_dispatch_failed", ontology_id=ontology_id)


@celery_app.task(name="ontoexplorer.refresh_owl_profile", time_limit=300)
def refresh_owl_profile(version_id: str, ontology_id: str) -> dict:
    """Rebuild ONLY the owl_profile:{version_id} Redis cache.

    Cheaper alternative to a full index_ontology when the only thing that
    needs updating is the OWL profile classification (e.g. after a detector
    change). Does NOT touch the search index or queue embeddings.

    Mirrors the index path's profile step: load the stored ontology FILE and run
    the content-based horned-profile detector (`detect_profiles(content, fmt)`);
    the language tier comes from cheap ASKs against the store. (The previous
    `detect_profiles(store, graph_iri=…)` call never matched the detector's
    signature after the horned-profile rewrite — this task was a no-op/raise.)
    """
    import json as _json
    from sqlalchemy import update as _upd
    from ontoexplorer.database import make_celery_db_session
    from ontoexplorer.models.db import OntologyVersion as _OV
    from ontoexplorer.modules.owl_profile.cache import owl_profile_cache_key
    from ontoexplorer.modules.owl_profile.compute import compute_owl_profile_payload
    from ontoexplorer.modules.search.indexer import _get_redis, _SEARCH_TTL

    async def _run():
        async with make_celery_db_session()() as db:
            payload = await compute_owl_profile_payload(db, version_id, ontology_id)
            if payload is None:
                return None
            await db.execute(
                _upd(_OV).where(_OV.id == version_id).values(
                    owl_profile=payload,
                    # Invalidate the derived FAIR cache — owl_profile feeds I1/I2.
                    fair_overall=None, fair_f=None, fair_a=None,
                    fair_i=None, fair_r=None, fair_checks=None))
            await db.commit()
            return payload

    payload = asyncio.run(_run())
    if payload is None:
        log.warning("owl_profile_refresh_skipped_no_file", version_id=version_id)
        return {"status": "skipped", "version_id": version_id, "reason": "no stored file"}

    _get_redis().setex(owl_profile_cache_key(version_id), _SEARCH_TTL, _json.dumps(payload))
    log.info("owl_profile_refresh_done", version_id=version_id)
    return {"status": "done", "version_id": version_id,
            "language": payload["language"]["tier"],
            "verdicts": {p: (payload.get(p) or {}).get("in_profile") for p in ("el", "rl", "ql", "dl")}}


@celery_app.task(name="ontoexplorer.refresh_stale_inferred_diffs")
def refresh_stale_inferred_diffs() -> dict:
    """Safety net: catch diffs whose inferred half is stale because the
    inline re-queue hook in reason_ontology failed (e.g. worker crash).

    For each OntologyDiff with status='ready', if either side's
    inferred_status is not 'ready' AND that side's reasoning job is now
    'done', re-queue compute_diff.
    """
    from ontoexplorer.database import make_celery_db_session

    async def _run():
        async with make_celery_db_session()() as db:
            await _refresh_stale_inferred_diffs_body(db)

    try:
        asyncio.run(_run())
        return {"status": "done"}
    except Exception as exc:
        log.exception("refresh_stale_inferred_diffs_failed", error=str(exc))
        return {"status": "failed", "error": str(exc)}


async def _refresh_stale_inferred_diffs_body(db) -> int:
    """Returns the count of diffs/comparisons re-queued."""
    from sqlalchemy import select
    from ontoexplorer.models.db import OntologyComparison, OntologyDiff
    from ontoexplorer.modules.diff.compute import _reasoning_status_for_version

    requeued = 0

    diffs = (await db.execute(
        select(OntologyDiff).where(OntologyDiff.status == "ready")
    )).scalars().all()
    for row in diffs:
        inferred_status = (row.summary or {}).get("inferred_status", {})
        for side, vid in (
            ("from_version", row.version_from_id),
            ("to_version", row.version_to_id),
        ):
            if inferred_status.get(side) != "ready":
                current = await _reasoning_status_for_version(db, vid)
                if current == "ready":
                    log.info(
                        "beat_requeue_stale_diff",
                        diff_id=row.id,
                        version_id=vid,
                        side=side,
                    )
                    compute_diff.delay(
                        row.version_from_id, row.version_to_id, row.ontology_id
                    )
                    requeued += 1
                    break

    comparisons = (await db.execute(
        select(OntologyComparison).where(OntologyComparison.status == "ready")
    )).scalars().all()
    for row in comparisons:
        inferred_status = (row.summary or {}).get("inferred_status", {})
        for side, vid in (
            ("from_version", row.version_from_id),
            ("to_version", row.version_to_id),
        ):
            if inferred_status.get(side) != "ready":
                current = await _reasoning_status_for_version(db, vid)
                if current == "ready":
                    log.info(
                        "beat_requeue_stale_comparison",
                        comparison_id=row.id,
                        version_id=vid,
                        side=side,
                    )
                    compute_ontology_comparison.delay(
                        row.version_from_id, row.version_to_id
                    )
                    requeued += 1
                    break
                    break  # one re-queue per row is enough
    return requeued


@celery_app.task(name="ontoexplorer.refresh_reuse", time_limit=300)
def refresh_reuse(version_id: str, ontology_id: str) -> dict:
    """Rebuild ONLY the reuse:{version_id} Redis cache.

    Cheaper alternative to a full index_ontology when only the reuse report
    needs updating (e.g. after a detector bug fix). Does NOT touch the
    search index, OWL profile cache, or queue embeddings.
    """
    import json as _json

    from sqlalchemy import update as _upd

    from ontoexplorer.database import make_celery_db_session
    from ontoexplorer.models.db import OntologyVersion as _OV
    from ontoexplorer.modules.reuse.cache import reuse_cache_key
    from ontoexplorer.modules.reuse.compute import compute_reuse_payload
    from ontoexplorer.modules.search.indexer import _get_redis, _SEARCH_TTL

    async def _run():
        async with make_celery_db_session()() as db:
            payload = await compute_reuse_payload(db, version_id, ontology_id)
            if payload is None:
                return None
            await db.execute(
                _upd(_OV).where(_OV.id == version_id).values(
                    reuse=payload,
                    # Invalidate the derived FAIR cache — reuse feeds I3/I4/R5.
                    fair_overall=None, fair_f=None, fair_a=None,
                    fair_i=None, fair_r=None, fair_checks=None))
            await db.commit()
            return payload

    payload = asyncio.run(_run())
    if payload is None:
        log.warning("reuse_refresh_skipped_version_gone", version_id=version_id)
        return {"status": "skipped", "version_id": version_id, "reason": "version gone"}

    _get_redis().setex(reuse_cache_key(version_id), _SEARCH_TTL, _json.dumps(payload))
    log.info("reuse_refresh_done", version_id=version_id)
    return {
        "status": "done",
        "version_id": version_id,
        "imports_count": len(payload.get("imports", [])),
        "mireot_terms_count": len(payload.get("mireot_terms", [])),
        "sources_reused": len(payload.get("term_iri_reuse", {})),
    }




@celery_app.task(name="ontoexplorer.backfill_metadata")
def backfill_metadata() -> dict:
    """Re-derive FAIR metadata for every non-deprecated version into the metadata
    store.

    Runs on the write queue (worker-heavy is the sole RW opener of the metadata
    store). Used to repopulate after the Fuseki -> in-process-store migration:
    the DCAT/VoID/PROV records are regenerable from Postgres + the content store,
    so nothing was lost by dropping Fuseki's TDB2. Idempotent — write_version_metadata
    clears each version's records before rewriting.
    """
    import asyncio

    from sqlalchemy import select

    from ontoexplorer.database import make_celery_db_session
    from ontoexplorer.models.db import Ontology, OntologyVersion
    from ontoexplorer.clients.metadata_store import delete_graph as _drop_graph
    from ontoexplorer.clients.metadata_store import flush as _flush_meta
    from ontoexplorer.modules.ingestion.pipeline import _write_fair_metadata
    from ontoexplorer.modules.ingestion.source_resolver import ResolvedSource, SourceMode
    from ontoexplorer.modules.metadata.metadata_writer import META_GRAPH, PROV_GRAPH

    async def _run() -> dict:
        attempted = 0
        # Clear the shared catalogue/provenance graphs first so this is a clean
        # re-derive, not an append onto whatever (possibly stale, e.g. old IRI
        # shapes) is already there. Per-version graphs are replaced by each write.
        await _drop_graph(META_GRAPH)
        await _drop_graph(PROV_GRAPH)
        await _flush_meta()
        async with make_celery_db_session()() as db:
            rows = (await db.execute(
                select(OntologyVersion, Ontology)
                .join(Ontology, Ontology.id == OntologyVersion.ontology_id)
                .where(OntologyVersion.status.notin_(("deprecated", "failed", "pending")))
            )).all()
            for version, ont in rows:
                # source is only used for the PROV activity's source URL + mode;
                # the content the builders read comes from the Oxigraph store.
                source = ResolvedSource(
                    data=b"", content_type=None,
                    final_url=version.source_url,
                    mode=SourceMode.URL if version.source_url else SourceMode.BYTES,
                )
                await _write_fair_metadata(
                    ontology_id=ont.id, version_id=version.id,
                    ontology_iri=ont.iri, version=version, source=source,
                    triple_count=version.triple_count or 0,
                )
                attempted += 1
        return {"attempted": attempted}

    result = asyncio.run(_run())
    log.info("backfill_metadata_complete", **result)
    return result
