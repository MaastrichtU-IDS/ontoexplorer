/**
 * Typed API client with automatic JWT refresh on 401.
 */

import { getAccessToken, refreshAccessToken, clearAccessToken } from './auth'

const BASE = '/api/v1'

// ── Error with status ─────────────────────────────────────────────────────────

export class ApiError extends Error {
  constructor(
    message: string,
    public status: number,
    public body: unknown,
  ) {
    super(message)
  }
}

// ── HTTP helpers ──────────────────────────────────────────────────────────────

// Core request against an ABSOLUTE app path (already including any prefix).
// Handles the bearer header + one refresh-on-401 retry + typed errors.
async function requestUrl<T>(url: string, options: RequestInit = {}): Promise<T> {
  // Cold load / lost in-memory token: bootstrap it from the refresh_token cookie
  // BEFORE sending, so authenticated actions (e.g. uploads, which the backend
  // accepts anonymously and would silently record with no owner) carry the
  // bearer token. Single-flighted in refreshAccessToken, so this is cheap.
  let token = getAccessToken()
  if (!token) token = await refreshAccessToken()
  const headers: Record<string, string> = {
    ...(options.headers as Record<string, string>),
  }
  // Don't set Content-Type for FormData (let browser set boundary)
  if (!(options.body instanceof FormData)) {
    headers['Content-Type'] = 'application/json'
  }
  if (token) headers['Authorization'] = `Bearer ${token}`

  let resp = await fetch(url, { ...options, headers })

  if (resp.status === 401) {
    // Only attempt refresh + redirect if we actually had a session.
    // For anonymous users hitting an auth-required endpoint on a public page,
    // surface the 401 to the caller instead of forcing a redirect to /login.
    if (token) {
      const newToken = await refreshAccessToken()
      if (newToken) {
        headers['Authorization'] = `Bearer ${newToken}`
        resp = await fetch(url, { ...options, headers })
      } else {
        clearAccessToken()
        window.location.href = '/login'
        throw new ApiError('Session expired', 401, null)
      }
    }
  }

  if (!resp.ok) {
    const body = await resp.json().catch(() => ({ detail: resp.statusText }))
    throw new ApiError(
      (body as Record<string, string>).detail ?? 'Request failed',
      resp.status,
      body,
    )
  }

  if (resp.status === 204) return undefined as T
  return resp.json()
}

// Request against the versioned API (routers mounted under /api/v1).
async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  return requestUrl<T>(`${BASE}${path}`, options)
}

// Request against the auth router, which is mounted at /auth (NOT under /api/v1).
async function authRequest<T>(path: string, options: RequestInit = {}): Promise<T> {
  return requestUrl<T>(path, options)
}

async function authFetch<T>(path: string): Promise<T> {
  const token = getAccessToken()
  const headers: Record<string, string> = {}
  if (token) headers['Authorization'] = `Bearer ${token}`
  const resp = await fetch(path, { headers })
  if (!resp.ok) throw new ApiError('Not authenticated', resp.status, null)
  return resp.json()
}

// ── Types ─────────────────────────────────────────────────────────────────────

export interface LangLabel {
  value: string
  lang: string | null
}

export interface OntologyLanguage {
  lang: string
  label_count: number
}

export interface DiffLiteralChange {
  predicate: string
  lang: string | null
  removed: string | null
  added: string | null
}

export interface DiffAxiomChange {
  op: 'added' | 'removed'
  axiom: string
  source: 'asserted' | 'inferred'
}

export type DiffEntityType =
  | 'class'
  | 'object_property'
  | 'data_property'
  | 'annotation_property'
  | 'individual'

export type ManchesterTextToken = { t: 'text'; v: string }
export type ManchesterIriToken  = { t: 'iri'; label: string; iri: string; in_ontology: boolean }
export type ManchesterToken     = ManchesterTextToken | ManchesterIriToken

export type ManchesterLine = {
  op: 'added' | 'removed' | null
  source: 'asserted' | 'inferred' | null
  tokens: ManchesterToken[]
}

export type ManchesterFrame = {
  lines: ManchesterLine[]
}

export interface DiffEntity {
  iri: string
  label: string | null
  entity_type: DiffEntityType
  // Backend omits these fields for added/removed entities — they only appear
  // on modified entities. Renderers must guard.
  literal_changes?: DiffLiteralChange[]
  axiom_changes?: DiffAxiomChange[]
  manchester_frame?: ManchesterFrame | null
}

export interface DiffSummary {
  added: number
  removed: number
  modified: number
  literal_changes: number
  axiom_changes: number
  asserted_axiom_changes: number
  inferred_axiom_changes: number
  by_entity_type: Record<DiffEntityType, { added: number; removed: number; modified: number }>
  inferred_status: {
    from_version: 'ready' | 'pending' | 'failed' | 'missing'
    to_version: 'ready' | 'pending' | 'failed' | 'missing'
  }
}

export interface OntologyDiff {
  status: 'pending' | 'ready' | 'failed'
  summary?: DiffSummary
  diff_data?: {
    added: DiffEntity[]
    removed: DiffEntity[]
    modified: DiffEntity[]
  }
  narrative: string | null
}

export interface OntologyComparison {
  status: 'pending' | 'ready' | 'failed'
  from_ontology_id: string
  to_ontology_id: string
  version_from_id: string
  version_to_id: string
  summary?: DiffSummary
  diff_data?: {
    added: DiffEntity[]
    removed: DiffEntity[]
    modified: DiffEntity[]
  }
}

export interface ComparisonPending {
  status: 'pending' | 'failed'
}

export interface UserProfile {
  id: string
  email: string | null
  display_name: string | null
  created_at: string
  is_admin: boolean
  is_uploader?: boolean
  connected_providers: string[]
  preferred_lang?: string | null
  lang_fallback_strategy?: string
}

// A durable record of one ontology submission (an ingestion job), enriched with
// the ontology/version it produced. `version.status` drives the outcome shown.
export interface Submission {
  task_id: string
  job_status: 'pending' | 'running' | 'done' | 'failed'
  created_at: string | null
  finished_at: string | null
  error: string | null
  ontology: { id: string; shortname: string; title: string | null } | null
  version: { id: string; status: string } | null
}

export interface MaintainerRequest {
  id: string
  user_id: string
  request_type: 'ontology' | 'uploader'
  ontology_id: string | null
  note: string | null
  status: 'pending' | 'approved' | 'denied'
  decision_note: string | null
  reviewed_by: string | null
  reviewed_at: string | null
  created_at: string
  // decorated fields (present on list responses)
  user_email?: string | null
  user_display_name?: string | null
  user_email_verified?: boolean
  user_is_uploader?: boolean
  user_providers?: string[]
  ontology_shortname?: string
  ontology_iri?: string
}

export interface Ontology {
  id: string
  iri: string
  shortname: string | null
  title: string | null
  groups?: string[]
  created_at: string
  current_version_id?: string | null
  latest_version?: OntologyVersion | null
  class_count?: number | null
  property_count?: number | null
  object_property_count?: number | null
  datatype_property_count?: number | null
  annotation_property_count?: number | null
  triple_count?: number | null
  individual_count?: number | null
  concept_count?: number | null
  label?: string | null
  description?: string | null
  languages?: OntologyLanguage[]
  /** Language/expressivity tier of the latest ready version: rdf | rdfs | rdfs-plus | owl. */
  language_tier?: LanguageTier | null
  /** Whether the IRI dereferences to RDF via content negotiation (null = unchecked). */
  resolvable?: boolean | null
  resolve_checked_at?: string | null
  /** Whether the current viewer may edit this ontology (owner / maintainer / admin).
   *  Drives maintainer-only UI (e.g. the OWL-profile full-report command). */
  can_edit?: boolean
  /** Set by the catalogue update poll: a newer release is available upstream but
   *  has not been ingested (auto-ingest is opt-in via auto_sync). */
  update_available?: boolean | null
  /** Details of the available update: { detected_version, current_version,
   *  fetch_url, detected_at }. Present when update_available is true. */
  update_detail?: { detected_version?: string | null; current_version?: string | null; fetch_url?: string; detected_at?: string } | null
  /** Public identity of the uploader ("Added by"). Never includes email. */
  owner_display_name?: string | null
  owner_orcid?: string | null
}

export interface OntologyVersion {
  id: string
  ontology_id: string
  version_iri: string | null
  format: string
  status: string
  sha256: string
  triple_count: number | null
  download_url: string
  created_at: string
  /** Reasoner this version was ingested/classified with (e.g. "rustdl",
   *  "konclude"). Look it up in `api.reasoners.list()` to find its
   *  capabilities — e.g. whether it supports `justify`. */
  reasoner?: string | null
  reasoner_profile_id?: string | null
  /** Pipeline-stage status + timestamps (version detail only). */
  pipeline?: PipelineStatus
  /** Input repairs the reasoner applied so horned-owl could parse this version
   *  (work-arounds for non-conformant published content). Maps a repair kind to
   *  a count, e.g. `{ injected_class_declarations: 13 }`. `{}` = nothing to
   *  repair; `null`/absent = not yet reasoned on a build that records repairs. */
  reason_repairs?: Record<string, number> | null
  /** True for the ontology's version-aware default version (pinned, else highest
   *  version_iri) — only the /versions list endpoint sets it. Clients should show
   *  this as "current" rather than assuming the first (newest-ingested) row. */
  is_default?: boolean
  /** #364 quality gate. `review_reasons` is non-empty only when `status` is
   *  `needs_review` — the fixes a held version needs before it can be published.
   *  `license` is the SPDX from the content; `declared_license` is a
   *  contributor-asserted one (fills an absence only). */
  license?: string | null
  /** The license as declared in the content (pre-canonicalization), or null if the
   *  content declares none. Set but with `license_compliant:false` means the file's
   *  own license can't be hosted — the contributor must change it in the source. */
  license_raw?: string | null
  license_compliant?: boolean
  declared_license?: string | null
  review_reasons?: string[]
  /** True when the held-draft lifecycle set this version aside (auto-deprecated past
   *  the retire window); the owner can reactivate it back to needs_review. */
  auto_retired_held?: boolean
  /** True when this version's OWL 2 profile couldn't be computed (strict parser). */
  profile_unavailable?: boolean
  /** Readable, ontology-specific cause of the profile failure, when extractable. */
  profile_error_detail?: string | null
  /** Coarse category of the profile failure (see owl_profile._error_category). */
  profile_error_category?: string | null
}

