import { useState, useMemo, memo, useRef, useEffect, lazy, Suspense } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useQuery, useInfiniteQuery } from '@tanstack/react-query'
import { useWindowVirtualizer } from '@tanstack/react-virtual'
import { useOntologiesInfinite } from '../hooks/useOntologiesInfinite'
import { useRepositoryLanguages } from '../hooks/useRepositoryLanguages'
import { useIsMobile } from '../hooks/useIsMobile'
import { api, Ontology, OwlProfileFleetEntry, ProfileName, LanguageTier, FederatedResult, slugFromIri } from '../lib/api'
import { endonym } from '../components/LanguagePicker'
import ResolvableBadge from '../components/ResolvableBadge'
import { safeHttp } from '../lib/safeUrl'

// The secondary tabs (Coverage/OWL Profile/Compare/Reuse — the last two pull the
// heavier diff/compare code) only render when their tab is active, so lazy-load
// them: the default List tab, the /ontologies landing view, ships without them.
const Coverage = lazy(() => import('./Coverage'))
const OwlProfile = lazy(() => import('./OwlProfile'))
const Compare = lazy(() => import('./Compare'))
const Reuse = lazy(() => import('./Reuse').then(m => ({ default: m.Reuse })))
const Fair = lazy(() => import('./Fair'))
const FederatedSources = lazy(() => import('./FederatedSources'))

type Tab = 'list' | 'coverage' | 'profiles' | 'compare' | 'reuse' | 'fair' | 'federation'
const TAB_VALUES: Tab[] = ['list', 'coverage', 'profiles', 'compare', 'reuse', 'fair', 'federation']
const TAB_LABELS: Record<Tab, string> = {
  list:        'List',
  coverage:    'Coverage',
  profiles:    'OWL Profile',
  compare:     'Compare',
  reuse:       'Reuse',
  fair:        'FAIR',
  federation:  'Federation',
}

// Page size for browsing a federated catalogue into the list. Kept in lock-step
// with the backend warm task's BROWSE_WARM_PAGE_SIZE (modules/federation/
// catalogues.py) so the pre-warmed page-1 is a cache hit on first render.
const BROWSE_PAGE_SIZE = 50

// ── Helpers ───────────────────────────────────────────────────────────────────

