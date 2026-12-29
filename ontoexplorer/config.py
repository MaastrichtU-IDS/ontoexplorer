from functools import lru_cache

from pydantic import AliasChoices, AnyHttpUrl, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Application
    app_name: str = "OntoExplorer"
    app_url: AnyHttpUrl = "http://localhost:8000"  # type: ignore[assignment]
    frontend_url: str = "http://localhost:5173"
    debug: bool = False
    # Deployment environment. Settings.validate_production() refuses to boot
    # when this is "production" and any insecure default is still in place
    # (JWT key, AUTH_BYPASS, etc.). Accepted values:
    #   development | staging | production
    environment: str = "development"

    # Build provenance — injected at Docker build time from CI (git ref + sha).
    # Empty in local/dev; the /api/v1/version endpoint then falls back to the
    # packaged __version__ for the ref.
    git_ref: str = ""
    git_sha: str = ""

    # Postgres
    database_url: str = "postgresql+asyncpg://ontoexplorer:ontoexplorer@localhost:5432/ontoexplorer"

    # Redis / Celery
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/0"
    celery_result_backend: str = "redis://localhost:6379/1"

    # MinIO
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    minio_secure: bool = False
    minio_ontologies_bucket: str = "ontologies"
    minio_imports_bucket: str = "imports"
    # Staging area for file uploads: the API streams the upload here and passes
    # only the object key to the ingest task, instead of shipping the bytes
    # (hex-encoded, ~2x) through the Celery/Redis broker.
    minio_uploads_bucket: str = "uploads"
    # Periodic snapshots of processed aggregates (e.g. usage_daily) live here so
    # the stats survive a bad migration / accidental drop / postgres-PVC loss.
    minio_backups_bucket: str = "backups"
    # Pinned so the client never issues a live GET /{bucket}?location= to
    # discover it. That probe is pure latency on every signing path, and when it
    # ran against an endpoint the cluster could not reach it failed outright.
    minio_region: str = "us-east-1"

    # Oxigraph (embedded content triplestore) — path to data directory
    oxigraph_data_path: str = "/data/oxigraph"
    oxigraph_read_only: bool = False  # set True in API container; worker keeps write access

    # Oxigraph-as-a-service (spike, see docs/design/2026-09-oxigraph-as-a-service.md):
    # when set, API-process content SPARQL is proxied to this HTTP endpoint (an
    # `oxigraph serve` server) instead of the embedded RocksDB, so the API can be
    # stateless and scale horizontally. Empty = embedded (current behaviour).
    oxigraph_http_endpoint: str = ""
    # Metadata store HTTP endpoint (oxigraph-as-a-service; empty = embedded).
    metadata_http_endpoint: str = ""

    # Metadata triplestore (embedded pyoxigraph, replaced Jena Fuseki) — a
    # separate store from the content one; serves /sparql. Same RW/RO model as
    # oxigraph (governed by oxigraph_read_only: worker RW, API RO secondary).
    metadata_store_path: str = "/data/metadata"

    sparql_query_timeout_seconds: int = 30

    # Reasoning service (pluggable backends: rustdl (default), konclude, km;
    # ELK_SERVICE_* env names kept as deprecated aliases)
    reasoner_service_url: str = Field(
        default="http://localhost:8001",
        validation_alias=AliasChoices("REASONER_SERVICE_URL", "ELK_SERVICE_URL"),
    )
    reasoner_service_timeout: int = Field(
        default=3600,  # seconds — large ontologies (GO) can take >10 min
        validation_alias=AliasChoices("REASONER_SERVICE_TIMEOUT", "ELK_SERVICE_TIMEOUT"),
    )
    # A reason job whose worker was killed (e.g. OOM) is never acked, so the broker
    # redelivers it every visibility_timeout, forever. Give up on a redelivered job
    # once this many runs in a row were interrupted; a new request still runs.
    reason_max_interruptions: int = 2
    # Reasoner selected for an ontology when the ingest request omits one. With km,
    # rustdl takes over when km fails or gives an incomplete answer.
    default_reasoner: str = "km"

    # Anthropic
    anthropic_api_key: str = ""

    # Embeddings: OpenAI-compatible /v1/embeddings endpoint (e.g. LiteLLM),
    # with a local fallback endpoint.
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_model: str = "nomic-embed-text"
    embedding_fallback_base_url: str = "http://localhost:8090/v1"
    # Dedicated in-cluster QUERY embedder (a scalable llama.cpp tier, same model).
    # When set, query embeddings try it FIRST, then fall through to the LiteLLM
    # gateway, then the single-replica resilience fallback (#406). Document/corpus
    # embeddings do NOT use it — they stay on the gateway. Empty = disabled (queries
    # use the gateway as before).
    embedding_query_base_url: str = ""
    embedding_timeout_s: float = 30.0
    embedding_fallback_timeout_s: float = 120.0
    # Query-embedding cache (Redis): repeated/popular queries skip the embed call
    # entirely (#406). Keyed on (model_rev, query_prefix, text). 0 disables it.
    embedding_query_cache_ttl_s: int = 3600
    embedding_dim: int = 768
    embedding_doc_prefix: str = "search_document: "
    embedding_query_prefix: str = "search_query: "

    # Secret for the rotating daily salt used to dedup usage views/downloads.
    # Falls back to jwt_secret_key when unset. Never stored per-visitor.
    usage_hash_salt: str = ""

    # JWT / session
    jwt_secret_key: str = "change-me-in-production"
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 60
    jwt_refresh_token_expire_days: int = 30

    # OAuth — ORCID
    orcid_client_id: str = ""
    orcid_client_secret: str = ""
    orcid_sandbox: bool = False  # True → use sandbox.orcid.org

    # OAuth — GitHub
    github_client_id: str = ""
    github_client_secret: str = ""

    # OAuth — Google
    google_client_id: str = ""
    google_client_secret: str = ""

    # OIDC — platform Keycloak (the dedicated `ontoexplorer` realm, which brokers
    # ORCID/GitHub). Inert until KEYCLOAK_ISSUER is set (#368). Issuer is the realm
    # URL, e.g. https://keycloak.k8s.semanticscience.org/realms/ontoexplorer
    keycloak_issuer: str = ""
    keycloak_client_id: str = "ontoexplorer"
    keycloak_client_secret: str = ""
    # Optional shared secret for the SSF push endpoint (/auth/keycloak/ssf, #372).
    # When set, the endpoint also requires `Authorization: Bearer <secret>` on top
    # of the SET signature check. Empty = rely on the signature alone.
    keycloak_ssf_shared_secret: str = ""

    # Inbound GitHub webhook — set to the secret configured in the GitHub repo's webhook settings
    github_webhook_secret: str = ""

    # Admin access — comma-separated list of email addresses granted /admin access
    admin_emails: str = ""
    # Ontology upload allowlist — comma-separated emails permitted to add
    # ontologies (in ADDITION to admins). Empty => admins only.
    upload_allowed_emails: str = ""
    # Trust anchor for the upload role (#365): only a user with a verified email
    # may be GRANTED is_uploader via an approved maintainer request. Keycloak
    # populates email_verified (incl. the ORCID-no-email case via Review-Profile).
    # Set False to let an admin grant upload rights on discretion regardless
    # (escape hatch for a legacy/unverifiable account). Never gates admins or the
    # UPLOAD_ALLOWED_EMAILS allowlist, which bypass is_uploader entirely.
    require_verified_email_for_uploader: bool = True

    # Licenses the platform is cleared to host/redistribute (SPDX ids, comma-separated).
    # A submitted/declared ontology license is canonicalized to SPDX and must be in this
    # set to be published (#364). Excludes NonCommercial/NoDerivatives by default (they
    # restrict reuse). Empty => the compliance gate is OFF (any license allowed). Policy
    # call — adjust to the platform's actual compliance.
    compliant_licenses: str = (
        "CC0-1.0,"
        "CC-BY-4.0,CC-BY-3.0,CC-BY-2.5,CC-BY-2.0,"
        "CC-BY-SA-4.0,CC-BY-SA-3.0,CC-BY-SA-2.5,CC-BY-SA-2.0,"
        "MIT,Apache-2.0,BSD-3-Clause,GPL-3.0-only,GPL-3.0-or-later,"
        # Open Data Commons / public-domain data licenses: PDDL is public domain,
        # ODC-By is attribution, ODbL is share-alike (open, like the GPL-3.0 copyleft
        # already on this list). All three are open; the NC/ND CC variants stay off.
        "ODC-By-1.0,ODbL-1.0,PDDL-1.0,"
        # Standards-body permissive licenses (reuse + redistribution with notices):
        # W3C Software Notice and License 2002 (e.g. fresnel), OGC Software License 1.0
        # (e.g. ssn).
        "W3C,OGC-1.0"
    )
    # Pre-publish quality gate (#364): a newly-ingested version with fewer than this
    # many triples is held for review instead of auto-published. Only applies at the
    # first ingested->ready transition, never to an already-public version.
    min_triples_for_publish: int = 1
    # Held-draft lifecycle (#364 Phase 3). A version left in needs_review is nudged
    # (one reminder email to the owner) once it has been held this many days, and
    # auto-deprecated (reversibly — the owner can reactivate it) once held this many
    # days. Set either to 0 to disable that stage.
    held_nudge_days: int = 14
    held_retire_days: int = 60

    # Development auth bypass — set AUTH_BYPASS=true to skip OAuth for local dev
    auth_bypass: bool = False

    # Prometheus
    enable_metrics: bool = True

    # Logging
    log_level: str = "INFO"
    json_logs: bool = True

    # Ingestion — hard ceiling on a fetched ontology source (IRI/URL download).
    # Enforced while streaming, so an oversized source is abandoned mid-transfer
    # rather than buffered in full. Sized to admit the largest OBO ontologies
    # (DRON is ~674 MiB and growing); raise via INGEST_MAX_SOURCE_BYTES.
    ingest_max_source_bytes: int = 2 * 1024 * 1024 * 1024  # 2 GiB

    # Ingestion SSRF guard. By default every outbound ontology fetch (source
    # URL/IRI and owl:imports) must resolve to a public address; loopback,
    # link-local (incl. cloud metadata), private and reserved ranges are
    # refused, on the original request and on every redirect hop. Local
    # development that legitimately fetches localhost imports sets
    # INGEST_ALLOW_PRIVATE_FETCH=true, or names specific hosts in
    # INGEST_FETCH_ALLOW_HOSTS (comma-separated).
    ingest_allow_private_fetch: bool = False
    ingest_fetch_allow_hosts: str = ""

    # MOD-API
    mod_catalogue_title: str = "OntoExplorer Catalogue"
    mod_catalogue_description: str = "A FAIR ontology repository"
    mod_rate_limit_anon: int = 1000   # requests / day — unauthenticated (per IP)
    mod_rate_limit_auth: int = 10000  # requests / day — authenticated (per API key)

    # MOD-API federation: query remote MOD-API catalogues ("peers"). OFF by
    # default. Peers are a JSON list in FEDERATION_PEERS_JSON (see
    # ontoexplorer/modules/federation/config.py); a malformed value yields no
    # peers rather than failing boot. Secrets are never put in the JSON: a
    # peer's auth.secret_ref names an env var resolved at call time.
    federation_enabled: bool = False
    federation_peers_json: str = ""
    federation_fanout_timeout_ms: int = 8000      # overall budget for a fan-out
    federation_cache_ttl_s: int = 300             # per-peer response cache
    # Sources-tab overview probe cache: counts + health change slowly and a cold
    # probe can be slow (e.g. AgroPortal ~5s), so this is cached longer than the
    # per-query response cache to keep the directory snappy.
    federation_overview_cache_ttl_s: int = 900
    federation_max_results_per_peer: int = 25
    federation_max_response_bytes: int = 2 * 1024 * 1024  # per peer response
    federation_max_redirects: int = 3

    # --- Gated MOD-API harvest (Project 2; OFF by default) ---
    # When enabled, the harvest_peer task enumerates one federation peer's catalogue,
    # gates each candidate (dedup/license/quality) and enqueues admitted ones for
    # ingestion with source_catalogue provenance. Dry-run by default per invocation.
    harvest_enabled: bool = False
    harvest_peer_id: str = ""                # default federation peer id to harvest
    harvest_max_candidates: int = 50         # per-run cap on admitted candidates
    harvest_min_interval_ms: int = 1000      # min spacing between requests to the peer

    # --- GitHub discovery source (Project; OFF by default) ---
    # When enabled, the discover_github task enumerates GitHub-hosted ontology files
    # (curated seed repos + code search), license-filters them cheaply, and enqueues
    # admitted ones for ingestion with source_catalogue="github". The PAT is read
    # from GITHUB_API_TOKEN (value in Vault, never logged or persisted) and rides in
    # the Authorization header. Dry-run by default per invocation.
    github_discovery_enabled: bool = False
    github_api_token: str = ""
    github_seed_repos: str = ""          # comma-separated owner/repo (curated input)
    # PRIMARY input: repo topics (tree-walked, reaches large files + freshness).
    # empty => built-in defaults (owl,skos — measured as the ontology-dense, distinct topics).
    github_topics: str = ""              # comma-separated GitHub topics
    github_max_repos_per_topic: int = 25
    github_max_files_per_repo: int = 25   # bound one repo's share of the budget (breadth)
    # COMPLEMENT: file-content code search (untagged repos; <384 KB index ceiling).
    github_search_queries: str = ""      # comma-separated; empty => built-in defaults
    github_min_interval_ms: int = 6500   # ~10/min search politeness floor (code + repo search)
    github_rest_interval_ms: int = 750   # repo/tree REST floor (5000/hr, lighter than search)
    github_require_compliant_license: bool = True
    github_max_file_bytes: int = 8 * 1024 * 1024

    # Justification is session-only and cheap to request but dispatches an OWL
    # justification job with an 11-minute hard limit on the reasoner pool, so a
    # burst of requests can starve reasoning for everyone. Two per-user limits:
    # how many may run at once (burst protection — the real resource is
    # simultaneous long jobs), and how many per day (sustained-abuse ceiling).
    justification_max_inflight: int = 2
    justification_daily_limit: int = 200

    # Email (platform notifications + verification). With SMTP_HOST empty, messages
    # are LOGGED not sent (dev/test default — nothing leaves the cluster). Prod sets
    # the SMTP creds to actually send, from EMAIL_FROM.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    email_from: str = "info-ids@maastrichtuniversity.nl"

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, v: str) -> str:
        if not v.startswith("postgresql"):
            raise ValueError("database_url must be a PostgreSQL URL")
        return v

    def validate_production(self) -> list[str]:
        """Return a list of human-readable failure reasons when running in
        production with insecure defaults. Empty list = safe to boot.

        Called once at app startup; if any failure is reported, the process
        refuses to start instead of silently shipping with the default JWT
        secret or auth bypass enabled.
        """
        if self.environment != "production":
            return []
        problems: list[str] = []
        if self.jwt_secret_key == "change-me-in-production":
            problems.append(
                "JWT_SECRET_KEY is the placeholder default — set a long random "
                "value in the environment before booting in production."
            )
        if self.auth_bypass:
            problems.append(
                "AUTH_BYPASS=true is incompatible with ENVIRONMENT=production "
                "(every request would silently be treated as the dev user)."
            )
        return problems


def is_admin(user) -> bool:
    """Return True if user.email is in the ADMIN_EMAILS allowlist."""
    emails = {e.strip().lower() for e in get_settings().admin_emails.split(",") if e.strip()}
    return bool(user.email and user.email.lower() in emails)


def can_upload(user) -> bool:
    """Return True if the user may add ontologies: admins always; users granted
    the uploader role (is_uploader, via an approved maintainer request); plus any
    email in the UPLOAD_ALLOWED_EMAILS allowlist. Empty allowlist => admins only."""
    if is_admin(user):
        return True
    if getattr(user, "is_uploader", False):
        return True
    emails = {e.strip().lower() for e in get_settings().upload_allowed_emails.split(",") if e.strip()}
    return bool(user.email and user.email.lower() in emails)


@lru_cache
def get_settings() -> Settings:
    return Settings()