export interface Term {
  iri: string
  label: string | null
  has_children?: boolean
  source?: string
  lang?: string | null
  /** True when ELK classified this class as unsatisfiable. Frontend
   *  renders it in red (Protégé-style "broken corner"). */
  is_unsatisfiable?: boolean
  /** Only set on the synthetic owl:Nothing root node — the count of unsat classes. */
  unsat_children_count?: number
}

export interface RelationCounts {
  superclasses_asserted: number
  superclasses_inferred: number
  subclasses_asserted: number
  subclasses_inferred: number
}

/** Whether each list above was capped at TERM_RELATION_LIMIT. */
export type RelationFlags = Record<keyof RelationCounts, boolean>

export interface ClassRef {
  iri: string
  label: string
  /** Imported-from source short-name (e.g. 'bfo', 'iao') when the term
   *  originates outside the host ontology. Empty for native terms. */
  source?: string
}

export interface PropertyUsage {
  class_iri: string
  class_label: string
  relation: string
  restriction: string
  filler_iri: string | null
  filler_label: string | null
  /** Recursive expression for an anonymous (blank-node) filler, e.g.
   *  `some (r some X)`. Present instead of filler_iri/label when the filler is
   *  a nested class expression; rendered via ExprNode. */
  filler_expr?: ClassExprNode | null
  /** The whole axiom as Manchester-syntax tokens (clickable IRIs). Preferred
   *  rendering; the flat fields above remain as a fallback. */
  manchester?: ManchesterToken[] | null
}

export interface ClassUsageEntry {
  class_iri: string
  class_label: string
  relation: string
  property_iri: string | null
  property_label: string | null
  restriction: string
  /** The whole axiom as Manchester-syntax tokens (clickable IRIs). */
  manchester?: ManchesterToken[] | null
}

export interface InferredExprEntry {
  expr: ClassExprNode
  from_iri: string
  from_label: string
}

export interface SchemaProperty {
  prop_iri: string
  prop_label: string
  range_iri: string | null
  range_label: string | null
}

export interface InheritedSchemaProperty extends SchemaProperty {
  from_iri: string
  from_label: string
}

export interface RawTermDetail {
  iri: string
  label: string
  source?: string
  properties: Record<string, LangLabel[]>
  /** Human-readable label for each predicate IRI used by this term —
   *  joined from entity_index. Empty/missing entries fall back to a
   *  well-known static table, then to the IRI fragment. */
  property_labels?: Record<string, string>
  /** Predicate IRI -> its OWL entity type (object_property / data_property /
   *  annotation_property) from entity_index. Missing for unindexed predicates. */
  property_types?: Record<string, string>
  labels?: LangLabel[]
  definitions?: LangLabel[]
  elucidations?: LangLabel[]
  synonyms?: LangLabel[]
  lang?: string | null
  type_of?: ClassRef[]
  is_inverse_target: boolean
  superclasses: { asserted: ClassRef[]; inferred: ClassRef[] }
  subclasses: { asserted: ClassRef[]; inferred: ClassRef[] }
  relation_totals?: RelationCounts
  relation_truncated?: RelationFlags
  superclass_expressions?: ClassExprNode[]
  inferred_superclass_expressions?: InferredExprEntry[]
  equivalent_to?: ClassExprNode[]
  disjoint_with?: ClassExprNode[]
  inferred_disjoint_with?: InferredExprEntry[]
  disjoint_union_of?: ClassExprNode[][]
  general_class_axioms?: ClassExprNode[]
  usage: PropertyUsage[]
  usage_has_more?: boolean
  /** The property's own hierarchy/identity axioms (subPropertyOf,
   *  equivalentProperty, propertyChainAxiom) as Manchester token lines. */
  property_axioms?: ManchesterToken[][]
  class_usage?: ClassUsageEntry[]
  class_usage_has_more?: boolean
  schema_properties?: SchemaProperty[]
  inherited_schema_properties?: InheritedSchemaProperty[]
}

export interface ParsedTerm {
  iri: string
  label: string
  source?: string
  definition: string | null
  entityType: 'class' | 'property' | 'object_property' | 'data_property' | 'annotation_property' | 'individual' | 'concept'
  isInverseTarget: boolean
  typeOf: ClassRef[]
  rawProperties: Record<string, LangLabel[]>
  propertyLabels: Record<string, string>
  propertyTypes: Record<string, string>
  rawLabels: LangLabel[]
  rawDefinitions: LangLabel[]
  rawElucidations: LangLabel[]
  rawSynonyms: LangLabel[]
  synonyms: { exact: string[]; related: string[]; broad: string[]; narrow: string[] }
  superclasses: { asserted: ClassRef[]; inferred: ClassRef[] }
  relationTotals?: RelationCounts
  relationTruncated?: RelationFlags
  subclasses: { asserted: ClassRef[]; inferred: ClassRef[] }
  superclassExpressions: ClassExprNode[]
  inferredSuperclassExpressions: InferredExprEntry[]
  equivalentTo: ClassExprNode[]
  disjointWith: ClassExprNode[]
  inferredDisjointWith: InferredExprEntry[]
  disjointUnionOf: ClassExprNode[][]
  generalClassAxioms: ClassExprNode[]
  domain: string[]
  range: string[]
  characteristics: string[]
  inverseOf: string[]
  usage: PropertyUsage[]
  usageHasMore?: boolean
  propertyAxioms: ManchesterToken[][]
  classUsage: ClassUsageEntry[]
  classUsageHasMore?: boolean
  schemaProperties: SchemaProperty[]
  inheritedSchemaProperties: InheritedSchemaProperty[]
}

export interface OntologyMetadataEntry {
  value: string
  type: 'iri' | 'literal'
  language: string | null
  datatype: string | null
}

export interface OntologyDocumentMetadata {
  ontology_iri: string
  predicates: Record<string, OntologyMetadataEntry[]>
}

export type ClassExprNode =
  | { type: 'named'; iri: string; label: string }
  | { type: 'literal'; value: string }
  | { type: 'some' | 'only' | 'value'; property: ClassExprNode; filler: ClassExprNode }
  | { type: 'not'; operand: ClassExprNode }
  | { type: 'and' | 'or'; operands: ClassExprNode[] }
  | { type: 'min' | 'max' | 'exactly'; property: ClassExprNode; n: string; filler?: ClassExprNode }
  | { type: 'one_of'; individuals: ClassExprNode[] }
  | { type: 'datatype_restriction'; datatype: ClassExprNode; facets: { facet: string; value: string }[] }
  | { type: 'unknown' }

export interface SearchResult {
  iri: string
  label: string
  short: string
  type?: string
  source?: string
  match_type: 'entity' | 'elk' | 'sparql' | 'semantic'
  score?: number
  version_id?: string
  ontology_id?: string
  /** Shortname of the source ontology — lets the client build the term link and
   *  ontology badge without loading the (page-capped) ontology list. */
  ontology_shortname?: string
  lang?: string | null
  cross_language?: boolean
}

export interface JustificationResult {
  /** Each justification is a list of Manchester-syntax axiom strings (one
   *  reasoning step per line). Uniform across reasoners (rustdl, konclude, …) —
   *  see `format`. */
  justifications: string[][]
  format: string
  timed_out: boolean
  reasoning_available: boolean
  /** True while the real reasoner justification is being computed in the
   *  background. When set, `justifications` holds a provisional asserted-chain
   *  (BFS) result; the client should poll until this clears and the full
   *  justification replaces it. */
  computing?: boolean
  /** True when the returned `justifications` are the provisional asserted-chain
   *  fallback rather than the reasoner's formal justification. */
  provisional?: boolean
  /** IRI→display-label for every IRI mentioned in `justifications`, resolved
   *  server-side from the ontology's label index (incl. OBO labels). Lets the
   *  UI render clickable, human-readable entity tokens. */
  labels?: Record<string, string>
}

export interface ReasonerParamSpec {
  key: string
  type: 'bool' | 'int' | 'enum'
  default: boolean | number | string
  label?: string
  help?: string
  min?: number
  max?: number
  choices?: string[]
}

export interface ReasonerInfo {
  name: string
  profile: string
  capabilities: string[]
  available: boolean
  /** Backend version string (e.g. rustdl "0.4.28", km "v0.2.21"); "" if unknown. */
  version?: string
  /** Tunable parameters this reasoner accepts; drives the profile-editor form. */
  param_schema?: ReasonerParamSpec[]
}

export interface ReasonerProfile {
  id: string
  name: string
  reasoner: string
  params: Record<string, boolean | number | string>
  dashboard_selectable: boolean
  is_default: boolean
  archived: boolean
  description: string | null
  created_at?: string | null
  updated_at?: string | null
}

export interface ReasonerProfileInput {
  name: string
  reasoner: string
  params: Record<string, boolean | number | string>
  dashboard_selectable: boolean
  is_default: boolean
  description?: string | null
}

export interface AutocompleteCompletion {
  text: string
  type: string
  iri: string | null
  short: string | null
  insert: string
  lang?: string | null
  cross_language?: boolean
  ontology_shortname?: string | null
}

export interface AutocompleteResponse {
  completions: AutocompleteCompletion[]
  context: string
  replace_from: number
  replace_to: number
  version_id?: string
}

export interface Job {
  id: string
  // null until ingestion produces a version — an ingestion job is created from
  // the Celery task id before the pipeline has run.
  version_id: string | null
  type: string
  status: string
  started_at: string | null
  finished_at: string | null
  error: string | null
  created_at: string
}

export interface ApiKey {
  id: string
  name: string
  scopes: string[]
  created_at: string
  last_used_at: string | null
  key?: string
}