function fmtCount(n: number | null | undefined): string {
  if (n == null) return '—'
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(0)}K`
  return String(n)
}

function displayName(o: Ontology): string {
  if (o.shortname) return o.shortname
  const last = o.iri.replace(/[/#]+$/, '').split(/[/#]/).pop() ?? o.iri
  return last.replace(/\.(owl|ttl|rdf|obo|json|xml|nt)$/i, '')
}

// Per-row group badges (provenance tags only). metadata/biomedical removed
// (never assigned to any ontology); skos is intentionally absent — it's a
// derived property, surfaced as a filter chip, not a group tag.
const GROUP_LABELS: Record<string, string> = {
  upper:       'Upper Ontology',
  sulo_family: 'SULO Family',
  obo:         'OBO Foundry',
  bioportal:   'BioPortal',
  lov:         'LOV',
}

const GROUP_COLORS: Record<string, { bg: string; border: string; color: string }> = {
  upper:       { bg: 'rgba(97,175,239,0.12)',  border: 'rgba(97,175,239,0.4)',  color: 'var(--od-blue)' },
  sulo_family: { bg: 'rgba(229,192,123,0.12)', border: 'rgba(229,192,123,0.4)', color: 'var(--od-yellow)' },
  obo:         { bg: 'rgba(152,195,121,0.12)', border: 'rgba(152,195,121,0.4)', color: 'var(--od-green)' },
  bioportal:   { bg: 'rgba(86,182,194,0.12)',  border: 'rgba(86,182,194,0.4)',  color: 'var(--od-cyan)' },
  lov:         { bg: 'rgba(240,136,62,0.12)',  border: 'rgba(240,136,62,0.4)',  color: 'var(--orange)' },
  // Filter-chip color only (SKOS is a derived filter, not a per-row group badge).
  skos:        { bg: 'rgba(198,120,221,0.12)', border: 'rgba(198,120,221,0.4)', color: 'var(--od-purple)' },
}

function IriChip({ iri }: { iri: string }) {
  const [copied, setCopied] = useState(false)
  function copy(e: React.MouseEvent) {
    e.preventDefault()
    e.stopPropagation()
    navigator.clipboard.writeText(iri).then(() => {
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    })
  }
  return (
    <button
      onClick={copy}
      title={iri}
      style={{
        fontSize: 10, padding: '1px 7px', borderRadius: 3,
        border: '1px solid var(--border)',
        background: copied ? 'rgba(100,200,100,0.1)' : 'transparent',
        color: copied ? 'var(--accent)' : 'var(--text-dim)',
        cursor: 'pointer', fontFamily: 'monospace', flexShrink: 0,
      }}
    >
      {copied ? '✓ copied' : 'IRI'}
    </button>
  )
}

// Per-row provenance chip: which catalogue a result came from. Local rows are this
// instance ("OntoExplorer"); federated rows carry their peer's label.
function SourceChip({ label, local }: { label: string; local?: boolean }) {
  const c = local
    ? { bg: 'rgba(97,175,239,0.12)', border: 'rgba(97,175,239,0.4)', color: 'var(--od-blue)' }
    : { bg: 'rgba(198,120,221,0.12)', border: 'rgba(198,120,221,0.4)', color: 'var(--od-purple)' }
  return (
    <span title={local ? 'This catalogue' : `Federated from ${label}`} style={{
      fontSize: 9, padding: '1px 6px', borderRadius: 10,
      background: c.bg, border: `1px solid ${c.border}`,
      color: c.color, fontWeight: 600, letterSpacing: 0.3, flexShrink: 0,
    }}>
      {label}
    </span>
  )
}

// ── Row ───────────────────────────────────────────────────────────────────────

const PROFILE_BADGE_COLORS: Record<ProfileName, { bg: string; border: string; color: string }> = {
  el: { bg: 'rgba(97,175,239,0.12)',  border: 'rgba(97,175,239,0.4)',  color: 'var(--od-blue)' },
  rl: { bg: 'rgba(152,195,121,0.12)', border: 'rgba(152,195,121,0.4)', color: 'var(--od-green)' },
  ql: { bg: 'rgba(229,192,123,0.12)', border: 'rgba(229,192,123,0.4)', color: 'var(--od-yellow)' },
  dl: { bg: 'rgba(198,120,221,0.12)', border: 'rgba(198,120,221,0.4)', color: 'var(--od-purple)' },
}

function ProfileBadges({ entry }: { entry: OwlProfileFleetEntry | undefined }) {
  if (!entry) return null
  const profiles: ProfileName[] = (['dl', 'el', 'ql', 'rl'] as const).filter(p => {
    if (p === 'dl') return entry.in_dl
    if (p === 'el') return entry.in_el
    if (p === 'ql') return entry.in_ql
    return entry.in_rl
  })
  if (profiles.length === 0) return null
  return (
    <>
      {profiles.map(p => {
        const c = PROFILE_BADGE_COLORS[p]
        return (
          <span
            key={p}
            title={`Conforms to OWL 2 ${p.toUpperCase()}`}
            style={{
              fontSize: 9, padding: '1px 6px', borderRadius: 10,
              background: c.bg, border: `1px solid ${c.border}`,
              color: c.color, fontWeight: 600, letterSpacing: 0.3, flexShrink: 0,
            }}
          >
            {p.toUpperCase()}
          </span>
        )
      })}
    </>
  )
}

const OntologyRow = memo(function OntologyRow({ o, profileEntry, showSource }: { o: Ontology; profileEntry: OwlProfileFleetEntry | undefined; showSource?: boolean }) {
  const navigate = useNavigate()
  const [descExpanded, setDescExpanded] = useState(false)
  const latest = o.latest_version
  const hasStats = o.class_count != null || o.property_count != null || o.triple_count != null || o.individual_count != null || o.object_property_count != null
  const knownGroups = (o.groups ?? []).filter(g => g in GROUP_LABELS)
  const lastModified = latest?.created_at ?? o.created_at

  return (
    <div
      className="ontology-row"
      onClick={() => latest && navigate(`/ontologies/${o.shortname ?? slugFromIri(o.iri)}`)}
      style={{ cursor: latest ? 'pointer' : 'default', borderBottom: '2px solid var(--border)', padding: '10px 12px' }}
    >
        {/* Name · IRI chip · group badges */}
        {o.label && (
          <div style={{ fontSize: 13, fontWeight: 500, color: 'var(--text)', marginBottom: 2 }}>
            {o.label}
          </div>
        )}
        <div style={{ display: 'flex', alignItems: 'baseline', gap: 8, flexWrap: 'wrap' }}>
          <span style={{ color: 'var(--accent)', fontWeight: 500, wordBreak: 'break-word', minWidth: 0 }}>{displayName(o)}</span>
          {showSource && <SourceChip label="OntoExplorer" local />}
          <IriChip iri={o.iri} />
          <ResolvableBadge resolvable={o.resolvable} checkedAt={o.resolve_checked_at} />
          <TierChip tier={o.language_tier} />
          <ProfileBadges entry={profileEntry} />
          {knownGroups.map(g => {
            const c = GROUP_COLORS[g]
            return (
              <span key={g} style={{
                fontSize: 9, padding: '1px 6px', borderRadius: 10,
                background: c.bg, border: `1px solid ${c.border}`,
                color: c.color, fontWeight: 600, letterSpacing: 0.3, flexShrink: 0,
              }}>
                {GROUP_LABELS[g]}
              </span>
            )
          })}
        </div>

        {/* Languages */}
        {(o.languages ?? []).length > 0 && (
          <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap', marginTop: 6 }}>
            {o.languages!.map(l => (
              <span key={l.lang} title={`${l.label_count} labels in ${l.lang}`} style={{
                fontSize: 9, padding: '1px 6px', borderRadius: 10,
                background: 'rgba(86,182,194,0.10)', border: '1px solid rgba(86,182,194,0.35)',
                color: 'var(--od-cyan)', fontWeight: 600, letterSpacing: 0.3, flexShrink: 0,
              }}>
                {l.lang}
              </span>
            ))}
          </div>
        )}

        {/* Description */}
        {o.description && (() => {
          const TRUNC_AT = 280
          const needsToggle = o.description.length > TRUNC_AT
          const shown = !descExpanded && needsToggle
            ? o.description.slice(0, TRUNC_AT).trimEnd() + '… '
            : o.description + (needsToggle ? ' ' : '')
          return (
            <div style={{ marginTop: 6, color: 'var(--text-dim)', fontSize: 11, lineHeight: 1.4 }}>
              {shown}
              {needsToggle && (
                <button
                  onClick={e => { e.stopPropagation(); setDescExpanded(v => !v) }}
                  style={{
                    fontSize: 10, color: 'var(--accent)', background: 'none',
                    border: 'none', padding: 0, cursor: 'pointer',
                  }}
                >
                  {descExpanded ? 'less' : 'more…'}
                </button>
              )}
            </div>
          )
        })()}

        {/* Stats · last modified */}
        <div style={{
          marginTop: 6, color: 'var(--text-dim)', fontSize: 'var(--font-size-sm)',
          fontVariantNumeric: 'tabular-nums',
        }}>
          {hasStats ? (
            <>
              {fmtCount(o.class_count)} cls
              {o.object_property_count != null && o.object_property_count > 0 && (
                <><span style={{ color: 'var(--border)', margin: '0 4px' }}>·</span>{fmtCount(o.object_property_count)} obj</>
              )}
              {o.datatype_property_count != null && o.datatype_property_count > 0 && (
                <><span style={{ color: 'var(--border)', margin: '0 4px' }}>·</span>{fmtCount(o.datatype_property_count)} data</>
              )}
              {o.annotation_property_count != null && o.annotation_property_count > 0 && (
                <><span style={{ color: 'var(--border)', margin: '0 4px' }}>·</span>{fmtCount(o.annotation_property_count)} ann</>
              )}
              {o.individual_count != null && o.individual_count > 0 && (
                <><span style={{ color: 'var(--border)', margin: '0 4px' }}>·</span>{fmtCount(o.individual_count)} ind</>
              )}
              {o.triple_count != null && (
                <><span style={{ color: 'var(--border)', margin: '0 4px' }}>·</span>{fmtCount(o.triple_count)} axioms</>
              )}
              <span style={{ color: 'var(--border)', margin: '0 4px' }}>·</span>
            </>
          ) : null}
          <span title={`Last modified ${new Date(lastModified).toLocaleString()}`}>
            modified {new Date(lastModified).toLocaleDateString()}
          </span>
        </div>
    </div>
  )
})

// A federated (remote MOD-API) result, rendered inline in the same list as local
// ontologies. Clicking opens the peer's web UI in a new tab (local rows navigate
// in-app). Lighter than OntologyRow — remote catalogues expose less metadata.
// The landing URL and IRI are untrusted remote values: only an http(s) one becomes
// a link; otherwise the row renders as plain, non-clickable text.
function FederatedRow({ r }: { r: FederatedResult }) {
  const [descExpanded, setDescExpanded] = useState(false)
  const name = r.title?.trim() || r.acronym || r.iri
  const href = safeHttp(r.source_landing_url) ?? safeHttp(r.iri)
  const rowStyle = { display: 'block', textDecoration: 'none', borderBottom: '2px solid var(--border)', padding: '10px 12px' }
  const body = (
    <>
      <div style={{ display: 'flex', alignItems: 'baseline', gap: 8, flexWrap: 'wrap' }}>
        <span style={{ color: 'var(--accent)', fontWeight: 500, wordBreak: 'break-word', minWidth: 0 }}>{name}</span>
        <SourceChip label={r.source.label} />
        {href && <span title="Opens in the source catalogue (new tab)" style={{ fontSize: 10, color: 'var(--text-dim)' }}>↗</span>}
      </div>
      {r.description && (() => {
        const TRUNC_AT = 280
        const needsToggle = r.description.length > TRUNC_AT
        const shown = !descExpanded && needsToggle
          ? r.description.slice(0, TRUNC_AT).trimEnd() + '… '
          : r.description
        return (
          <div style={{ marginTop: 6, color: 'var(--text-dim)', fontSize: 11, lineHeight: 1.4 }}>
            {shown}
            {needsToggle && (
              <button
                onClick={e => { e.preventDefault(); e.stopPropagation(); setDescExpanded(v => !v) }}
                style={{ fontSize: 10, color: 'var(--accent)', background: 'none', border: 'none', padding: 0, cursor: 'pointer' }}
              >
                {descExpanded ? 'less' : 'more…'}
              </button>
            )}
          </div>
        )
      })()}
    </>
  )
  return href ? (
    <a href={href} target="_blank" rel="noopener noreferrer" className="ontology-row" style={{ ...rowStyle, cursor: 'pointer' }}>
      {body}
    </a>
  ) : (
    <div className="ontology-row" style={rowStyle}>{body}</div>
  )
}

// A rendered list item: a federated remote result, or a local ontology.
type ListItem = { kind: 'fed'; r: FederatedResult } | { kind: 'local'; o: Ontology }

// ── Sort ─────────────────────────────────────────────────────────────────────

type SortCol = 'name' | 'date'
type SortDir = 'asc' | 'desc'

// ── Group filter ─────────────────────────────────────────────────────────────

const GROUPS: { value: string; label: string }[] = [
  { value: '',            label: 'All' },
  { value: 'upper',       label: 'Upper Ontology' },
  { value: 'sulo_family', label: 'SULO Family' },
  { value: 'obo',         label: 'OBO Foundry' },
  { value: 'bioportal',   label: 'BioPortal' },
  { value: 'lov',         label: 'LOV' },
  // Derived filter (not a group tag): SKOS vocabularies, via ?skos=true. Wired
  // in the list query below — selecting it sends skos=true, not group=skos.
  { value: 'skos',        label: 'SKOS' },
]

// ── Profile filter ────────────────────────────────────────────────────────────

// ── Expressivity filter ───────────────────────────────────────────────────────
// One selector combining the language tiers with the OWL 2 profiles. Tiers drive
// the `language` filter; profiles drive the `profile` filter; the two are mutually
// exclusive in the UI (picking one clears the other). Ordered coarsest→finest:
// the OWL 2 profiles sit under OWL (between OWL and RDFS-Plus).
type ExprOption =
  | { kind: 'all'; label: string }
  | { kind: 'tier'; value: LanguageTier; label: string }
  | { kind: 'profile'; value: ProfileName; label: string }

const EXPRESSIVITY_OPTIONS: ExprOption[] = [
  { kind: 'all',                          label: 'All' },
  { kind: 'tier',    value: 'owl',        label: 'OWL' },
  { kind: 'profile', value: 'dl',         label: 'OWL 2 DL' },
  { kind: 'profile', value: 'el',         label: 'OWL 2 EL' },
  { kind: 'profile', value: 'ql',         label: 'OWL 2 QL' },
  { kind: 'profile', value: 'rl',         label: 'OWL 2 RL' },
  { kind: 'tier',    value: 'rdfs-plus',  label: 'RDFS-Plus' },
  { kind: 'tier',    value: 'rdfs',       label: 'RDFS' },
  { kind: 'tier',    value: 'rdf',        label: 'RDF' },
]

// Badge fills carry white text, so each is dark enough for white to clear 4.5:1
// (#192): the original brand-ish hues were too light (white ~3.4–4.2:1).
const TIER_BADGE: Record<string, { label: string; color: string }> = {
  rdf: { label: 'RDF', color: '#5f6b7a' },
  rdfs: { label: 'RDFS', color: '#1f7d55' },
  'rdfs-plus': { label: 'RDFS-Plus', color: '#2f6ca8' },
  owl: { label: 'OWL', color: '#7c3aed' },
}

function TierChip({ tier }: { tier?: string | null }) {
  if (!tier) return null
  const t = TIER_BADGE[tier]
  if (!t) return null
  return (
    <span
      title={`Language tier: ${t.label}`}
      style={{
        fontSize: 10, fontWeight: 700, padding: '1px 7px', borderRadius: 999,
        color: '#fff', background: t.color, whiteSpace: 'nowrap',
      }}
    >
      {t.label}
    </span>
  )
}

// ── Page ──────────────────────────────────────────────────────────────────────

export default function Ontologies() {
  const [searchParams, setSearchParams] = useSearchParams()
  const tabParam = searchParams.get('tab')
  const tab: Tab = (TAB_VALUES as string[]).includes(tabParam ?? '')
    ? (tabParam as Tab)
    : 'list'
  function setTab(next: Tab) {
    const params = new URLSearchParams(searchParams)
    if (next === 'list') params.delete('tab')
    else params.set('tab', next)
    setSearchParams(params)
  }
  // From the Sources tab: show the List tab filtered to one catalogue. 'local' shows
  // this instance; a peer id scopes to that federated catalogue (federated results
  // load once the viewer types a query — the search box is focused to invite that).
  function browseSource(id: string) {
    setRepos(new Set([id]))
    setAdvancedOpen(true)
    setTab('list')
  }

  const isMobile = useIsMobile()
  const [query, setQuery] = useState('')
  // Repository filter: 'all' = every source; 'local' (default) = this instance only.
  const [repos, setRepos] = useState<Set<string>>(new Set(['local']))
  const [group, setGroup] = useState('')
  const [license, setLicense] = useState('')   // '' = any, 'none' = no license, else an SPDX id
  const [profile, setProfile] = useState<'' | ProfileName>('')
  const [language, setLanguage] = useState<'' | LanguageTier>('')
  const [langs, setLangs] = useState<Set<string>>(new Set())
  const [langsExpanded, setLangsExpanded] = useState(false)
  // All filter-chip groups (Group, Expressivity, License, Language, Source) live
  // behind one "Advanced options" toggle, collapsed by default at every width.
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const [sortCol, setSortCol] = useState<SortCol>('name')
  const [sortDir, setSortDir] = useState<SortDir>('asc')
  const reuses = searchParams.get('reuses') ?? undefined
  // Server-side pagination: the server owns sort + every filter (incl. the
  // language-code facet), and we page in on scroll. `ontologies` is the pages
  // flattened; `total` is the full match count for the header.
  const {
    ontologies, total, isLoading,
    fetchNextPage, hasNextPage, isFetchingNextPage,
  } = useOntologiesInfinite({
    query,
    // 'skos' is a derived filter, not a group tag → send skos=true, not group=skos.
    group: group === 'skos' ? undefined : (group || undefined),
    skos: group === 'skos',
    license: license || undefined,
    profile: profile || undefined,
    reuses,
    language: language || undefined,
    langs: [...langs],
    sort: sortCol,
    dir: sortDir,
  })
  // Federated fan-out: fetched whenever there's a query — so the Repository filter can
  // list the catalogues that answered — but the Repository filter controls which
  // sources are actually SHOWN (default: this instance only, no checkbox needed).
  const fedEnabled = query.trim().length >= 2
  const { data: fedData } = useQuery({
    queryKey: ['ontologies-federated', query],
    queryFn: () =>
      api.ontologies.list(0, 50, query, undefined, undefined, undefined, false, undefined, 'list', { federated: true }),
    enabled: fedEnabled,
  })
  const fedResults: FederatedResult[] = fedEnabled ? (fedData?.federated?.results ?? []) : []
  // Repository filter options come from the federation overview (the configured
  // peers), NOT from a search response — so the sources appear as chips even before
  // any query is typed. Shares the ['federation-catalogues'] cache with the Federation tab.
  const { data: fedOverview } = useQuery({
    queryKey: ['federation-catalogues'],
    queryFn: () => api.federation.catalogues(),
    staleTime: 60_000,
  })
  const fedPeers = (fedOverview?.catalogues ?? []).filter(c => c.kind === 'federated' && c.enabled)
  // GitHub catalogue ordered first (right after OntoExplorer).
  const orderedCats = [...fedPeers].sort(
    (a, b) => (a.id === 'github-catalogue' ? 0 : 1) - (b.id === 'github-catalogue' ? 0 : 1),
  )
  const repoOptions = [
    { id: 'all', label: 'All' },
    { id: 'local', label: 'OntoExplorer' },
    ...orderedCats.map(c => ({ id: c.id, label: c.label })),
  ]
  const showAll = repos.has('all')
  const showLocal = showAll || repos.has('local')
  // Federated catalogues currently selected (excludes 'all'/'local').
  const selectedFedIds = orderedCats.map(c => c.id).filter(id => repos.has(id))
  // Browse mode: no (search) query AND at least one federated catalogue selected
  // (but not the "All" chip, which with no query stays the local-only browse). Then
  // we page each selected peer's *whole* catalogue into the list via the cached
  // browse endpoint — the "select AgroPortal to see its entries" path. With a query
  // typed, the cross-source search fan-out (fedPrefixRows) takes over instead.
  const browseMode = !fedEnabled && !showAll && selectedFedIds.length > 0
  const browse = useInfiniteQuery({
    queryKey: ['federation-browse', selectedFedIds.join(','), BROWSE_PAGE_SIZE],
    enabled: browseMode,
    initialPageParam: 1,
    queryFn: async ({ pageParam }) => {
      const page = pageParam as number
      const per = await Promise.all(
        selectedFedIds.map(id => api.federation.browsePeer(id, { page, pageSize: BROWSE_PAGE_SIZE })),
      )
      return { page, per }
    },
    getNextPageParam: (last) =>
      last.per.some(b => b.total != null && last.page * BROWSE_PAGE_SIZE < (b.total ?? 0))
        ? last.page + 1
        : undefined,
    staleTime: 60_000,
  })
  const browsePages = browseMode ? (browse.data?.pages ?? []) : []
  // Interleave by page, keeping each peer's own order within a page.
  const browseRows: FederatedResult[] = browsePages.flatMap(pg => pg.per.flatMap(b => b.results))
  const browseStatuses = browsePages.at(-1)?.per ?? []   // latest per-peer outcome
  const browseTotal = browseStatuses.reduce((n, b) => n + (b.total ?? b.results.length), 0)
  // Local rows only join a browse once the federated catalogue is fully paged, so the
  // remote entries the user asked for aren't buried under the 1,900-row local list.
  const browseExhausted = browseMode && !browse.hasNextPage && !browse.isFetchingNextPage
  const showLocalRows = browseMode ? (showLocal && browseExhausted) : showLocal

  // The federated rows shown as the list prefix: browsed entries in browse mode,
  // else the cross-source search matches, filtered to the selected catalogues.
  const fedPrefixRows: FederatedResult[] = browseMode
    ? browseRows
    : fedResults.filter(r => showAll || repos.has(r.source.id))
  // Show per-row source chips only when more than one source is in view.
  const showSourceChips = showAll || fedPrefixRows.length > 0
  const repoFilterActive = !(repos.size === 1 && repos.has('local'))  // non-default
  // Combined render list: federated rows first (browsed catalogue, or cross-catalogue
  // search hits), then the local catalogue page. The Repository filter narrows both.
  const items: ListItem[] = [
    ...fedPrefixRows.map((r): ListItem => ({ kind: 'fed', r })),
    ...(showLocalRows ? ontologies.map((o): ListItem => ({ kind: 'local', o })) : []),
  ]
  const { data: licenseFacetData } = useQuery({
    queryKey: ['license-facets'],
    queryFn: () => api.ontologies.licenseFacets(),
    staleTime: 60_000,
  })
  // License filter chips: an "All" / "No license" pair plus the most common
  // SPDX licenses in the catalogue (data-driven, so the chips track reality).
  const licenseFacets = licenseFacetData?.facets ?? []
  const noneLicenseCount = licenseFacets.find(f => f.license === 'none')?.count ?? 0
  const topLicenses = licenseFacets.filter(f => f.license !== 'none').slice(0, 7)
  const activeFilterCount =
    (group ? 1 : 0) + (license ? 1 : 0) + (profile ? 1 : 0) + (language ? 1 : 0) + langs.size + (repoFilterActive ? 1 : 0)
  const repoLangs = useRepositoryLanguages()
  const { data: profileFleet } = useQuery({
    queryKey: ['owl-profile', 'fleet'],
    queryFn: () => api.owl_profile.fleet(),
    staleTime: 60_000,
  })
  const profileByOntologyId = useMemo(() => {
    const m = new Map<string, OwlProfileFleetEntry>()
    for (const e of profileFleet?.ontologies ?? []) m.set(e.id, e)
    return m
  }, [profileFleet])

  function toggleLang(lang: string) {
    setLangs(prev => {
      const next = new Set(prev)
      next.has(lang) ? next.delete(lang) : next.add(lang)
      return next
    })
  }

  function toggleRepo(id: string) {
    setRepos(prev => {
      if (id === 'all') return new Set(['all'])
      const next = new Set(prev)
      next.delete('all')                       // picking a specific repo clears "All"
      next.has(id) ? next.delete(id) : next.add(id)
      return next.size === 0 ? new Set(['local']) : next   // never empty
    })
  }

  function handleSort(col: SortCol) {
    if (col === sortCol) setSortDir(d => d === 'asc' ? 'desc' : 'asc')
    else { setSortCol(col); setSortDir('asc') }
  }

  // Virtualize the list: rows are non-trivial and the catalog is large, so
  // window-scroll virtualization renders only the visible window while keeping
  // the full-page scroll UX. Rows are variable-height (optional label/languages/
  // description/stats + expand toggle), measured dynamically via measureElement.
  const listRef = useRef<HTMLDivElement>(null)
  const rowVirtualizer = useWindowVirtualizer({
    count: items.length,
    estimateSize: () => 96,
    overscan: 8,
    getItemKey: (i) => { const it = items[i]; return it.kind === 'fed' ? `fed:${it.r.source.id}:${it.r.iri}` : it.o.id },
    scrollMargin: listRef.current?.offsetTop ?? 0,
  })

  // Infinite scroll: fetch the next page once the virtualizer is rendering
  // within a few rows of the end of what's loaded.
  const virtualItems = rowVirtualizer.getVirtualItems()
  const lastVisibleIndex = virtualItems.length ? virtualItems[virtualItems.length - 1].index : 0
  const browseFetchNext = browse.fetchNextPage
  const browseHasNext = browse.hasNextPage
  const browseFetching = browse.isFetchingNextPage
  useEffect(() => {
    if (browseMode) {
      // Page the browsed catalogue(s) as you near the end of the loaded browse rows.
      if (lastVisibleIndex >= browseRows.length - 8 && browseHasNext && !browseFetching) {
        browseFetchNext()
        return
      }
      // Once the remote catalogue is exhausted, the local list (if selected) follows.
      if (showLocalRows && lastVisibleIndex >= items.length - 8 && hasNextPage && !isFetchingNextPage) {
        fetchNextPage()
      }
      return
    }
    // Search/browse-off: federated rows are a fixed prefix; only the local list pages.
    if (showLocal && lastVisibleIndex >= items.length - 8 && hasNextPage && !isFetchingNextPage) {
      fetchNextPage()
    }
  }, [browseMode, browseRows.length, browseHasNext, browseFetching, browseFetchNext,
      showLocalRows, showLocal, lastVisibleIndex, items.length, hasNextPage, isFetchingNextPage, fetchNextPage])

  // Browse-mode display: names of the catalogues being browsed, and any that were
  // unreachable (so an empty result reads as "couldn't reach it", not "no entries").
  const browseLabels = browseStatuses.map(b => b.peer.label)
  const browseUnreachable = browseStatuses
    .filter(b => b.status === 'timeout' || b.status === 'error' || b.status === 'unauthorized')
    .map(b => b.peer.label)
  const listLoading = browseMode ? browse.isLoading : isLoading
  const listFetchingMore = browseMode ? (browse.isFetchingNextPage || (showLocalRows && isFetchingNextPage)) : isFetchingNextPage

  return (
    <div style={{ maxWidth: 1100, margin: '0 auto', padding: isMobile ? '0.75rem 0.75rem' : '2rem 1.5rem' }}>
      <h1 style={{ color: 'var(--text)', fontSize: 20, fontWeight: 700, marginBottom: '1rem' }}>
        Ontologies
      </h1>

      {/* Tab strip — one swipeable row on phones, wrapping on wider screens */}
      <div style={{
        display: 'flex', gap: 0, borderBottom: '1px solid var(--border)',
        marginBottom: '1.25rem',
        flexWrap: isMobile ? 'nowrap' : 'wrap',
        overflowX: isMobile ? 'auto' : undefined,
        WebkitOverflowScrolling: 'touch',
      }}>
        {TAB_VALUES.map(t => {
          const active = tab === t
          return (
            <button
              key={t}
              onClick={() => setTab(t)}
              style={{
                background: 'none', border: 'none', cursor: 'pointer',
                padding: '8px 14px', fontSize: 13,
                color: active ? 'var(--text)' : 'var(--text-dim)',
                fontWeight: active ? 600 : 400,
                borderBottom: '2px solid',
                borderBottomColor: active ? 'var(--accent)' : 'transparent',
                marginBottom: -1,
                flexShrink: 0, whiteSpace: 'nowrap',
              }}
            >
              {TAB_LABELS[t]}
            </button>
          )
        })}
      </div>

      {tab !== 'list' && (
        <Suspense fallback={<p style={{ color: 'var(--text-dim)', fontSize: 'var(--font-size-sm)' }}>Loading…</p>}>
          {tab === 'coverage' && <Coverage />}
          {tab === 'profiles' && <OwlProfile />}
          {tab === 'compare' && <Compare />}
          {tab === 'reuse' && <Reuse />}
          {tab === 'fair' && <Fair />}
          {tab === 'federation' && <FederatedSources onBrowse={browseSource} />}
        </Suspense>
      )}
      {tab === 'list' && <>
      <div style={{
        display: 'flex', alignItems: 'center', gap: 8,
        background: 'var(--bg-secondary)', border: '1px solid var(--border)',
        borderRadius: 'var(--radius)', padding: '8px 12px', marginBottom: '0.75rem',
      }}>
        <span style={{ color: 'var(--text-dim)' }}>⌕</span>
        <input
          type="text"
          value={query}
          onChange={e => setQuery(e.target.value)}
          placeholder="Filter by name, IRI, or description…"
          style={{
            flex: 1, background: 'none', border: 'none',
            color: 'var(--text)', fontSize: 'var(--font-size-base)', outline: 'none',
          }}
        />
        {query && (
          <button
            onClick={() => setQuery('')}
            style={{ color: 'var(--text-dim)', fontSize: 12, padding: '2px 6px' }}
          >
            ✕
          </button>
        )}
      </div>
      <div style={{
        border: '1px solid var(--border)', borderRadius: 'var(--radius)',
        background: 'var(--bg-secondary)', marginBottom: '1.25rem', overflow: 'hidden',
      }}>
      <button
        onClick={() => setAdvancedOpen(v => !v)}
        aria-expanded={advancedOpen}
        style={{
          display: 'flex', alignItems: 'center', gap: 6, width: '100%',
          fontSize: 13, padding: '8px 12px', textAlign: 'left',
          border: 'none', background: 'none', color: 'var(--text)', cursor: 'pointer',
        }}
      >
        <span style={{ color: 'var(--text-dim)', width: 10 }}>{advancedOpen ? '▾' : '▸'}</span>
        <span>Advanced options{activeFilterCount > 0 ? ` · ${activeFilterCount} active` : ''}</span>
      </button>
      {advancedOpen && (
      <div style={{ padding: '10px 14px 4px', borderTop: '1px solid var(--border)' }}>
      {/* Group filter chips */}
      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center', marginBottom: '0.6rem' }}>
        <span style={{ fontSize: 11, color: 'var(--text-dim)', marginRight: 2 }}>Group:</span>
        {GROUPS.map(g => {
          const active = group === g.value
          const c = g.value ? GROUP_COLORS[g.value] : null
          return (
            <button
              key={g.value}
              onClick={() => setGroup(g.value)}
              style={{
                fontSize: 12, padding: '4px 12px', borderRadius: 20,
                border: '1px solid',
                borderColor: active && c ? c.border : active ? 'var(--accent)' : 'var(--border)',
                cursor: 'pointer',
                background: active
                  ? (c ? c.bg : 'var(--accent)')
                  : (c ? c.bg : 'var(--bg-secondary)'),
                color: c ? c.color : (active ? 'var(--on-accent)' : 'var(--text-dim)'),
                // Inactive weight (not opacity) signals state — text opacity
                // would drop the categorical colours below 4.5:1 contrast (#192).
                fontWeight: active ? 700 : 500,
              }}
            >
              {g.label}
            </button>
          )
        })}
      </div>

      {/* Expressivity filter chips — language tiers with the OWL 2 profiles
          nested under OWL. Tiers set `language`; profiles set `profile`; the two
          axes are mutually exclusive in the UI (selecting one clears the other). */}
      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center', marginBottom: '0.6rem' }}>
        <span style={{ fontSize: 11, color: 'var(--text-dim)', marginRight: 2 }}>Expressivity:</span>
        {EXPRESSIVITY_OPTIONS.map(opt => {
          const active =
            opt.kind === 'all' ? (profile === '' && language === '')
            : opt.kind === 'tier' ? language === opt.value
            : profile === opt.value
          const activeColor =
            opt.kind === 'tier' ? TIER_BADGE[opt.value]?.color
            : opt.kind === 'profile' ? PROFILE_BADGE_COLORS[opt.value]?.color
            : 'var(--accent)'
          const onClick = () => {
            if (opt.kind === 'all') { setProfile(''); setLanguage('') }
            else if (opt.kind === 'tier') { setLanguage(opt.value); setProfile('') }
            else { setProfile(opt.value); setLanguage('') }
          }
          const title =
            opt.kind === 'all' ? 'Show all ontologies'
            : opt.kind === 'tier' ? `Show only ${opt.label} vocabularies`
            : `Show only ontologies that conform to OWL 2 ${opt.value.toUpperCase()}`
          return (
            <button
              key={opt.kind === 'all' ? 'all' : opt.value}
              onClick={onClick}
              title={title}
              style={{
                fontSize: 12, padding: '4px 12px', borderRadius: 20,
                border: '1px solid',
                borderColor: active ? (activeColor ?? 'var(--accent)') : 'var(--border)',
                cursor: 'pointer',
                background: active ? (activeColor ?? 'var(--accent)') : 'var(--bg-secondary)',
                color: active ? '#fff' : 'var(--text-dim)',
                fontWeight: active ? 700 : 500,
              }}
            >
              {opt.label}
            </button>
          )
        })}
      </div>

      {/* License filter chips — data-driven from the catalogue's license mix:
          "All" / "No license" plus the most common SPDX licenses. */}
      {licenseFacets.length > 0 && (
      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center', marginBottom: '0.6rem' }}>
        <span style={{ fontSize: 11, color: 'var(--text-dim)', marginRight: 2 }}>License:</span>
        {[{ value: '', label: 'All', count: undefined as number | undefined },
          { value: 'none', label: 'No license', count: noneLicenseCount },
          ...topLicenses.map(f => ({ value: f.license, label: f.label, count: f.count }))].map(chip => {
          const active = license === chip.value
          return (
            <button
              key={chip.value || 'all'}
              onClick={() => setLicense(chip.value)}
              title={chip.value === '' ? 'Show all licenses'
                : chip.value === 'none' ? 'Ontologies with no detected license'
                : `Ontologies licensed ${chip.label}`}
              style={{
                fontSize: 12, padding: '4px 12px', borderRadius: 20, border: '1px solid',
                borderColor: active ? 'var(--accent)' : 'var(--border)', cursor: 'pointer',
                background: active ? 'var(--accent)' : 'var(--bg-secondary)',
                color: active ? 'var(--on-accent)' : 'var(--text-dim)',
                fontWeight: active ? 700 : 500,
              }}
            >
              {chip.label}
              {chip.count !== undefined && (
                // No text opacity: on an inactive chip it dims --text-dim below
                // the 4.5:1 AA minimum (to ~3:1 on white). Lighter weight alone
                // de-emphasises the count and stays AA (#454, same rule as the
                // language chips below).
                <span style={{ marginLeft: 5, fontWeight: 400 }}>{chip.count}</span>
              )}
            </button>
          )
        })}
      </div>
      )}

      {/* Language filter chips — collapsible: the row lists every repository
          language, which is long once a multilingual corpus (e.g. LOV) is loaded.
          Collapsed shows the top N by label count plus any selected language. */}
      {repoLangs.length > 0 && (() => {
        const COLLAPSED = 12
        const shown = langsExpanded
          ? repoLangs
          : repoLangs.filter((l, i) => i < COLLAPSED || langs.has(l.lang))
        const hidden = repoLangs.length - shown.length
        const moreStyle = { fontSize: 11, color: 'var(--text-dim)', padding: '2px 6px', cursor: 'pointer', background: 'none', border: 'none' } as const
        return (
          <div style={{ display: 'flex', gap: 5, flexWrap: 'wrap', alignItems: 'center', marginBottom: '1rem' }}>
            <span style={{ fontSize: 11, color: 'var(--text-dim)', marginRight: 2 }}>Lang:</span>
            {shown.map(({ lang, label_count }) => {
              const active = langs.has(lang)
              return (
                <button
                  key={lang}
                  onClick={() => toggleLang(lang)}
                  title={`${endonym(lang)} — ${label_count.toLocaleString()} labels`}
                  style={{
                    fontSize: 11, padding: '2px 8px', borderRadius: 20, cursor: 'pointer',
                    // Active/inactive is shown via background + weight, not text
                    // opacity: dimming the text dropped it below the 4.5:1 contrast
                    // minimum (#192). od-cyan is AA-compliant on both tint fills.
                    border: `1px solid rgba(10,116,134,${active ? 0.6 : 0.3})`,
                    background: active ? 'rgba(10,116,134,0.16)' : 'rgba(10,116,134,0.07)',
                    color: 'var(--od-cyan)',
                    fontWeight: active ? 700 : 600,
                  }}
                >
                  {lang || '—'}
                  <span style={{ marginLeft: 4, fontWeight: 500 }}>{fmtCount(label_count)}</span>
                </button>
              )
            })}
            {!langsExpanded && hidden > 0 && (
              <button onClick={() => setLangsExpanded(true)} style={moreStyle}>
                +{hidden} more
              </button>
            )}
            {langsExpanded && repoLangs.length > COLLAPSED && (
              <button onClick={() => setLangsExpanded(false)} style={moreStyle}>
                show less
              </button>
            )}
            {langs.size > 0 && (
              <button
                onClick={() => setLangs(new Set())}
                style={{ fontSize: 11, color: 'var(--text-dim)', padding: '2px 6px' }}
              >
                clear
              </button>
            )}
          </div>
        )
      })()}

      {/* Repository filter chips — "All", this instance, then each federated catalogue
          that answered. Default is OntoExplorer (this instance); pick others or All to
          pull in federated catalogues. */}
      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center', marginBottom: '1rem' }}>
        <span style={{ fontSize: 11, color: 'var(--text-dim)', marginRight: 2 }}>Repository:</span>
        {repoOptions.map(s => {
          const active = s.id === 'all' ? showAll : repos.has(s.id)
          return (
            <button
              key={s.id}
              onClick={() => toggleRepo(s.id)}
              title={s.id === 'all' ? 'All repositories' : s.id === 'local' ? 'This catalogue' : `Federated: ${s.label}`}
              style={{
                fontSize: 12, padding: '4px 12px', borderRadius: 20, border: '1px solid',
                borderColor: active ? 'var(--accent)' : 'var(--border)', cursor: 'pointer',
                background: active ? 'var(--accent)' : 'var(--bg-secondary)',
                color: active ? 'var(--on-accent)' : 'var(--text-dim)',
                fontWeight: active ? 700 : 500,
              }}
            >
              {s.label}
            </button>
          )
        })}
        {fedOverview && fedPeers.length === 0 && (
          <span style={{ fontSize: 11, color: 'var(--text-dim)' }}>— no federated catalogues configured</span>
        )}
      </div>
      </div>
      )}
      </div>

      {/* Sort bar */}
      <div style={{ display: 'flex', alignItems: 'center', gap: '0.25rem', marginBottom: '1rem' }}>
        <span style={{ fontSize: 'var(--font-size-sm)', color: 'var(--text-dim)', marginRight: '0.25rem' }}>Sort:</span>
        {(['name', 'date'] as SortCol[]).map(col => {
          const active = sortCol === col
          const arrow = active ? (sortDir === 'asc' ? ' ↑' : ' ↓') : ''
          const label = col === 'date' ? 'Last modified' : 'Name'
          return (
            <button
              key={col}
              onClick={() => handleSort(col)}
              style={{
                fontSize: 'var(--font-size-sm)',
                padding: '2px 8px', borderRadius: 4,
                border: '1px solid',
                borderColor: active ? 'var(--accent)' : 'var(--border)',
                color: active ? 'var(--accent)' : 'var(--text-dim)',
                background: 'transparent',
                cursor: 'pointer',
                fontWeight: active ? 600 : 400,
              }}
            >
              {label}{arrow}
            </button>
          )
        })}
      </div>

      {listLoading && items.length === 0 ? (
        <p style={{ color: 'var(--text-dim)', fontSize: 'var(--font-size-sm)' }}>
          {browseMode ? `Loading ${browseLabels.join(', ') || 'catalogue'}…` : 'Loading…'}
        </p>
      ) : items.length === 0 ? (
        <p style={{ color: 'var(--text-dim)', fontSize: 'var(--font-size-sm)' }}>
          {browseMode
            ? (browseUnreachable.length > 0
                ? `Couldn't reach ${browseUnreachable.join(', ')} right now.`
                : `No entries in ${browseLabels.join(', ') || 'this catalogue'}.`)
            : (query || group || profile || reuses || repoFilterActive) ? 'No ontologies match your filter.' : 'No ontologies loaded yet.'}
        </p>
      ) : (
        <>
          <p style={{ color: 'var(--text-dim)', fontSize: 11, margin: '0 0 0.5rem' }}>
            {browseMode ? (
              <>
                {`${browseRows.length}${browseTotal > browseRows.length ? ` of ${browseTotal.toLocaleString()}` : ''} from ${browseLabels.join(', ')}`}
                {showLocalRows && ` · ${(total ?? ontologies.length).toLocaleString()} local`}
                {browseUnreachable.length > 0 && ` · ${browseUnreachable.join(', ')} unreachable`}
              </>
            ) : (
              <>
                {showLocal && `${(total ?? ontologies.length)} ontolog${(total ?? ontologies.length) === 1 ? 'y' : 'ies'}`}
                {fedPrefixRows.length > 0 && `${showLocal ? ' · ' : ''}${fedPrefixRows.length} from other catalogue${fedPrefixRows.length === 1 ? '' : 's'}`}
                {showLocal && (query || group || profile || reuses || langs.size > 0 || repoFilterActive) && ' matching filter'}
              </>
            )}
          </p>
          <div ref={listRef} style={{ position: 'relative', height: rowVirtualizer.getTotalSize(), width: '100%' }}>
            {virtualItems.map(vi => {
              const it = items[vi.index]
              return (
                <div
                  key={vi.key}
                  data-index={vi.index}
                  ref={rowVirtualizer.measureElement}
                  style={{
                    position: 'absolute', top: 0, left: 0, width: '100%',
                    transform: `translateY(${vi.start - rowVirtualizer.options.scrollMargin}px)`,
                  }}
                >
                  {it.kind === 'fed'
                    ? <FederatedRow r={it.r} />
                    : <OntologyRow o={it.o} profileEntry={profileByOntologyId.get(it.o.id)} showSource={showSourceChips} />}
                </div>
              )
            })}
          </div>
          {listFetchingMore && (
            <p style={{ color: 'var(--text-dim)', fontSize: 'var(--font-size-sm)', textAlign: 'center', padding: '0.75rem' }}>
              Loading more…
            </p>
          )}
        </>
      )}

      </>}
    </div>
  )
}
