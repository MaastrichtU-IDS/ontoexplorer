# Federated Sources — overview tab + admin peer management

**Status:** design (approved for Phase 1 build pending)
**Date:** 2026-12-01
**Mockup:** https://claude.ai/artifact/QyymownuDRqgnah9tnNtwt

## Intent / why

OntoExplorer federates ontology search across peers (the GitHub catalogue, AgroPortal),
but the federation is invisible except as extra rows in a `/ontologies` search. Operators
and visitors have no way to see *which* catalogues exist, whether they're reachable, how
big they are, or to manage them. This adds a **Sources** tab to `/ontologies` that presents
the federation as a browsable directory, and lets an admin add/remove federated peers at
runtime.

## Goals

- **Overview:** one card per catalogue (the local instance + each federated peer) showing
  label, source type/adapter, **total ontology count**, live health (ok / slow / unreachable),
  latency, and last-checked time; an aggregate strip (catalogues, peers, total reachable,
  "N of N responding"); per-peer actions **Search this source** (jump to the list tab with the
  Repository filter preset to that peer) and **Open ↗** (the peer's UI). Renders immediately on
  tab open, no search required. Degrades gracefully: an unreachable peer is still named, with
  no count and a Retry.
- **Admin management:** an authenticated admin can add, edit, disable, and remove *federated*
  peers at runtime; the view reflects changes without a redeploy.

## Non-goals / anti-goals

- Not monitoring/alerting — health is a cached, point-in-time probe, not a time series.
- Not a public peer-submission flow — mutations are admin-only.
- **Config peers are never deleted via the UI** — peers defined in `FEDERATION_PEERS_JSON`
  stay GitOps-owned; the UI may only *disable* them. A stray UI action must not drop a
  demo peer.
- **No raw secrets in Postgres** — a peer's auth token never lands in the database.

## Decisions (locked)

1. **Rich read endpoint**, server-side probed + Redis-cached — not query-reactive.
2. **Admin add/remove** at runtime (persisted), in addition to the read overview.
3. **Hybrid source of truth:** config peers (immutable, disable-only) ∪ DB peers (full CRUD).
4. **Vault-reference secrets:** a peer names an env-var holding its token (Vault→VSO→env),
   never the token itself. This is *already* how `PeerAuth.secret_ref` + `auth.resolve_secret()`
   work, so DB peers reuse it unchanged.

## Architecture

### Peer source of truth (hybrid)

`get_federation_peers()` (today: parses `FEDERATION_PEERS_JSON` only) becomes
`config_peers ∪ db_peers`:

- **Config peers** — unchanged loader; `managed_by="config"`; immutable; may be *disabled*
  via a small overlay (see below) but never edited or deleted through the API.
- **DB peers** — new `federation_peers` table; `managed_by="db"`; full CRUD.
- **Precedence:** a config peer `id` always wins; a DB peer may not shadow a config `id`
  (rejected at create). Disabled peers are excluded from both the search fan-out and the
  health probe, and shown greyed in the directory.

Every caller of `get_federation_peers()` (search fan-out in `federation/service.py`, the
harvest source resolver, the new catalogues endpoint) transparently gets the merged list.

### `federation_peers` table (migration)

Columns mirror the `Peer`/`PeerAuth` dataclasses so a row maps 1:1 to a `Peer`:
`id` (uuid pk), `peer_id` (slug, unique, not colliding any config id), `label`, `base_url`,
`mod_path`, `adapter`, `ui_url` (nullable), `timeout_ms`, `enabled` (bool, default true),
`auth_kind` (nullable), `auth_secret_ref` (nullable — an **env-var name**, never a secret),
`auth_name` (nullable), `created_at`, `created_by`, `updated_at`.

Disabling a **config** peer: a tiny `federation_peer_overrides` table (`peer_id` unique,
`disabled` bool) — kept separate because config peers have no DB row to flag. (Builder may
instead fold this into a single `federation_peers` row with `managed_by` if cleaner; the
constraint that matters is config peers can't be edited/deleted, only disabled.)

### Secrets (Vault-reference — reuses existing mechanism)

A DB peer with auth stores `auth_kind` + `auth_secret_ref` (+ optional `auth_name`), exactly
the `PeerAuth` shape. `auth.resolve_secret()` already reads `os.environ[secret_ref]` at call
time, with the value delivered by Vault→VSO→env. Consequence (documented, not a bug): adding
an *authenticated* runtime peer requires the token to exist in Vault→VSO→env first (a one-time
infra step); the DB row only references the env-var name. Public peers need no such step.
No live-Vault client is added to the app, and no secret is ever written to Postgres.

### Read endpoint — `GET /api/v1/federation/catalogues`

- **Local card:** total from the same source `/ontologies?limit=1` uses (`versions`/`entity_index`
  count), label "OntoExplorer", `kind="local"`.
- **Per enabled peer:** probe the peer's collection (`{base_url}{mod_path}/artefacts` with the
  smallest page, authed via `resolve_secret`); parse `hydra:totalItems` for the total (fallback:
  `null`/unknown if absent — card still renders); `status` ∈ ok/empty/timeout/error/unauthorized;
  `took_ms`. Concurrent fan-out under an overall budget, reusing `federation/service.py`'s
  partial-failure + SSRF-guarded transport patterns.
- **Disabled/config directory:** the response also lists disabled and config peers (with
  `enabled=false` / `managed_by`) so the admin UI can show and re-enable them; health is probed
  only for enabled peers.
- **Cache:** per-peer Redis key, ~5 min TTL, best-effort (any Redis error = miss), like the
  existing fan-out cache. The "checked N ago" label is derived from the cache timestamp so it's
  honest about staleness.
- **Response:** `{ catalogues: [{ id, label, kind, managed_by, type, base_url, ui_url,
  enabled, status, took_ms, total, checked_at }], peers_total, peers_responding }`.

### Admin endpoints (auth-gated)

- `POST /api/v1/federation/peers` — create a DB peer. Validates: slug unique and not a config
  id; `base_url` https + SSRF-guarded (reuse the client's guard — reject private/internal);
  `adapter` in the known set; `mod_path` shape; if auth given, `auth_secret_ref` names an env
  var. Optional "test connection" probe on create.
- `PATCH /api/v1/federation/peers/{peer_id}` — edit a DB peer, or set `enabled` on a config or
  DB peer (config → writes the override).
- `DELETE /api/v1/federation/peers/{peer_id}` — DB peer only (config → 409, "disable instead").
- **Authz:** admin role (Keycloak ids3 realm) or the admin API key — align with the #368 auth
  migration state at build time. Mutations record `created_by`.

### Frontend

- New `'sources'` tab in `Ontologies.tsx` (`TAB_LABELS`, tab list, lazy `FederatedSources.tsx`).
- Fetches `/federation/catalogues`; renders the aggregate strip + card grid from the mockup,
  with loading / empty / error states.
- **Search this source** → `setTab('list')` + set the `repos` filter (shipped in #489's Repository
  filter) to the peer id.
- **Admin-only** (role from the auth context): a `+ Add peer` form (label, base_url, mod_path,
  adapter, ui_url, optional auth kind + secret-ref env-var name), per-DB-peer edit/disable/remove,
  and a disable toggle for config peers.

## Review focus (edge cases the tests must pin)

- Peer whose `/artefacts` lacks `hydra:totalItems` → total `null`, card still renders.
- Unreachable / timeout peer → named, no count, excluded from `peers_responding`, Retry.
- `auth_secret_ref` names a missing env var → peer flagged (status `unauthorized`/misconfigured),
  endpoint does not crash (mirrors `resolve_secret`'s existing degrade-to-unauth behavior).
- DB `peer_id` colliding with a config id → create rejected.
- Disabled peer → excluded from fan-out search *and* health probe; shown greyed; re-enableable.
- Admin `base_url` pointing at a private/internal host → rejected by the SSRF guard.
- Cache staleness vs the "checked N ago" label — label derived from the cached timestamp.
- DELETE on a config peer → 409 with "disable instead".

## Phasing

- **Phase 1 (demo-ready):** read endpoint over config peers only (no DB, no migration) + the
  Sources tab (read-only). Ships the whole overview; fastest path to the demo.
- **Phase 2:** `federation_peers` table + overrides + CRUD endpoints + admin UI + the
  authed-peer infra note.

## Left to the builder

- Exact admin authz (Keycloak role name vs admin API key) — confirm against #368 at build time.
- Whether config-peer disable is a separate `federation_peer_overrides` table or folded into
  `federation_peers` — either satisfies "config peers are disable-only".
- The smallest-page probe shape per adapter (`?limit=1` vs MOD-API pagesize param).