export interface Webhook {
  id: string
  url: string
  events: string[]
  active: boolean
  created_at: string
  deliveries?: WebhookDelivery[]
}

export interface WebhookDelivery {
  id: string
  event: string
  status: string
  attempts: number
  http_status: number | null
  last_attempt_at: string | null
}

export interface SavedQuery {
  id: string
  user_id: string
  name: string
  description: string | null
  query_text: string
  tags: string[]
  is_public: boolean
  created_at: string
  updated_at: string
  user_display_name?: string
}

export interface StarterQuery {
  id: string
  name: string
  description: string | null
  category: string | null
  tags: string[]
  query_text: string
  is_starter: boolean
  is_public: boolean
  created_at: string | null
  updated_at: string | null
}

export type ImportStartersPayload =
  | { text: string }
  | { source_url: string }
  | { file: File }

export interface ImportStartersResponse {
  created: number
  skipped: number
  errors: Array<{ index: number; name?: string; reason: string }>
}

// ── Profile types ─────────────────────────────────────────────────────────────

export interface OntologyProfileData {
  version_id: string
  label_props: string[]
  definition_props: string[]
  elucidation_props: string[]
  synonym_props: string[]
  deprecated_props: string[]
  example_props: string[]
  status: 'auto_detected' | 'user_confirmed'
  updated_at: string | null
}

export interface ProfileCandidate {
  iri: string
  count: number
  mod_declared: boolean
  label?: string | null
}

export interface ProfileUnknown {
  iri: string
  count: number
  pct_of_classes: number
  label?: string | null
}

export interface ProfileCandidates {
  version_id: string
  label: ProfileCandidate[]
  definition: ProfileCandidate[]
  synonym: ProfileCandidate[]
  deprecated: ProfileCandidate[]
  unknown: ProfileUnknown[]
}

export interface ProfilePatch {
  label_props?: string[]
  definition_props?: string[]
  elucidation_props?: string[]
  synonym_props?: string[]
  deprecated_props?: string[]
  example_props?: string[]
}

// ── Meta-profile types ────────────────────────────────────────────────────────

export interface OntologyMetaResolved {
  title: string | null
  shortname: string | null
  description: string | null
  creators: string[]
  contributors: string[]
  publishers: string[]
  license: string | null
  homepage: string | null
  version_info: string | null
  version_iri: string | null
  prefix: string | null
  namespace_uri: string | null
  created: string | null
  modified: string | null
  language: string | null
  citation: string | null
  funding: string | null
  status: string | null
  syntax: string | null
  see_also: string[]
  is_defined_by: string | null
  competency_questions: string[]
  endorsed_by: string[]
  relies_on: string[]
  similar: string[]
  generalizes: string[]
  specializes: string[]
  known_usage: string[]
  used_in_project: string[]
}

// One value a candidate predicate carries. The backend (meta_profile/detector.py)
// emits structured objects ({value, is_iri, language}); older payloads/tests used
// bare strings, so consumers must handle both (unwrap with `typeof v === 'string'`).
export interface MetaCandidateValue {
  value: string
  is_iri?: boolean
  language?: string | null
}

// One candidate property for a metadata role (from GET …/meta/candidates):
// the predicate present in the file, its values, and a display label.
export interface MetaCandidate {
  iri: string
  values: Array<string | MetaCandidateValue>
  label: string | null
}

export interface OntologyMetaProfile {
  version_id: string
  title_props: string[]
  shortname_props: string[]
  description_props: string[]
  creator_props: string[]
  contributor_props: string[]
  publisher_props: string[]
  license_props: string[]
  homepage_props: string[]
  version_info_props: string[]
  version_iri_props: string[]
  prefix_props: string[]
  namespace_uri_props: string[]
  created_props: string[]
  modified_props: string[]
  language_props: string[]
  citation_props: string[]
  funding_props: string[]
  status_props: string[]
  syntax_props: string[]
  see_also_props: string[]
  is_defined_by_props: string[]
  competency_question_props: string[]
  endorsed_by_props: string[]
  relies_on_props: string[]
  similar_props: string[]
  generalizes_props: string[]
  specializes_props: string[]
  known_usage_props: string[]
  used_in_project_props: string[]
  resolved: OntologyMetaResolved
  status: 'auto_detected' | 'user_confirmed'
  updated_at: string | null
}

export interface MetaProfilePatch {
  title_props?: string[]
  shortname_props?: string[]
  description_props?: string[]
  creator_props?: string[]
  contributor_props?: string[]
  publisher_props?: string[]
  license_props?: string[]
  homepage_props?: string[]
  version_info_props?: string[]
  version_iri_props?: string[]
  prefix_props?: string[]
  namespace_uri_props?: string[]
  created_props?: string[]
  modified_props?: string[]
  language_props?: string[]
  citation_props?: string[]
  funding_props?: string[]
  status_props?: string[]
  syntax_props?: string[]
  see_also_props?: string[]
  is_defined_by_props?: string[]
  competency_question_props?: string[]
  endorsed_by_props?: string[]
  relies_on_props?: string[]
  similar_props?: string[]
  generalizes_props?: string[]
  specializes_props?: string[]
  known_usage_props?: string[]
  used_in_project_props?: string[]
}

export interface BulkMetaItem extends OntologyMetaResolved {
  ontology_id: string
  version_id: string
  profile_status: string
}

// ── OWL 2 profile types ───────────────────────────────────────────────────────

export type ProfileName = 'el' | 'rl' | 'ql' | 'dl'

export interface ProfileSampleViolation {
  axiom_type: string
  subject_iri?: string
  details?: string
  /** Pre-rendered Manchester OWL tokens. Present after reindex with Manchester support. */
  manchester?: ManchesterToken[] | null
}

export interface ProfileResult {
  in_profile: boolean
  total_violations: number
  violations_by_axiom_type: Record<string, number>
  // Removed from the cached payload (issue #359): the per-instance list could be
  // tens of thousands of rows. Full detail now via the maintainer detect CLI.
  sample_violations?: ProfileSampleViolation[]
}

/** Language/expressivity tier — a coarser axis than the OWL 2 profile. */
export type LanguageTier = 'rdf' | 'rdfs' | 'rdfs-plus' | 'owl'

export interface LanguageResult {
  tier: LanguageTier
  label: string
  /** First construct that pinned the tier, e.g. "owl:Restriction" (or null). */
  construct: string | null
}

export interface OwlProfileRecord {
  // Optional: a file the strict OWL parser rejects (~14%) yields a tier-only
  // payload (language + profiles_unavailable) with no EL/QL/RL/DL block.
  el?: ProfileResult
  rl?: ProfileResult
  ql?: ProfileResult
  dl?: ProfileResult
  /** True when the EL/QL/RL/DL profiles could not be computed (parser rejected the file). */
  profiles_unavailable?: boolean
  /** The parser error (why profiles couldn't be computed), when profiles_unavailable. */
  profiles_error?: string
  /** A readable, ontology-specific sentence naming the offending element(s), when extractable. */
  profiles_error_detail?: string
  /** Coarse category of profiles_error: invalid_annotation | equivalent_class_undeclared | property_kind | annotation_property_equivalent | rdf_syntax | other. */
  profiles_error_category?: string
  language?: LanguageResult
  // Older cached profile payloads were written without this; the UI formats it
  // defensively (formatTimestamp) and shows "unknown" when absent.
  indexed_at?: string | null
}

export interface OwlProfileFleetEntry {
  id: string
  shortname?: string | null
  title?: string | null
  version_id: string
  in_el: boolean
  in_rl: boolean
  in_ql: boolean
  in_dl: boolean
  el_violations: number
  rl_violations: number
  ql_violations: number
  dl_violations: number
  language_tier?: LanguageTier | null
}

export interface OwlProfileFleet {
  ontologies: OwlProfileFleetEntry[]
  totals: {
    fleet_size: number
    el_count: number
    rl_count: number
    ql_count: number
    dl_count: number
    tier_rdf_count?: number
    tier_rdfs_count?: number
    tier_rdfs_plus_count?: number
    tier_owl_count?: number
  }
}

// ── Reuse types ───────────────────────────────────────────────────────────────

export type ImportEdge = {
  target_iri: string
  target_prefix: string | null
  depth: number
  resolved: boolean
}

export type TermIRIReuseEntry = {
  class_count: number
  property_count: number
  sample_iris: string[]
  resolved: boolean
}

export type MireotTerm = {
  iri: string
  source_prefix: string
  has_imported_from: boolean
}

export type MappingEntry = {
  target_prefix: string | null
  count: number
  sample_pairs: [string, string][]
}

export type ReuseReport = {
  version_id: string
  host_prefix: string | null
  host_iri: string
  imports: ImportEdge[]
  term_iri_reuse: Record<string, TermIRIReuseEntry>
  mireot_terms: MireotTerm[]
  mappings: Record<string, MappingEntry[]>
  indexed_at: string
}

export type ReuseFleetEntry = {
  id: string
  shortname: string
  title: string
  version_id: string
  imports_count: number
  mireot_terms_count: number
  term_iri_reused_count: number
  mappings_count: number
  source_prefixes: string[]
}

export type ReuseFleet = {
  ontologies: ReuseFleetEntry[]
  totals: {
    fleet_size: number
    total_import_edges: number
    total_mireot_terms: number
    ontologies_with_mireot: number
  }
  top_reused_sources: { prefix: string; reusers_count: number }[]
}

// ── Coverage types ────────────────────────────────────────────────────────────

export type CoverageEntityType =
  | 'class'
  | 'object_property'
  | 'data_property'
  | 'annotation_property'
  | 'individual'
  | 'concept'

export interface CoverageBucket {
  total: number
  with_label: number
  with_definition: number
  multilingual: number
  by_lang: Record<string, number>
}

export interface CoverageBucketCompact {
  total: number
  with_label: number
  with_definition: number
  multilingual: number
}

export interface CoverageRecord {
  version_id: string
  indexed_at: string
  by_type: Record<CoverageEntityType, CoverageBucket>
}

