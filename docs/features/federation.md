# MOD-API federation

OntoExplorer can search other ontology catalogues as well as its own. A search with federation on also queries each configured remote catalogue ("peer") through its MOD-API and shows the matches next to the local ones, each labelled with the catalogue it came from. Nothing remote is stored: federated rows link out to the peer's own page.

OntoExplorer also serves the MOD-API itself (`/mod/*`, see `ontoexplorer/api/mod.py`), so any OntoExplorer instance can be a peer of another. Issue: [#415](https://github.com/MaastrichtU-IDS/ontoexplorer/issues/415). Design: [`../superpowers/specs/2026-11-24-mod-api-federation-design.md`](../superpowers/specs/2026-11-24-mod-api-federation-design.md).

## Using it

- **`/ontologies`**: type at least 2 characters in the search box. The **Repository** chips then list `All`, `OntoExplorer` (this instance, the default) and every peer that answered. Pick a peer or `All` to show its matches. Federated rows come first, each with a source chip, and open the peer's page in a new tab.
- **Home page**, ontology search mode: tick **Include federated catalogues**. Remote matches appear in a separate "other catalogues" section under the local results, with a line saying how many catalogues responded.
- **API**: `GET /api/v1/ontologies?q=<text>&federated=true`. Remote matches come back in a separate `federated` block, never inside `ontologies`:

  ```json
  {
    "ontologies": [ "...local rows, unchanged..." ],
    "federated": {
      "catalogues": [
        {"id": "agroportal", "label": "AgroPortal", "status": "ok", "count": 5, "took_ms": 5130}
      ],
      "results": [
        {"iri": "...", "acronym": "PPDO", "title": "...", "description": "...",
         "source": {"id": "agroportal", "label": "AgroPortal"},
         "source_landing_url": "https://...", "remote": true}
      ]
    }
  }
  ```

  Federation runs only when `federated=true`, `q` is set, `offset` is 0 and federation is enabled on the server. Otherwise the response is the plain local list. Local filters (profile, language, reuse) and paging apply to local rows only.

## What a search does

1. Every peer is queried in parallel at `{base_url}{mod_path}/artefacts?q=<q>&page_size=<n>`. If a peer returns 404 there, it is retried at `{mod_path}/search/metadata?q=<q>`.
2. The peer's JSON-LD is parsed into rows: IRI, acronym, title, description, homepage, license.
3. Rows whose IRI is already in the local catalogue are dropped, because the local copy is the one you can browse.
4. Rows that don't contain the query in their title, acronym, IRI or description are dropped. Some peers ignore `?q` and return their whole catalogue (AgroPortal does), so this keeps only real matches.
5. The remaining rows are ordered by match quality: exact acronym or title first, then substring matches. Each peer's own order is kept within a tier. Each peer contributes at most `FEDERATION_MAX_RESULTS_PER_PEER` rows.
6. Each peer's answer is cached in Redis for `FEDERATION_CACHE_TTL_S`, keyed by peer and normalised query.

A row links to the peer's own page for the artefact when the peer has a `ui_url`, otherwise to the artefact's declared homepage or `dcat:landingPage`, otherwise to the peer's MOD-API record. `ui_url` goes first because a declared homepage comes from the peer's metadata as-is and can point anywhere (AgroPortal's CROPUSAGE declares the W3C SKOS spec). The declared homepage is still returned in `homepage`.

### Slow or failing peers

A peer never fails the request. Each peer gets a `status` in `federated.catalogues`:

| status | meaning |
|---|---|
| `ok` | answered with matches |
| `empty` | answered, no matches |
| `timeout` | did not answer within its `timeout_ms` or the overall `FEDERATION_FANOUT_TIMEOUT_MS` budget |
| `error` | anything else: HTTP error, 401/403 (missing or bad API key), blocked redirect, oversize or unparseable response |

The API waits for the fan-out (up to the overall budget) before answering a `federated=true` request. `/ontologies` and the Home page send that request separately from the local one, so local results show at once and federated ones appear when they arrive.

## Configuration

All settings are environment variables (in production, the `ontoexplorer-config` configmap in the services repo).

| Variable | Default | |
|---|---|---|
| `FEDERATION_ENABLED` | `false` | Turns on the `federated=true` fan-out |
| `FEDERATION_PEERS_JSON` | empty | JSON list of peers, see below |
| `FEDERATION_FANOUT_TIMEOUT_MS` | `8000` | Overall budget for one fan-out |
| `FEDERATION_CACHE_TTL_S` | `300` | Per-peer response cache |
| `FEDERATION_MAX_RESULTS_PER_PEER` | `25` | Rows kept per peer |
| `FEDERATION_MAX_RESPONSE_BYTES` | `2097152` | A larger peer response is aborted |
| `FEDERATION_MAX_REDIRECTS` | `3` | Redirect hops followed per request |

A peer entry:

```json
{
  "id": "agroportal",
  "label": "AgroPortal",
  "base_url": "https://data.agroportal.eu",
  "mod_path": "/mod-api",
  "adapter": "mod",
  "timeout_ms": 15000,
  "auth": {"kind": "apikey_param", "name": "apikey", "secret_ref": "AGROPORTAL_API_KEY"},
  "ui_url": "https://agroportal.lirmm.fr/ontologies/{acronym}"
}
```

- `id`, `base_url` are required. `base_url` must be http(s) with no credentials in it.
- `mod_path`: where the peer's MOD-API lives under `base_url` (OntoExplorer: `/mod`).
- `adapter`: response parser. `mod` (default; also used for OntoExplorer peers) or `dcat2`. Unknown names fall back to `mod`.
- `timeout_ms`: per-peer timeout, default 5000. The overall fan-out budget still applies.
- `auth`: optional. `apikey_param` sends the key as a query parameter (`name`, default `apikey`; OntoPortal style). `bearer` sends `Authorization: Bearer`. `secret_ref` is the **name** of the environment variable holding the key, never the key itself. In production the key comes from Vault through `ontoexplorer-secrets`.
- `ui_url`: optional link template for this peer's rows, used ahead of a declared homepage. `{acronym}` is substituted.

Bad JSON or a bad entry is logged and skipped. It never stops the app from starting. The same peer list is used by the gated MOD-API harvest (`HARVEST_PEER_ID`), which is a separate feature and is not enabled by `FEDERATION_ENABLED`.

## Security

- Requests go only to the configured peers. The API takes a boolean, never a URL, so users cannot point the server at an address.
- All requests use the guarded transport (`ontoexplorer/clients/fetch_guard.py`): DNS pinning, private and metadata IPs blocked, egress proxy.
- Redirects are followed by hand. Every hop must stay on a configured peer's host and is checked by the guard, and any https to http downgrade is refused, even to the same host, so an API key is never sent in cleartext or to another host.
- Responses are streamed and cut off at `FEDERATION_MAX_RESPONSE_BYTES`.
- Remote values are untrusted. The parser keeps only `http(s)` homepage and landing-page URLs, and both UI components link a row only when its URL is `http(s)` (`frontend/src/lib/safeUrl.ts`).

## Code

- `ontoexplorer/modules/federation/`: `config.py` (peers), `client.py` (HTTP, redirects, size cap, auth), `adapters.py` (JSON-LD parsing), `service.py` (fan-out, cache, filtering, ranking), `models.py`.
- API: `list_ontologies` in `ontoexplorer/api/ontologies.py`.
- UI: `frontend/src/pages/Ontologies.tsx` (Repository chips), `frontend/src/pages/Home.tsx` and `frontend/src/components/FederatedResults.tsx`.
- Tests: `tests/unit/test_federation_*.py`, `frontend/src/pages/__tests__/federation.test.tsx`.