export interface DocCoverageBucket {
  total: number
  with_label: number
  with_definition: number
}

export interface DocCoverageSource extends DocCoverageBucket {
  source: string
}

// Display-only documentation-coverage breakdown by provenance (own vs reused
// vocabularies); companion to the FAIR R5/R6 native metric, not scored.
export interface DocumentationBreakdown {
  version_id: string
  native: DocCoverageBucket
  external: DocCoverageBucket
  all: DocCoverageBucket
  by_source: DocCoverageSource[]
}

export interface CoverageFleetEntry {
  ontology_id: string
  version_id: string
  shortname: string | null
  title: string | null
  indexed_at: string
  by_type: Record<CoverageEntityType, CoverageBucketCompact>
}

export interface CoverageFleet {
  totals: Record<CoverageEntityType, CoverageBucketCompact>
  by_ontology: CoverageFleetEntry[]
}

// ── Admin types ───────────────────────────────────────────────────────────────

export interface AdminServiceStatus {
  postgres: string
  redis: string
  minio: string
  elk: string
  metadata_store: string
  oxigraph: string
  workers: string
  beat: string
  public_stats: string
  entity_index: string
  entity_index_rows: number
  entity_index_drift: { version_id: string; redis: number; pg: number }[]
  celery_queue_depth: number
}

export interface AdminOntologyEntry {
  id: string
  iri: string
  shortname: string | null
  label: string | null
  source_url: string | null
  current_version_id: string | null
  version_id: string
  version_iri: string | null
  version_count: number
  triple_count: number | null
  ingestion_status: string
  license?: string | null
  license_compliant?: boolean
  // Why the latest version is held (empty otherwise) — #364 quality gate.
  review_reasons?: string[]
  indexed: boolean
  profile_computed: boolean
  embed_count: number
  reasoning_status: 'ready' | 'running' | 'not_started'
  reasoner?: string | null
  reasoner_profile_id?: string | null
  version_created_at: string | null
}

export interface AdminJobEntry {
  id: string
  type: string
  // null for an ingestion that failed before producing a version.
  version_id: string | null
  ontology_shortname: string | null
  ontology_iri: string | null
  status: string
  started_at: string | null
  finished_at: string | null
  error: string | null
}

export interface AdminOverview {
  services: AdminServiceStatus
  ontologies: AdminOntologyEntry[]
  jobs: AdminJobEntry[]
}

export type PipelineStage = 'ingested' | 'indexed' | 'profiled' | 'reasoned' | 'embedded'
/** Why a not-done `reasoned` stage is blocked, when the cause is the strict OWL
 *  reader: `category` mirrors owl_profile._error_category (property_kind,
 *  equivalent_class_undeclared, rdf_syntax, …); `detail` names the offending
 *  element when known. Present only on `reasoned`, only when `done` is false. */
export interface ReasoningBlock { category: string; detail?: string }
/** Per-stage status for one version (ontology-page repository metadata). */
export type PipelineStatus = Record<PipelineStage, { done: boolean; at: string | null; blocked?: ReasoningBlock }>
export interface AdminCoverage {
  stages: PipelineStage[]
  counts: Record<PipelineStage, { done: number; missing: number }>
  ontologies: {
    ontology_id: string
    shortname: string | null
    version_id: string
    stages: Record<PipelineStage, boolean>
  }[]
}

export type BulkAction = 'index' | 'embed' | 'reason' | 'detect_profile' | 'ingest'
export interface BulkActionResult {
  action: BulkAction
  queued: string[]
  skipped: string[]
  errors: Record<string, string>
}

export interface AdminVersionEntry {
  version_id: string
  version_iri: string | null
  triple_count: number | null
  ingestion_status: string
  license?: string | null
  license_compliant?: boolean
  // Why a needs_review version is held (empty otherwise) — #364 quality gate.
  review_reasons?: string[]
  indexed: boolean
  profile_computed: boolean
  embed_count: number
  reasoning_status: 'ready' | 'running' | 'not_started'
  reasoner?: string | null
  reasoner_profile_id?: string | null
  version_created_at: string | null
  source_url: string | null
  is_latest: boolean
  diff_vs_prev: {
    previous_version_id: string | null
    status: 'ready' | 'running' | 'pending' | 'failed' | 'missing' | 'stale'
    diff_id: string | null
    computed_at: string | null
  }
}

export interface AdminVersionsResponse {
  ontology_id: string
  versions: AdminVersionEntry[]
}

// #364 Phase 3 — admin stale-review queue of quality-gate-held versions.
export interface HeldQueueEntry {
  version_id: string
  ontology_id: string
  ontology_title: string | null
  ontology_shortname: string | null
  created_at: string | null
  age_days: number | null
  triple_count: number | null
  license: string | null
  license_raw: string | null
  declared_license: string | null
  review_reasons: string[]
}

export interface HeldQueueResponse {
  versions: HeldQueueEntry[]
  min_age_days: number
  total: number
}

export interface BulkReevaluateResult {
  version_id: string
  outcome: 'published' | 'still_held' | 'skipped' | 'not_found'
  status?: string
  review_reasons?: string[]
}

export interface BulkReevaluateResponse {
  results: BulkReevaluateResult[]
  published: number
  requested: number
}

export interface WorkerTask {
  id: string
  name: string
  state: 'active' | 'reserved' | 'pending'
  kwargs: Record<string, unknown>
  time_start: number | null
  worker: string
}

// ── Predicate constants ───────────────────────────────────────────────────────

const P = {
  label:       'http://www.w3.org/2000/01/rdf-schema#label',
  comment:     'http://www.w3.org/2000/01/rdf-schema#comment',
  definition:  'http://purl.obolibrary.org/obo/IAO_0000115',
  subClassOf:  'http://www.w3.org/2000/01/rdf-schema#subClassOf',
  type:        'http://www.w3.org/1999/02/22-rdf-syntax-ns#type',
  domain:      'http://www.w3.org/2000/01/rdf-schema#domain',
  range:       'http://www.w3.org/2000/01/rdf-schema#range',
  inverseOf:   'http://www.w3.org/2002/07/owl#inverseOf',
  exactSyn:    'http://www.geneontology.org/formats/oboInOwl#hasExactSynonym',
  relatedSyn:  'http://www.geneontology.org/formats/oboInOwl#hasRelatedSynonym',
  broadSyn:    'http://www.geneontology.org/formats/oboInOwl#hasBroadSynonym',
  narrowSyn:   'http://www.geneontology.org/formats/oboInOwl#hasNarrowSynonym',
  owlClass:    'http://www.w3.org/2002/07/owl#Class',
  owlObjProp:  'http://www.w3.org/2002/07/owl#ObjectProperty',
  owlDataProp: 'http://www.w3.org/2002/07/owl#DatatypeProperty',
  owlAnnProp:  'http://www.w3.org/2002/07/owl#AnnotationProperty',
  owlIndividual: 'http://www.w3.org/2002/07/owl#NamedIndividual',
  skosConcept: 'http://www.w3.org/2004/02/skos/core#Concept',
}

const OWL_CHARACTERISTICS: Record<string, string> = {
  'http://www.w3.org/2002/07/owl#FunctionalProperty':        'Functional',
  'http://www.w3.org/2002/07/owl#InverseFunctionalProperty': 'InverseFunctional',
  'http://www.w3.org/2002/07/owl#TransitiveProperty':        'Transitive',
  'http://www.w3.org/2002/07/owl#SymmetricProperty':         'Symmetric',
  'http://www.w3.org/2002/07/owl#AsymmetricProperty':        'Asymmetric',
  'http://www.w3.org/2002/07/owl#ReflexiveProperty':         'Reflexive',
  'http://www.w3.org/2002/07/owl#IrreflexiveProperty':       'Irreflexive',
}

export interface UsageCounts { unique: number; total: number }
export interface UsageTrendPoint {
  period: string
  view_unique: number
  view_total: number
  download_unique: number
  download_total: number
}
export interface UsagePublic {
  granularity: string
  totals: { views: UsageCounts; downloads: UsageCounts }
  trend: UsageTrendPoint[]
}
export interface UsagePerOntology {
  ontology_id: string
  shortname: string | null
  title: string | null
  view_unique: number
  view_total: number
  download_unique: number
  download_total: number
}
export interface UsageMine extends UsagePublic {
  per_ontology: UsagePerOntology[]
}
export interface UsageSeriesPoint { period: string; unique: number; total: number }
export interface UsageSeries {
  ontology_id: string
  shortname: string | null
  label: string
  points: UsageSeriesPoint[]
}
export interface UsageTimeseries {
  kind: string
  granularity: string
  periods: string[]
  series: UsageSeries[]
}

export function slugFromIri(iri: string): string {
  const last = iri.replace(/[/#]+$/, '').split(/[/#]/).pop() ?? iri
  return last.replace(/\.(owl|ttl|rdf|obo|json|xml|nt)$/i, '').toLowerCase()
}

export function parseTerm(raw: RawTermDetail): ParsedTerm {
  const p = raw.properties
  // Extract string value from LangLabel for backward compat
  const getValues = (pred: string): string[] => (p[pred] ?? []).map(e => e.value)
  const getFirst = (pred: string): string | null => p[pred]?.[0]?.value ?? null

  const label = getFirst(P.label) ?? raw.iri.split(/[#/]/).pop() ?? raw.iri
  const definition = getFirst(P.definition) ?? getFirst(P.comment)
  const types = getValues(P.type)
  let entityType: ParsedTerm['entityType'] = 'class'
  if (types.includes(P.owlObjProp)) {
    entityType = 'object_property'
  } else if (types.includes(P.owlDataProp)) {
    entityType = 'data_property'
  } else if (types.includes(P.owlAnnProp)) {
    entityType = 'annotation_property'
  } else if (types.includes(P.owlIndividual)) {
    entityType = 'individual'
  } else if (types.includes('http://www.w3.org/1999/02/22-rdf-syntax-ns#Property')) {
    entityType = 'property'
  } else if (types.includes(P.skosConcept)) {
    entityType = 'concept'
  }
  const characteristics = types.map(t => OWL_CHARACTERISTICS[t]).filter(Boolean) as string[]
  return {
    iri: raw.iri,
    label: raw.label ?? label,
    source: raw.source ?? '',
    definition,
    entityType,
    isInverseTarget: raw.is_inverse_target ?? false,
    typeOf: raw.type_of ?? [],
    rawProperties: raw.properties,
    propertyLabels: raw.property_labels ?? {},
    propertyTypes: raw.property_types ?? {},
    rawLabels: raw.labels ?? [],
    rawDefinitions: raw.definitions ?? [],
    rawElucidations: raw.elucidations ?? [],
    rawSynonyms: raw.synonyms ?? [],
    synonyms: {
      exact:   getValues(P.exactSyn),
      related: getValues(P.relatedSyn),
      broad:   getValues(P.broadSyn),
      narrow:  getValues(P.narrowSyn),
    },
    superclasses:         raw.superclasses         ?? { asserted: [], inferred: [] },
    subclasses:           raw.subclasses            ?? { asserted: [], inferred: [] },
    // Full sizes of the four relations. The lists are capped at 200, so
    // without these a truncated list reads as complete.
    relationTotals:       raw.relation_totals,
    relationTruncated:    raw.relation_truncated,
    superclassExpressions:          raw.superclass_expressions           ?? [],
    inferredSuperclassExpressions:  raw.inferred_superclass_expressions  ?? [],
    equivalentTo:                   raw.equivalent_to                    ?? [],
    disjointWith:          raw.disjoint_with            ?? [],
    inferredDisjointWith:  raw.inferred_disjoint_with   ?? [],
    disjointUnionOf:       raw.disjoint_union_of       ?? [],
    generalClassAxioms:    raw.general_class_axioms    ?? [],
    domain:               [...new Set([...getValues(P.domain), ...getValues('https://schema.org/domainIncludes')])],
    range:                [...new Set([...getValues(P.range),  ...getValues('https://schema.org/rangeIncludes')])],
    characteristics,
    inverseOf:            getValues(P.inverseOf),
    usage:           raw.usage        ?? [],
    usageHasMore:    raw.usage_has_more,
    propertyAxioms:  raw.property_axioms ?? [],
    classUsage:      raw.class_usage  ?? [],
    classUsageHasMore: raw.class_usage_has_more,
    schemaProperties:          raw.schema_properties           ?? [],
    inheritedSchemaProperties: raw.inherited_schema_properties ?? [],
  }
}

// ── Entity browser ────────────────────────────────────────────────────────────

export interface EntityRow {
  iri: string
  primary_label: string
  short: string
  type: string
  ontology_id: string
  ontology_title: string
  ontology_shortname: string
  version_id: string
  source: string
  definition: string
}

export interface EntityListResponse {
  entities: EntityRow[]
  next: string | null
  approx_total: number
  limit: number
}

export type RelatedRow = EntityRow & { score: number }

export interface RelatedResponse {
  entities: RelatedRow[]
  unavailable: boolean
}

export interface Facet {
  ontology_id: string
  short: string
  title: string
  count: number
}

export interface EntityListParams {
  type: string
  q?: string
  ontology?: string[]
  limit?: number
  cursor?: string
  lang?: string
}

export interface EntityRelatedParams {
  type: string
  q: string
  ontology?: string[]
  k?: number
  lang?: string
}

function entityQuery(params: Record<string, string | number | string[] | undefined>): string {
  const qs = new URLSearchParams()
  for (const [key, val] of Object.entries(params)) {
    if (val === undefined || val === '') continue
    if (Array.isArray(val)) val.forEach(v => qs.append(key, v))
    else qs.set(key, String(val))
  }
  return qs.toString()
}

// ── API surface ───────────────────────────────────────────────────────────────

export interface FairCheck {
  id: string
  principle: string
  name: string
  status: 'pass' | 'partial' | 'fail'
  score: number
  score_pct: number
  evidence: string
  panel: string
  tests: [string, string][]
  detail: {
    roles: { role: string; predicates: string[]; filled: boolean; excluded: boolean }[]
    scored: number
    filled: number
    excluded: number
  } | null
}

export interface FairPrinciple {
  principle: string
  score: number
  score_pct: number
  checks: FairCheck[]
}

export interface FairReport {
  overall: number
  overall_pct: number
  verdict: string
  principles: FairPrinciple[]
  n_checks: number
  n_passed: number
  ontology_id: string
  version_id: string
}

export interface FairFleet {
  n: number
  overall_mean: number
  overall_stddev: number
  overall_histogram: { bucket: string; count: number }[]
  principle_means: Record<string, number>
  principle_stddevs: Record<string, number>
  check_pass_rate: { id: string; principle: string; name: string; rate: number }[]
}

export interface FairHistoryPoint {
  day: string
  n: number
  overall_mean: number
  overall_stddev: number
  principle_means: Record<string, number>
  principle_stddevs: Record<string, number>
}
export interface FairHistory { series: FairHistoryPoint[] }

// ── Federated (remote MOD-API) catalogue search ─────────────────────────────
// Present on GET /ontologies only when federated search was requested and active.
export type FederatedStatus = 'ok' | 'timeout' | 'error' | 'empty'

export interface FederatedCatalogue {
  id: string
  label: string
  status: FederatedStatus
  count: number
  took_ms: number
}

export interface FederatedResult {
  iri: string
  acronym: string | null
  title: string | null
  description: string | null
  publisher: string | null
  license: string | null
  homepage: string | null
  source_landing_url: string | null
  source: { id: string; label: string }
  remote: true
}

export interface FederatedBlock {
  catalogues: FederatedCatalogue[]
  results: FederatedResult[]
}

// GET /federation/catalogues — the directory behind the /ontologies Sources tab.
export type CatalogueStatus = 'local' | 'ok' | 'empty' | 'timeout' | 'error' | 'unauthorized' | 'disabled' | 'pending'

export interface PeerHealth {
  id: string
  status: CatalogueStatus
  took_ms: number
  total: number | null
  checked_at: string | null
}

export interface CatalogueOverview {
  id: string
  label: string
  kind: 'local' | 'federated'
  managed_by: 'config' | 'db'
  adapter: string | null
  type_label: string | null
  base_url: string | null
  ui_url: string | null
  enabled: boolean
  status: CatalogueStatus
  took_ms: number
  total: number | null
  checked_at: string | null
}

export interface CataloguesOverview {
  catalogues: CatalogueOverview[]
  peers_total: number
  peers_responding: number
  reachable_total: number
  federation_enabled: boolean
}

// Admin peer management (Phase 2). auth_secret_ref is an env-var NAME, never a secret.
export interface FederationPeerInput {
  peer_id: string
  label: string
  base_url: string
  mod_path?: string
  adapter?: string
  ui_url?: string | null
  timeout_ms?: number
  enabled?: boolean
  auth_kind?: string | null
  auth_secret_ref?: string | null
  auth_name?: string | null
}

export interface FederationPeerAdmin extends FederationPeerInput {
  managed_by: 'db'
  created_by: string | null
  created_at: string | null
}

// GET /federation/peers/{id}/artefacts — in-app browse of one peer's catalogue.
export interface PeerBrowse {
  peer: { id: string; label: string }
  results: FederatedResult[]
  total: number | null
  status: CatalogueStatus
  page: number
  page_size: number
}

export const api = {
  entities: {
    list: (p: EntityListParams) =>
      request<EntityListResponse>(`/entities?${entityQuery({ ...p })}`),
    related: (p: EntityRelatedParams) =>
      request<RelatedResponse>(`/entities/related?${entityQuery({ ...p })}`),
    facets: async (type: string) =>
      (await request<{ ontologies: Facet[] }>(`/entities/facets?${entityQuery({ type })}`)).ontologies,
  },

  auth: {
    // NOTE: the auth router is mounted at /auth (NOT under /api/v1), so these use
    // authRequest (no BASE prefix), not request.
    me: async () => {
      // Cold loads (page refresh, or returning from an OAuth link/merge
      // round-trip) have no in-memory access token — the login cookie is
      // single-use. Restore the session from the httpOnly refresh_token cookie
      // before calling /auth/me, so the user isn't shown as logged out.
      if (!getAccessToken()) await refreshAccessToken()
      return authFetch<UserProfile>('/auth/me')
    },
    patchMe: (body: { preferred_lang?: string | null; lang_fallback_strategy?: string; display_name?: string }) =>
      authRequest<UserProfile>('/auth/me', {
        method: 'PATCH',
        body: JSON.stringify(body),
      }),
    // Start linking a provider to the current account — returns the OAuth
    // authorize URL to redirect the browser to (see loginWithProvider/linkProvider).
    linkStart: (provider: 'orcid' | 'github' | 'google' | 'keycloak') =>
      authRequest<{ authorize_url: string }>(`/auth/${provider}/link`),
    unlink: (provider: 'orcid' | 'github' | 'google' | 'keycloak') =>
      authRequest<{ connected_providers: string[] }>(`/auth/${provider}/unlink`, { method: 'POST' }),
    // Confirm merging another account (identified by the signed token that
    // /callback handed back via ?merge_available) into the current one.
    merge: (token: string) =>
      authRequest<{ moved: Record<string, number>; connected_providers: string[] }>('/auth/merge', {
        method: 'POST',
        body: JSON.stringify({ token }),
      }),
  },

  maintainers: {
    // Request a maintainer role: over an existing ontology, or global upload rights.
    request: (body: { request_type: 'ontology' | 'uploader'; ontology_id?: string; note?: string }) =>
      request<MaintainerRequest>('/maintainer-requests', {
        method: 'POST',
        body: JSON.stringify(body),
      }),
    mine: () => request<{ requests: MaintainerRequest[] }>('/maintainer-requests'),
  },

  ontologies: {
    list: (offset = 0, limit = 50, q?: string, group?: string, profile?: ProfileName, reuses?: string, mine = false, language?: LanguageTier, view?: 'list', opts?: { sort?: 'name' | 'date'; dir?: 'asc' | 'desc'; langs?: string[]; skos?: boolean; attention?: boolean; license?: string; federated?: boolean }) => {
      const params = new URLSearchParams({ offset: String(offset), limit: String(limit) })
      if (q) params.set('q', q)
      if (group) params.set('group', group)   // single group filter sent to API
      if (profile) params.set('profile', profile)
      if (language) params.set('language', language)
      if (reuses) params.set('reuses', reuses)
      if (mine) params.set('mine', 'true')
      // 'list' asks for the lean table projection (~half the payload); the row
      // only needs modified-date + counts + language/profile chips.
      if (view) params.set('view', view)
      // Server-authoritative sort + language-code facet, so the list can paginate.
      if (opts?.sort) params.set('sort', opts.sort)
      if (opts?.dir) params.set('dir', opts.dir)
      if (opts?.skos) params.set('skos', 'true')   // derived SKOS-vocabulary filter
      if (opts?.attention) params.set('attention', 'true')   // only held (needs_review) ontologies
      if (opts?.license) params.set('license', opts.license)  // latest version's SPDX license, or 'none'
      if (opts?.federated) params.set('federated', 'true')   // also query configured remote MOD-API catalogues
      for (const code of opts?.langs ?? []) params.append('lang', code)
      return request<{ ontologies: Ontology[]; offset: number; limit: number; total?: number; federated?: FederatedBlock }>(
        `/ontologies?${params}`
      )
    },
    licenseFacets: () =>
      request<{ facets: { license: string; label: string; count: number }[] }>(
        '/ontologies/license-facets'
      ),
    get: (id: string) => request<Ontology>(`/ontologies/${id}`),
    // Fire-and-forget page-view beacon (deduped per visitor per day server-side).
    recordView: (id: string) => request<void>(`/ontologies/${id}/view`, { method: 'POST' }),
    // Re-reason a version with a chosen reasoner (owner/maintainer/admin).
    reason: (oid: string, vid: string, profileId?: string) =>
      request<{ status: string; reasoner: string; profile_id: string | null; version_id: string }>(
        `/ontologies/${oid}/${vid}/reason`,
        { method: 'POST', body: JSON.stringify({ profile_id: profileId ?? null }) },
      ),

    patch: (id: string, body: { shortname?: string | null; title?: string | null; groups?: string[]; current_version_id?: string | null }) =>
      request<Ontology>(`/ontologies/${id}`, {
        method: 'PATCH',
        body: JSON.stringify(body),
      }),
    versions: (id: string) =>
      request<{ versions: OntologyVersion[] }>(`/ontologies/${id}/versions`),
    terms: (oid: string, vid: string, parent?: string | null, entityType: 'class' | 'property' | 'object_property' | 'data_property' | 'annotation_property' | 'individual' | 'concept' = 'class', hideInverse = false, hideObsolete = true, limit = 200, offset = 0, lang?: string | null) => {
      const params = new URLSearchParams({ limit: String(limit), offset: String(offset), entity_type: entityType })
      params.set('parent', parent ?? 'root')
      if (hideInverse) params.set('hide_inverse', 'true')
      if (!hideObsolete) params.set('hide_obsolete', 'false')
      if (lang) params.set('lang', lang)
      return request<{ terms: Term[]; offset: number; limit: number; parent: string | null }>(
        `/ontologies/${oid}/${vid}/terms?${params}`
      )
    },
    termDetail: (oid: string, vid: string, iri: string, lang?: string) =>
      request<RawTermDetail>(
        `/ontologies/${oid}/${vid}/terms/${encodeURIComponent(iri)}${lang ? `?lang=${lang}` : ''}`
      ),
    termExpanded: (oid: string, vid: string, iri: string, lang?: string) =>
      request<{
        inferred_superclass_expressions: InferredExprEntry[]
        inferred_disjoint_with: InferredExprEntry[]
        inherited_schema_properties: InheritedSchemaProperty[]
        class_usage: ClassUsageEntry[]
        class_usage_has_more: boolean
      }>(
        `/ontologies/${oid}/${vid}/term-expanded/${encodeURIComponent(iri)}${lang ? `?lang=${lang}` : ''}`
      ),
    termUsagePage: (oid: string, vid: string, iri: string, offset: number, limit = 20) =>
      request<{
        kind: 'property' | 'class'
        offset: number
        limit: number
        items: PropertyUsage[] | ClassUsageEntry[]
        has_more: boolean
      }>(
        `/ontologies/${oid}/${vid}/term-usage/${encodeURIComponent(iri)}?offset=${offset}&limit=${limit}`
      ),
    search: (oid: string, vid: string, q: string, mode = 'auto', lang?: string, semantic = false, direct = false, relation = 'subclasses') =>
      request<{
        mode: string
        results: SearchResult[]
        count: number
        truncated: boolean
        semantic_results?: SearchResult[]
      }>(
        `/ontologies/${oid}/${vid}/search?q=${encodeURIComponent(q)}&mode=${mode}${lang ? `&lang=${lang}` : ''}${semantic ? '&semantic=true' : ''}${direct ? '&direct=true' : ''}${relation !== 'subclasses' ? `&relation=${relation}` : ''}`
      ),
    autocomplete: (oid: string, vid: string, q: string, cursor = -1, lang?: string) =>
      request<AutocompleteResponse>(
        `/ontologies/${oid}/${vid}/autocomplete?q=${encodeURIComponent(q)}&cursor=${cursor}${lang ? `&lang=${lang}` : ''}`
      ),
    languages: (oid: string, vid: string) =>
      request<OntologyLanguage[]>(`/ontologies/${oid}/${vid}/languages`),
    diff: (ontologyId: string, versionId: string) =>
      request<OntologyDiff>(`/ontologies/${ontologyId}/${versionId}/diff`),
    diffArbitrary: (ontologyId: string, fromVid: string, toVid: string) =>
      request<OntologyDiff>(
        `/ontologies/${ontologyId}/diff?from=${encodeURIComponent(fromVid)}&to=${encodeURIComponent(toVid)}`
      ),
    generateNarrative: (ontologyId: string, versionId: string) =>
      request<{ narrative: string }>(
        `/ontologies/${ontologyId}/${versionId}/diff/narrative`,
        { method: 'POST' }
      ),
    autocompleteLatest: (oid: string, q: string, cursor = -1) =>
      request<AutocompleteResponse>(
        `/ontologies/${oid}/autocomplete?q=${encodeURIComponent(q)}&cursor=${cursor}`
      ),
    inferredChildren: (oid: string, vid: string, cls = 'http://www.w3.org/2002/07/owl#Thing', lang?: string | null, hideObsolete = true, limit = 1000, offset = 0) => {
      const params = new URLSearchParams({ cls, limit: String(limit), offset: String(offset) })
      if (lang) params.set('lang', lang)
      if (!hideObsolete) params.set('hide_obsolete', 'false')
      return request<{ terms: Term[]; has_more: boolean; reasoning_available: boolean }>(
        `/ontologies/${oid}/${vid}/inferred-children?${params}`
      )
    },
    ancestors: (oid: string, vid: string, iri: string, mode: 'asserted' | 'inferred' = 'asserted') =>
      request<{ ancestors: Term[]; reasoning_available?: boolean }>(
        `/ontologies/${oid}/${vid}/ancestors?iri=${encodeURIComponent(iri)}&mode=${mode}`
      ),

    ontologyMetadata: (oid: string, vid: string) =>
      request<OntologyDocumentMetadata>(`/ontologies/${oid}/${vid}/ontology-metadata`),

    stats: (oid: string, vid: string) =>
      request<{
        triple_count: number
        class_count: number
        property_count: number
        object_property_count: number
        datatype_property_count: number
        annotation_property_count: number
        individual_count: number
        concept_count?: number
        index_meta: { indexed_at?: string; class_count?: number; property_count?: number }
      }>(`/ontologies/${oid}/${vid}/stats`),

    justification: (oid: string, vid: string, sub: string, sup: string, max = 3) =>
      request<JustificationResult>(
        `/ontologies/${oid}/${vid}/justification?sub=${encodeURIComponent(sub)}&sup=${encodeURIComponent(sup)}&max_justifications=${max}`
      ),

    submitByIri: (iri: string, profileId?: string) =>
      request<{ task_id: string; status: string }>('/ontologies', {
        method: 'POST',
        body: JSON.stringify({ iri, ...(profileId ? { profile_id: profileId } : {}) }),
      }),
    submitByUrl: (url: string, profileId?: string) =>
      request<{ task_id: string; status: string }>('/ontologies', {
        method: 'POST',
        body: JSON.stringify({ url, ...(profileId ? { profile_id: profileId } : {}) }),
      }),
    submitFile: (file: File, profileId?: string, format?: string) => {
      const fd = new FormData()
      fd.append('file', file)
      if (profileId) fd.append('profile_id', profileId)
      if (format) fd.append('format', format)   // omitted => server auto-detects
      return request<{ task_id: string; status: string }>('/ontologies', {
        method: 'POST',
        body: fd,
      })
    },
    submitByContent: (content: string, format?: string, profileId?: string) =>
      request<{ task_id: string; status: string }>('/ontologies', {
        method: 'POST',
        body: JSON.stringify({ content, format, ...(profileId ? { profile_id: profileId } : {}) }),
      }),
    delete: (id: string) =>
      request<void>(`/ontologies/${id}`, { method: 'DELETE' }),
    // Soft-delete a single version (reversible): sets status="deprecated".
    deprecateVersion: (oid: string, vid: string) =>
      request<{ detail: string }>(`/ontologies/${oid}/${vid}`, { method: 'DELETE' }),
    // Hard-delete a single version (irreversible): purges all its artifacts + rows.
    deleteVersion: (oid: string, vid: string) =>
      request<void>(`/ontologies/${oid}/${vid}?purge=true`, { method: 'DELETE' }),
    // Reactivate a held draft the lifecycle set aside (#364 Phase 3) → needs_review.
    reactivateVersion: (oid: string, vid: string) =>
      request<{ status: string }>(`/ontologies/${oid}/${vid}/reactivate`, { method: 'POST' }),
    // Durable submission records (the caller's ingest jobs) — survive navigation,
    // unlike the in-form poll. Deep-linkable by task id.
    submissions: () =>
      request<{ submissions: Submission[] }>(`/ontologies/submissions`),
    submission: (taskId: string) =>
      request<Submission>(`/ontologies/submissions/${taskId}`),
    // #364: re-run the quality gate on a held (needs_review) version, optionally
    // asserting a license. Publishes if it now passes, else returns the reasons.
    reevaluateVersion: (oid: string, vid: string, declaredLicense?: string) =>
      request<{ status: string; review_reasons: string[]; declared_license: string | null }>(
        `/ontologies/${oid}/${vid}/reevaluate`,
        { method: 'POST', body: JSON.stringify({ declared_license: declaredLicense ?? null }) },
      ),
    // The licenses the platform accepts, for the held-version fix selector.
    compliantLicenses: () =>
      request<{ licenses: { spdx: string; label: string }[] }>(`/ontologies/compliant-licenses`),
    // How many of the caller's versions are held for review — the dashboard
    // "Needs your attention" nav badge.
    attentionCount: () =>
      request<{ needs_review: number }>(`/ontologies/attention-count`),

    profile: {
      get: (ontologyId: string, versionId: string) =>
        request<OntologyProfileData>(`/ontologies/${ontologyId}/${versionId}/profile`),
      patch: (ontologyId: string, versionId: string, body: ProfilePatch) =>
        request<OntologyProfileData>(`/ontologies/${ontologyId}/${versionId}/profile`, {
          method: 'PATCH',
          body: JSON.stringify(body),
        }),
      detect: (ontologyId: string, versionId: string) =>
        request<OntologyProfileData>(
          `/ontologies/${ontologyId}/${versionId}/profile/detect`,
          { method: 'POST' }
        ),
      candidates: (ontologyId: string, versionId: string) =>
        request<ProfileCandidates>(`/ontologies/${ontologyId}/${versionId}/profile/candidates`),
    },

    meta: {
      get: (ontologyId: string, versionId: string) =>
        request<OntologyMetaProfile>(`/ontologies/${ontologyId}/${versionId}/meta`),
      patch: (ontologyId: string, versionId: string, body: MetaProfilePatch) =>
        request<OntologyMetaProfile>(`/ontologies/${ontologyId}/${versionId}/meta`, {
          method: 'PATCH',
          body: JSON.stringify(body),
        }),
      detect: (ontologyId: string, versionId: string) =>
        request<OntologyMetaProfile>(
          `/ontologies/${ontologyId}/${versionId}/meta/detect`,
          { method: 'POST' }
        ),
      candidates: (ontologyId: string, versionId: string) =>
        request<{ version_id: string; [key: string]: unknown }>(
          `/ontologies/${ontologyId}/${versionId}/meta/candidates`
        ),
    },

    reuse: (ontologyId: string, versionId: string) =>
      request<ReuseReport>(`/ontologies/${ontologyId}/${versionId}/reuse`),
  },

  globalSearch: {
    search: (q: string, limit = 20, semantic = false, types: string[] = []) => {
      const params = new URLSearchParams({ q, limit: String(limit) })
      if (semantic) params.set('semantic', 'true')
      types.forEach(t => params.append('types', t))
      return fetch(`/api/v1/search?${params}`)
        .then(r => r.json()) as Promise<{
          results: SearchResult[]
          count: number
          truncated: boolean
          semantic_results?: SearchResult[]
        }>
    },
    autocomplete: (q: string, cursor = -1, ontologyIds: string[] = []) => {
      const params = new URLSearchParams({ q, cursor: String(cursor) })
      ontologyIds.forEach(id => params.append('ontology_ids', id))
      return request<AutocompleteResponse>(`/autocomplete?${params}`)
    },
    // Cross-ontology MOS expression search. The server pre-filters to ontologies
    // whose entity_index contains the query's terms and only evaluates already-
    // reasoned versions — one request, no client fan-out. `warnings` reports
    // skipped-unclassified / ambiguous-label conditions.
    expression: (
      q: string,
      opts: { relation?: 'subclasses' | 'superclasses' | 'equivalent'; direct?: boolean; ontologyIds?: string[]; lang?: string | null; limit?: number } = {},
    ) => {
      const params = new URLSearchParams({ q, mode: 'expression', limit: String(opts.limit ?? 50) })
      if (opts.relation && opts.relation !== 'subclasses') params.set('relation', opts.relation)
      if (opts.direct) params.set('direct', 'true')
      if (opts.lang) params.set('lang', opts.lang)
      ;(opts.ontologyIds ?? []).forEach(id => params.append('ontology_ids', id))
      return request<{
        mode: string
        results: SearchResult[]
        count: number
        truncated: boolean
        warnings?: Array<{ type: string; count?: number; label?: string; ontology_id?: string }>
      }>(`/search?${params}`)
    },
  },

  languages: {
    list: () => request<OntologyLanguage[]>('/languages'),
  },

  reasoners: {
    list: () => request<ReasonerInfo[]>('/reasoners'),
  },

  federation: {
    // The catalogues directory (local + federated peers). Renders instantly:
    // uncached peers come back status 'pending' — fetch each one's health below.
    catalogues: () => request<CataloguesOverview>('/federation/catalogues'),
    // Live health + count probe for one peer (cache-then-live).
    peerHealth: (peerId: string) =>
      request<PeerHealth>(`/federation/peers/${encodeURIComponent(peerId)}/health`),
    // Admin peer CRUD (DB peers of the hybrid roster).
    listPeers: () => request<{ peers: FederationPeerAdmin[] }>('/federation/peers'),
    createPeer: (body: FederationPeerInput) =>
      request<FederationPeerAdmin>('/federation/peers', { method: 'POST', body: JSON.stringify(body) }),
    updatePeer: (peerId: string, body: Partial<FederationPeerInput>) =>
      request<FederationPeerAdmin>(`/federation/peers/${encodeURIComponent(peerId)}`, { method: 'PATCH', body: JSON.stringify(body) }),
    deletePeer: (peerId: string) =>
      request<void>(`/federation/peers/${encodeURIComponent(peerId)}`, { method: 'DELETE' }),
    // In-app browse of one peer's catalogue (paged).
    browsePeer: (peerId: string, opts?: { page?: number; pageSize?: number; q?: string }) => {
      const p = new URLSearchParams()
      if (opts?.page) p.set('page', String(opts.page))
      if (opts?.pageSize) p.set('page_size', String(opts.pageSize))
      if (opts?.q) p.set('q', opts.q)
      const qs = p.toString()
      return request<PeerBrowse>(`/federation/peers/${encodeURIComponent(peerId)}/artefacts${qs ? '?' + qs : ''}`)
    },
  },

  // Dashboard-selectable reasoner profiles (non-archived). Admin CRUD lives under api.admin.
  reasonerProfiles: {
    list: () => request<{ profiles: ReasonerProfile[] }>('/reasoner-profiles'),
  },

  jobs: {
    list: (params?: { type?: string; status?: string; limit?: number }) => {
      const q = new URLSearchParams()
      if (params?.type) q.set('type', params.type)
      if (params?.status) q.set('status', params.status)
      if (params?.limit) q.set('limit', String(params.limit))
      return request<{ jobs: Job[] }>(`/jobs?${q}`)
    },
    get: (id: string) => request<Job>(`/jobs/${id}`),
  },

  apiKeys: {
    list: () => request<{ api_keys: ApiKey[] }>('/api-keys'),
    create: (name: string, scopes: string[]) =>
      request<ApiKey>('/api-keys', {
        method: 'POST',
        body: JSON.stringify({ name, scopes }),
      }),
    revoke: (id: string) => request<void>(`/api-keys/${id}`, { method: 'DELETE' }),
  },

  webhooks: {
    list: () => request<{ webhooks: Webhook[] }>('/webhooks'),
    get: (id: string) => request<Webhook>(`/webhooks/${id}`),
    deliveries: (id: string) =>
      request<{ deliveries: WebhookDelivery[] }>(`/webhooks/${id}/deliveries`),
    create: (url: string, events: string[], secret?: string) =>
      request<Webhook>('/webhooks', {
        method: 'POST',
        body: JSON.stringify({ url, events, secret }),
      }),
    delete: (id: string) => request<void>(`/webhooks/${id}`, { method: 'DELETE' }),
    test: (id: string) =>
      request<{ delivery_id: string; status: string }>(`/webhooks/${id}/test`, { method: 'POST' }),
  },

  savedQueries: {
    create: (body: { name: string; description?: string; query_text: string; tags: string[]; is_public: boolean }) =>
      request<SavedQuery>('/sparql/queries', { method: 'POST', body: JSON.stringify(body) }),

    list: () =>
      request<{ queries: SavedQuery[] }>('/sparql/queries'),

    listPublic: (params: { q?: string; ontology?: string; user_id?: string; limit?: number; offset?: number }) => {
      const p = new URLSearchParams()
      if (params.q) p.set('q', params.q)
      if (params.ontology) p.set('ontology', params.ontology)
      if (params.user_id) p.set('user_id', params.user_id)
      if (params.limit !== undefined) p.set('limit', String(params.limit))
      if (params.offset !== undefined) p.set('offset', String(params.offset))
      return request<{ queries: SavedQuery[]; total: number }>(`/sparql/queries/public?${p}`)
    },

    get: (id: string) =>
      request<SavedQuery>(`/sparql/queries/${id}`),

    update: (id: string, body: Partial<{ name: string; description: string; query_text: string; tags: string[]; is_public: boolean }>) =>
      request<SavedQuery>(`/sparql/queries/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),

    delete: (id: string) =>
      request<void>(`/sparql/queries/${id}`, { method: 'DELETE' }),

    listStarters: () =>
      request<{ starters: StarterQuery[] }>('/sparql/starters'),
  },

  coverage: {
    fleet: () => request<CoverageFleet>('/coverage/public'),
    version: (ontologyId: string, versionId: string) =>
      request<CoverageRecord>(`/ontologies/${ontologyId}/${versionId}/coverage`),
    documentation: (ontologyId: string, versionId: string) =>
      request<DocumentationBreakdown>(
        `/ontologies/${ontologyId}/${versionId}/documentation`),
  },

  owl_profile: {
    fleet: () => request<OwlProfileFleet>('/owl-profile/public'),
    version: (ontologyId: string, versionId: string) =>
      request<OwlProfileRecord>(`/ontologies/${ontologyId}/${versionId}/owl-profile`),
  },

  reuse: {
    fleet: () => request<ReuseFleet>('/reuse/fleet'),
  },

  fair: {
    report: (ontologyId: string, versionId?: string) =>
      request<FairReport>(
        `/ontologies/${ontologyId}/fair${versionId ? `?version_id=${versionId}` : ''}`),
    fleet: () => request<FairFleet>('/fair/fleet'),
    history: (days = 365) => request<FairHistory>(`/fair/fleet/history?days=${days}`),
  },

  stats: {
    get: () =>
      request<{
        total_ontologies: number
        total_versions: number
        storage_bytes: number
        total_queries: number
        uploads_per_month: Array<{ month: string; count: number }>
        queries_per_month: Array<{ month: string; count: number }>
        job_durations: Array<{ month: string; avg_seconds: number }>
      }>('/stats'),
    public: () =>
      request<{
        total_ontologies: number
        total_classes: number
        unique_classes: number
        total_object_properties: number
        unique_object_properties: number
        total_data_properties: number
        unique_data_properties: number
        total_annotation_properties: number
        unique_annotation_properties: number
        total_axioms: number
        total_individuals: number
        unique_individuals: number
        unique_concepts?: number
      }>('/stats/public'),
    usagePublic: (granularity = 'month', periods = 12) =>
      request<UsagePublic>(`/stats/usage/public?granularity=${granularity}&periods=${periods}`),
    usageMine: (granularity = 'month', periods = 12) =>
      request<UsageMine>(`/stats/usage/mine?granularity=${granularity}&periods=${periods}`),
    usageTimeseries: (ids: string[], kind = 'view', granularity = 'month', periods = 12) =>
      request<UsageTimeseries>(
        `/stats/usage/timeseries?ontology_ids=${encodeURIComponent(ids.join(','))}` +
        `&kind=${kind}&granularity=${granularity}&periods=${periods}`,
      ),
  },

  admin: {
    overview: () => request<AdminOverview>('/admin/overview'),

    // Pipeline-stage coverage: per-stage done/missing counts + per-ontology
    // stage map (latest version each) for the admin status cards + filter.
    coverage: () => request<AdminCoverage>('/admin/ontologies/coverage'),

    // Reasoner profiles (admin CRUD; delete = soft-archive).
    reasonerProfiles: () => request<{ profiles: ReasonerProfile[] }>('/admin/reasoner-profiles'),
    createReasonerProfile: (body: ReasonerProfileInput) =>
      request<ReasonerProfile>('/admin/reasoner-profiles', {
        method: 'POST',
        body: JSON.stringify(body),
      }),
    updateReasonerProfile: (id: string, body: Partial<ReasonerProfileInput>) =>
      request<ReasonerProfile>(`/admin/reasoner-profiles/${id}`, {
        method: 'PATCH',
        body: JSON.stringify(body),
      }),
    archiveReasonerProfile: (id: string) =>
      request<{ id: string; archived: boolean }>(`/admin/reasoner-profiles/${id}`, {
        method: 'DELETE',
      }),
    maintainerRequests: (status?: string) =>
      request<{ requests: MaintainerRequest[] }>(
        `/admin/maintainer-requests${status ? `?status=${encodeURIComponent(status)}` : ''}`,
      ),
    approveMaintainerRequest: (id: string, note?: string) =>
      request<MaintainerRequest>(`/admin/maintainer-requests/${id}/approve`, {
        method: 'POST', body: JSON.stringify({ note: note ?? null }),
      }),
    denyMaintainerRequest: (id: string, note?: string) =>
      request<MaintainerRequest>(`/admin/maintainer-requests/${id}/deny`, {
        method: 'POST', body: JSON.stringify({ note: note ?? null }),
      }),
    checkUpdate: (ontologyId: string) =>
      request<{ status: 'up_to_date' | 'update_queued' | 'no_source_url' | 'unversioned_change'
                fetched_triple_count?: number | null; current_triple_count?: number | null
                task_id?: string }>(
        `/admin/ontologies/${ontologyId}/check-update`,
        { method: 'POST' }
      ),
    workers: () => request<{ tasks: WorkerTask[] }>('/admin/workers'),
    revokeWorker: (taskId: string, versionId?: string) => {
      const params = versionId ? `?version_id=${encodeURIComponent(versionId)}` : ''
      return request<{ status: string; task_id: string }>(`/admin/workers/${taskId}${params}`, { method: 'DELETE' })
    },
    queueIngest: (ontologyId: string) =>
      request<{ status: string; task_id: string; method: 'iri' | 'url' }>(
        `/admin/ontologies/${ontologyId}/ingest`,
        { method: 'POST' }
      ),
    queueIndex: (ontologyId: string) =>
      request<{ status: string; task_id: string }>(
        `/admin/ontologies/${ontologyId}/index`,
        { method: 'POST' }
      ),
    queueEmbed: (ontologyId: string) =>
      request<{ status: string; task_id: string }>(
        `/admin/ontologies/${ontologyId}/embed`,
        { method: 'POST' }
      ),
    queueReason: (ontologyId: string) =>
      request<{ status: string; task_id: string }>(
        `/admin/ontologies/${ontologyId}/reason`,
        { method: 'POST' }
      ),
    queueDetectProfile: (ontologyId: string) =>
      request<{ status: string; task_id: string }>(
        `/admin/ontologies/${ontologyId}/detect-profile`,
        { method: 'POST' }
      ),
    // Queue one pipeline action for many ontologies at once (bulk-action bar).
    bulkAction: (action: BulkAction, ontologyIds: string[]) =>
      request<BulkActionResult>('/admin/ontologies/bulk', {
        method: 'POST',
        body: JSON.stringify({ action, ontology_ids: ontologyIds }),
      }),

    clearJobs: () =>
      request<{ deleted: number }>(`/admin/jobs`, { method: 'DELETE' }),

    versions: (ontologyId: string) =>
      request<AdminVersionsResponse>(`/admin/ontologies/${ontologyId}/versions`),

    queueIndexForVersion: (versionId: string) =>
      request<{ status: string; task_id: string }>(
        `/admin/versions/${versionId}/index`,
        { method: 'POST' }
      ),

    queueEmbedForVersion: (versionId: string) =>
      request<{ status: string; task_id: string }>(
        `/admin/versions/${versionId}/embed`,
        { method: 'POST' }
      ),

    queueReasonForVersion: (versionId: string) =>
      request<{ status: string; task_id: string }>(
        `/admin/versions/${versionId}/reason`,
        { method: 'POST' }
      ),

    queueDetectProfileForVersion: (versionId: string) =>
      request<{ status: string; task_id: string }>(
        `/admin/versions/${versionId}/detect-profile`,
        { method: 'POST' }
      ),

    queueIngestForVersion: (versionId: string) =>
      request<{ status: string; task_id: string; method: 'iri' | 'url' }>(
        `/admin/versions/${versionId}/ingest`,
        { method: 'POST' }
      ),

    // Clear the #364 quality gate for a held (needs_review) version → public.
    publishVersion: (versionId: string) =>
      request<{ status: string; version_id: string }>(
        `/admin/versions/${versionId}/publish`,
        { method: 'POST' }
      ),

    // #364 Phase 3 — stale-review queue: held versions across all ontologies,
    // oldest first; min_age_days filters to the backlog (e.g. 14 for > 2 weeks).
    heldVersions: (minAgeDays = 0) =>
      request<HeldQueueResponse>(
        `/admin/versions/held?min_age_days=${minAgeDays}&limit=1000`
      ),

    // Honest re-run of the quality gate on many held versions (publishes the ones
    // that now pass) — not the publishVersion override.
    bulkReevaluate: (versionIds: string[]) =>
      request<BulkReevaluateResponse>(`/admin/versions/bulk-reevaluate`, {
        method: 'POST',
        body: JSON.stringify({ version_ids: versionIds }),
      }),

    queueDiff: (fromVersionId: string, toVersionId: string) =>
      request<{ status: string; task_id: string }>(
        `/admin/diffs/queue`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ from_version_id: fromVersionId, to_version_id: toVersionId }),
        }
      ),

    recomputeAllDiffs: (ontologyId: string) =>
      request<{ queued: number }>(
        `/admin/ontologies/${ontologyId}/diffs/recompute-all`,
        { method: 'POST' }
      ),

    importStarters: (payload: ImportStartersPayload): Promise<ImportStartersResponse> => {
      const form = new FormData()
      if ('file' in payload) {
        form.append('file', payload.file)
      } else if ('source_url' in payload) {
        form.append('source_url', payload.source_url)
      } else {
        form.append('text', payload.text)
      }
      return request<ImportStartersResponse>('/sparql/starters/import', {
        method: 'POST',
        body: form,
      })
    },
  },

  meta: {
    bulk: (ids: string[]) =>
      request<BulkMetaItem[]>(`/meta?ids=${ids.join(',')}`),
  },

  compare: {
    get: (fromVid: string, toVid: string) =>
      request<OntologyComparison | ComparisonPending>(
        `/compare?from_version_id=${encodeURIComponent(fromVid)}&to_version_id=${encodeURIComponent(toVid)}`
      ),
    compute: (fromVid: string, toVid: string) =>
      request<{ status: string }>(
        `/compare/compute?from_version_id=${encodeURIComponent(fromVid)}&to_version_id=${encodeURIComponent(toVid)}`,
        { method: 'POST' }
      ),
  },
}
