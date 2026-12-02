import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api, type CatalogueOverview, type FederationPeerInput, type PeerHealth } from '../lib/api'
import { useAuth } from '../hooks/useAuth'

/**
 * The "Sources" tab of /ontologies: a directory of the federation — the local
 * catalogue plus every configured federated peer, each with a live (cached)
 * health probe and artefact count, from GET /federation/catalogues.
 *
 * `onBrowse(id)` switches to the List tab with the Repository filter preset to
 * that catalogue ('local' for this instance, else the peer id).
 */

const OK = 'var(--od-green, #1a8f54)'
const WARN = 'var(--od-amber, #b7791f)'
const ERR = 'var(--od-red, #c0392b)'
const SLOW_MS = 250

function health(c: CatalogueOverview): { dot: string; text: string } {
  if (!c.enabled) return { dot: 'var(--text-dim)', text: 'Disabled · not probed' }
  if (c.status === 'pending') return { dot: 'var(--text-dim)', text: 'Checking…' }
  const took = c.took_ms ? ` · ${c.took_ms.toLocaleString()} ms` : ''
  const seen = c.checked_at ? ` · checked ${ago(c.checked_at)}` : ''
  switch (c.status) {
    case 'ok':
    case 'empty':
      return c.took_ms >= SLOW_MS
        ? { dot: WARN, text: `Live (slow)${took}${seen}` }
        : { dot: OK, text: `Live${took}${seen}` }
    case 'unauthorized':
      return { dot: WARN, text: `Authentication required${seen}` }
    case 'timeout':
      return { dot: ERR, text: `Timed out${took}` }
    default:
      return { dot: ERR, text: `Unreachable${seen}` }
  }
}

function ago(iso: string): string {
  const t = Date.parse(iso)
  if (Number.isNaN(t)) return 'just now'
  const s = Math.max(0, Math.round((Date.now() - t) / 1000))
  if (s < 60) return 'just now'
  const m = Math.round(s / 60)
  if (m < 60) return `${m} min ago`
  const h = Math.round(m / 60)
  if (h < 24) return `${h} h ago`
  return `${Math.round(h / 24)} d ago`
}

function initials(label: string): string {
  const parts = label.split(/[\s·–-]+/).filter(Boolean)
  const letters = parts.slice(0, 2).map(p => p[0]).join('')
  return (letters || label.slice(0, 2)).toUpperCase()
}

function fmt(n: number | null): string {
  return n == null ? '—' : n.toLocaleString()
}

function httpOnly(url: string | null): string | null {
  return url && /^https?:\/\//i.test(url) ? url : null
}

/**
 * A URL that opens the catalogue's own browse page.
 *
 * `ui_url` is a per-artefact template (e.g. `https://host/ontologies/{acronym}`),
 * so linking to it verbatim lands on a broken `…/{acronym}` URL. Drop the path
 * segment that carries the placeholder to get the catalogue page itself
 * (`https://host/ontologies`). `base_url` can be a different host (AgroPortal's
 * MOD-API is data.agroportal.eu while its UI is agroportal.lirmm.fr), so prefer
 * the de-templated ui_url and only fall back to base_url when there's no ui_url.
 */
function browseUrl(ui_url: string | null, base_url: string | null): string | null {
  if (ui_url && /^https?:\/\//i.test(ui_url)) {
    const brace = ui_url.indexOf('{')
    if (brace < 0) return ui_url
    const cut = ui_url.lastIndexOf('/', brace)
    // Keep everything before the placeholder segment, but never slice into the
    // scheme's "https://" (its slashes sit around index 6–8).
    return cut > 8 ? ui_url.slice(0, cut) : ui_url.slice(0, brace)
  }
  return httpOnly(base_url)
}

const chip = (extra?: React.CSSProperties): React.CSSProperties => ({
  fontSize: 10.5, padding: '1.5px 7px', borderRadius: 20, whiteSpace: 'nowrap',
  border: '1px solid var(--border)', color: 'var(--text-dim)', background: 'var(--bg-secondary)',
  ...extra,
})

const btn = (primary?: boolean): React.CSSProperties => ({
  fontSize: 12.5, padding: '6px 12px', borderRadius: 7, cursor: 'pointer',
  border: '1px solid var(--border)', textDecoration: 'none',
  display: 'inline-flex', alignItems: 'center', gap: 5,
  background: primary ? 'var(--accent)' : 'var(--bg-secondary)',
  color: primary ? 'var(--on-accent)' : 'var(--text)',
  borderColor: primary ? 'var(--accent)' : 'var(--border)',
  fontWeight: primary ? 600 : 400,
})

interface AdminControls {
  busy: boolean
  onToggle: () => void
  onRemove: () => void
  onEdit: () => void
}

function Card({ c, onBrowse, onOpenInApp, admin }: { c: CatalogueOverview; onBrowse: (id: string) => void; onOpenInApp?: (c: CatalogueOverview) => void; admin?: AdminControls }) {
  const isLocal = c.kind === 'local'
  const h = health(c)
  const open = browseUrl(c.ui_url, c.base_url)
  return (
    <div style={{
      background: isLocal ? 'var(--bg-secondary)' : 'var(--bg)',
      border: '1px solid var(--border)',
      borderColor: isLocal ? 'var(--accent)' : 'var(--border)',
      borderRadius: 'var(--radius)', padding: '16px 16px 14px',
      display: 'flex', flexDirection: 'column', minWidth: 0,
      opacity: c.enabled ? 1 : 0.62,
    }}>
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10, marginBottom: 10 }}>
        <div style={{
          width: 38, height: 38, borderRadius: 9, flexShrink: 0, display: 'grid',
          placeItems: 'center', fontWeight: 800, fontSize: 14,
          background: isLocal ? 'var(--accent)' : 'var(--bg-secondary)',
          color: isLocal ? 'var(--on-accent)' : 'var(--od-cyan, var(--accent))',
          border: isLocal ? 'none' : '1px solid var(--border)',
        }}>{initials(c.label)}</div>
        <div style={{ minWidth: 0 }}>
          <h3 style={{ fontSize: 15, margin: '0 0 3px', letterSpacing: '-0.01em' }}>{c.label}</h3>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 5 }}>
            {isLocal
              ? <span style={chip({ color: 'var(--accent)', borderColor: 'var(--accent)', fontWeight: 600 })}>This catalogue</span>
              : <>
                  {c.type_label && <span style={chip({ color: 'var(--od-cyan, var(--accent))', borderColor: 'var(--od-cyan, var(--accent))' })}>{c.type_label}</span>}
                  <span style={chip()}>{c.managed_by === 'config' ? 'config' : 'added at runtime'}</span>
                  {c.status === 'unauthorized' && <span style={chip()}>🔑 authenticated</span>}
                </>}
          </div>
        </div>
      </div>

      <div style={{ fontSize: 27, fontWeight: 700, letterSpacing: '-0.02em', fontVariantNumeric: 'tabular-nums', margin: '2px 0 1px', color: c.total == null ? 'var(--text-dim)' : 'var(--text)' }}>
        {fmt(c.total)}<span style={{ fontSize: 12, fontWeight: 500, color: 'var(--text-dim)', marginLeft: 4 }}>ontologies</span>
      </div>

      {!isLocal && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 7, fontSize: 12, color: 'var(--text-dim)', margin: '9px 0 12px' }}>
          <span style={{ width: 8, height: 8, borderRadius: '50%', flexShrink: 0, background: h.dot }} />
          {h.text}
        </div>
      )}
      {isLocal && <div style={{ fontSize: 12.5, color: 'var(--text-dim)', margin: '7px 0 12px', flex: 1 }}>The catalogue you’re browsing — indexed, reasoned, embedded and FAIR-assessed here.</div>}

      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginTop: 'auto' }}>
        <button style={btn(true)} onClick={() => (isLocal ? onBrowse(c.id) : onOpenInApp?.(c))}>
          {isLocal ? 'Browse all' : 'Browse →'}
        </button>
        {!isLocal && open && (
          <a style={btn()} href={open} target="_blank" rel="noopener noreferrer" title={`Open ${c.label} on its own site`}>Open ↗</a>
        )}
      </div>

      {admin && !isLocal && (
        <div style={{ display: 'flex', gap: 7, flexWrap: 'wrap', alignItems: 'center', marginTop: 12, paddingTop: 11, borderTop: '1px dashed var(--border)' }}>
          <span style={{ fontSize: 10.5, color: 'var(--text-dim)', marginRight: 2 }}>{c.managed_by === 'config' ? 'Config peer:' : 'DB peer:'}</span>
          <button style={{ ...btn(!c.enabled), fontSize: 11.5, padding: '4px 9px' }} disabled={admin.busy} onClick={admin.onToggle}>
            {c.enabled ? 'Disable' : 'Enable'}
          </button>
          {c.managed_by === 'db' && <>
            <button style={{ ...btn(), fontSize: 11.5, padding: '4px 9px' }} disabled={admin.busy} onClick={admin.onEdit}>Edit</button>
            <button style={{ ...btn(), fontSize: 11.5, padding: '4px 9px', color: 'var(--od-red, #c0392b)' }} disabled={admin.busy} onClick={admin.onRemove}>Remove</button>
          </>}
          {c.managed_by === 'config' && <span style={{ fontSize: 10.5, color: 'var(--text-dim)' }}>edit/remove in FEDERATION_PEERS_JSON</span>}
        </div>
      )}
    </div>
  )
}

const inputStyle: React.CSSProperties = {
  fontSize: 12.5, padding: '6px 9px', borderRadius: 6, border: '1px solid var(--border)',
  background: 'var(--bg-secondary)', color: 'var(--text)', width: '100%',
}

function AddPeerForm({ busy, initial, isEdit, onCancel, onSubmit }: {
  busy: boolean; initial?: Record<string, string>; isEdit?: boolean
  onCancel: () => void; onSubmit: (b: FederationPeerInput) => void
}) {
  const [f, setF] = useState<Record<string, string>>({
    peer_id: '', label: '', base_url: '', mod_path: '/mod', adapter: 'mod', ui_url: '',
    auth_kind: '', auth_secret_ref: '', auth_name: '', ...initial,
  })
  const set = (k: string) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setF({ ...f, [k]: e.target.value })
  const field = (label: string, node: React.ReactNode, hint?: string) => (
    <label style={{ display: 'flex', flexDirection: 'column', gap: 3, minWidth: 0 }}>
      <span style={{ fontSize: 11, color: 'var(--text-dim)' }}>{label}</span>
      {node}
      {hint && <span style={{ fontSize: 10.5, color: 'var(--text-dim)' }}>{hint}</span>}
    </label>
  )
  const submit = () => {
    const body: FederationPeerInput = {
      peer_id: f.peer_id.trim(), label: f.label.trim(), base_url: f.base_url.trim(),
      mod_path: f.mod_path || '/mod', adapter: f.adapter || 'mod',
      ui_url: f.ui_url.trim() || null,
    }
    if (f.auth_kind) {
      body.auth_kind = f.auth_kind
      body.auth_secret_ref = f.auth_secret_ref.trim() || null
      if (f.auth_kind === 'apikey_param') body.auth_name = f.auth_name.trim() || null
    }
    onSubmit(body)
  }
  const ready = f.peer_id.trim() && f.label.trim() && f.base_url.trim()
  return (
    <div style={{ border: '1px solid var(--accent)', borderRadius: 'var(--radius)', background: 'var(--bg-secondary)', padding: 16, marginBottom: 14 }}>
      <h4 style={{ margin: '0 0 12px', fontSize: 14 }}>{isEdit ? 'Edit federated peer' : 'Add federated peer'}</h4>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: 11 }}>
        {field('Label', <input style={inputStyle} value={f.label} onChange={set('label')} placeholder="Industry Ontology Library" />)}
        {field('Peer id (slug)', <input style={{ ...inputStyle, opacity: isEdit ? 0.6 : 1 }} value={f.peer_id} onChange={set('peer_id')} disabled={isEdit} placeholder="iof-library" />, isEdit ? 'the id cannot be changed' : undefined)}
        {field('Base URL', <input style={inputStyle} value={f.base_url} onChange={set('base_url')} placeholder="https://ontologies.example.org" />, 'https only · validated against the SSRF guard')}
        {field('MOD-API path', <input style={inputStyle} value={f.mod_path} onChange={set('mod_path')} />)}
        {field('Adapter', (
          <select style={inputStyle} value={f.adapter} onChange={set('adapter')}>
            <option value="mod">mod (OntoExplorer)</option>
            <option value="dcat2">dcat2 (AgroPortal-style)</option>
          </select>
        ))}
        {field('UI URL template (optional)', <input style={inputStyle} value={f.ui_url} onChange={set('ui_url')} placeholder="https://…/ontologies/{acronym}" />)}
        {field('Auth (optional)', (
          <select style={inputStyle} value={f.auth_kind} onChange={set('auth_kind')}>
            <option value="">none</option>
            <option value="apikey_header">apikey header</option>
            <option value="apikey_param">apikey query-param</option>
          </select>
        ))}
        {f.auth_kind && field('Secret env-var name', <input style={inputStyle} value={f.auth_secret_ref} onChange={set('auth_secret_ref')} placeholder="IOF_API_KEY" />, 'names an env var (Vault→VSO) — the token never touches the DB')}
        {f.auth_kind === 'apikey_param' && field('Query-param name', <input style={inputStyle} value={f.auth_name} onChange={set('auth_name')} placeholder="apikey" />)}
      </div>
      <div style={{ display: 'flex', gap: 8, marginTop: 13 }}>
        <button style={btn(true)} disabled={busy || !ready} onClick={submit}>{busy ? 'Saving…' : isEdit ? 'Save changes' : 'Add peer'}</button>
        <button style={btn()} disabled={busy} onClick={onCancel}>Cancel</button>
      </div>
    </div>
  )
}

const BROWSE_PAGE_SIZE = 25

function BrowsePeer({ peer, onBack }: { peer: { id: string; label: string }; onBack: () => void }) {
  const [page, setPage] = useState(1)
  const [q, setQ] = useState('')
  const [debouncedQ, setDebouncedQ] = useState('')
  // debounce the search box; reset to page 1 whenever the settled query changes
  useDebouncedReset(q, (v) => { setDebouncedQ(v); setPage(1) })

  const { data, isLoading, isError, isFetching } = useQuery({
    queryKey: ['peer-browse', peer.id, page, debouncedQ],
    queryFn: () => api.federation.browsePeer(peer.id, { page, pageSize: BROWSE_PAGE_SIZE, q: debouncedQ || undefined }),
    staleTime: 60_000,
  })

  const total = data?.total ?? null
  const results = data?.results ?? []
  const lastPage = total != null ? Math.max(1, Math.ceil(total / BROWSE_PAGE_SIZE)) : null
  const hasNext = lastPage != null ? page < lastPage : results.length === BROWSE_PAGE_SIZE

  return (
    <div>
      <button onClick={onBack} style={{ ...btn(), fontSize: 12.5, marginBottom: 14 }}>← All sources</button>
      <div style={{ display: 'flex', alignItems: 'baseline', gap: 10, flexWrap: 'wrap', marginBottom: 10 }}>
        <h2 style={{ fontSize: 18, margin: 0 }}>{peer.label}</h2>
        {total != null && <span style={{ fontSize: 12.5, color: 'var(--text-dim)' }}>{total.toLocaleString()} ontologies</span>}
      </div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, background: 'var(--bg-secondary)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '8px 12px', marginBottom: 14 }}>
        <span style={{ color: 'var(--text-dim)' }}>⌕</span>
        <input value={q} onChange={e => setQ(e.target.value)} placeholder={`Filter ${peer.label}…`}
          style={{ flex: 1, background: 'none', border: 'none', color: 'var(--text)', fontSize: 'var(--font-size-base)', outline: 'none' }} />
        {q && <button onClick={() => setQ('')} style={{ color: 'var(--text-dim)', fontSize: 12, padding: '2px 6px' }}>✕</button>}
      </div>

      {isLoading && <p style={{ color: 'var(--text-dim)', fontSize: 'var(--font-size-sm)' }}>Loading…</p>}
      {isError && <p style={{ color: 'var(--od-red, #c0392b)', fontSize: 'var(--font-size-sm)' }}>Could not reach {peer.label}.</p>}
      {!isLoading && !isError && results.length === 0 && (
        <p style={{ color: 'var(--text-dim)', fontSize: 'var(--font-size-sm)' }}>No ontologies{debouncedQ ? ` matching “${debouncedQ}”` : ''}.</p>
      )}

      <div style={{ display: 'flex', flexDirection: 'column', gap: 10, opacity: isFetching ? 0.6 : 1 }}>
        {results.map(r => (
          <div key={r.iri} style={{ border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '12px 14px', background: 'var(--bg)' }}>
            <div style={{ display: 'flex', alignItems: 'baseline', gap: 8, flexWrap: 'wrap' }}>
              {r.source_landing_url
                ? <a href={r.source_landing_url} target="_blank" rel="noopener noreferrer" style={{ fontSize: 14.5, fontWeight: 600, color: 'var(--accent)', textDecoration: 'none' }}>{r.title || r.acronym || r.iri}</a>
                : <span style={{ fontSize: 14.5, fontWeight: 600 }}>{r.title || r.acronym || r.iri}</span>}
              {r.acronym && <span style={chip({ color: 'var(--od-cyan, var(--accent))', borderColor: 'var(--od-cyan, var(--accent))' })}>{r.acronym}</span>}
            </div>
            {r.description && <p style={{ fontSize: 12.5, color: 'var(--text-dim)', margin: '4px 0 0', display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflow: 'hidden' }}>{r.description}</p>}
          </div>
        ))}
      </div>

      {(page > 1 || hasNext) && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginTop: 16 }}>
          <button style={{ ...btn(), fontSize: 12.5 }} disabled={page <= 1 || isFetching} onClick={() => setPage(p => Math.max(1, p - 1))}>← Prev</button>
          <span style={{ fontSize: 12.5, color: 'var(--text-dim)' }}>Page {page}{lastPage != null ? ` of ${lastPage}` : ''}</span>
          <button style={{ ...btn(), fontSize: 12.5 }} disabled={!hasNext || isFetching} onClick={() => setPage(p => p + 1)}>Next →</button>
        </div>
      )}
    </div>
  )
}

// Debounce a value and run an effect when the settled value changes.
function useDebouncedReset(value: string, onSettled: (v: string) => void) {
  const ref = useRef(onSettled)
  ref.current = onSettled
  useEffect(() => {
    const t = setTimeout(() => ref.current(value.trim()), 300)
    return () => clearTimeout(t)
  }, [value])
}

export default function FederatedSources({ onBrowse }: { onBrowse: (id: string) => void }) {
  const { user } = useAuth()
  const isAdmin = !!user?.is_admin
  const qc = useQueryClient()
  const [busyId, setBusyId] = useState<string | null>(null)
  const [adding, setAdding] = useState(false)
  const [editInit, setEditInit] = useState<Record<string, string> | null>(null)
  const [browsing, setBrowsing] = useState<{ id: string; label: string } | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const { data, isLoading, isError } = useQuery({
    queryKey: ['federation-catalogues'],
    queryFn: () => api.federation.catalogues(),
    staleTime: 60_000,
  })

  const refresh = () => qc.invalidateQueries({ queryKey: ['federation-catalogues'] })
  async function run<T>(id: string, fn: () => Promise<T>) {
    setBusyId(id); setErr(null)
    try { await fn(); await refresh() }
    catch (e) { setErr(e instanceof Error ? e.message : 'Request failed') }
    finally { setBusyId(null) }
  }
  const toggle = (c: CatalogueOverview) => run(c.id, () => api.federation.updatePeer(c.id, { enabled: !c.enabled }))
  const remove = (c: CatalogueOverview) => {
    if (typeof window !== 'undefined' && !window.confirm(`Remove federated peer "${c.label}"?`)) return
    run(c.id, () => api.federation.deletePeer(c.id))
  }
  // Edit a DB peer: fetch its full record (incl. mod_path/timeout/auth the overview
  // card omits) to prefill the form, then PATCH on save.
  async function startEdit(c: CatalogueOverview) {
    setErr(null); setAdding(false)
    try {
      const { peers } = await api.federation.listPeers()
      const p = peers.find(x => x.peer_id === c.id)
      if (!p) { setErr('Peer not found'); return }
      setEditInit({
        peer_id: p.peer_id, label: p.label, base_url: p.base_url,
        mod_path: p.mod_path ?? '/mod', adapter: p.adapter ?? 'mod', ui_url: p.ui_url ?? '',
        auth_kind: p.auth_kind ?? '', auth_secret_ref: p.auth_secret_ref ?? '', auth_name: p.auth_name ?? '',
      })
    } catch (e) { setErr(e instanceof Error ? e.message : 'Could not load peer') }
  }
  const submitForm = (body: FederationPeerInput) => {
    if (editInit) {
      const id = editInit.peer_id
      run(id, async () => {
        const { peer_id: _drop, ...patch } = body  // peer_id is immutable
        void _drop
        await api.federation.updatePeer(id, patch)
        setEditInit(null)
      })
    } else {
      run('__new__', async () => { await api.federation.createPeer(body); setAdding(false) })
    }
  }

  // The overview renders instantly with uncached peers as "pending"; fetch each
  // pending peer's health independently (parallel), so a slow peer (e.g. AgroPortal)
  // fills in its own card without blocking the rest. `inFlight` dedupes.
  const [health, setHealth] = useState<Record<string, PeerHealth>>({})
  const inFlight = useRef<Set<string>>(new Set())
  useEffect(() => {
    for (const c of data?.catalogues ?? []) {
      if (c.kind === 'federated' && c.status === 'pending' && !inFlight.current.has(c.id)) {
        inFlight.current.add(c.id)
        api.federation.peerHealth(c.id)
          .then(hd => setHealth(prev => ({ ...prev, [c.id]: hd })))
          .catch(() => setHealth(prev => ({ ...prev, [c.id]: { id: c.id, status: 'error', took_ms: 0, total: null, checked_at: null } })))
      }
    }
  }, [data])

  if (browsing) return <BrowsePeer peer={browsing} onBack={() => setBrowsing(null)} />
  if (isLoading) return <p style={{ color: 'var(--text-dim)', fontSize: 'var(--font-size-sm)' }}>Loading sources…</p>
  if (isError || !data) return <p style={{ color: 'var(--text-dim)', fontSize: 'var(--font-size-sm)' }}>Could not load the catalogues overview.</p>

  const applyHealth = (c: CatalogueOverview): CatalogueOverview => {
    if (c.status !== 'pending') return c
    const hd = health[c.id]
    return hd ? { ...c, status: hd.status, total: hd.total, took_ms: hd.took_ms, checked_at: hd.checked_at } : c
  }
  const local = data.catalogues.filter(c => c.kind === 'local')
  const peers = data.catalogues.filter(c => c.kind === 'federated').map(applyHealth)

  // Aggregate is computed from the (health-merged) cards so it updates as each peer
  // resolves, instead of being frozen at the cache-only overview response.
  const localTotal = local[0]?.total ?? 0
  const enabledPeers = peers.filter(c => c.enabled)
  const respondingCount = enabledPeers.filter(c => c.status === 'ok' || c.status === 'empty').length
  const reachableTotal = localTotal + enabledPeers.reduce(
    (s, c) => s + ((c.status === 'ok' || c.status === 'empty') && c.total ? c.total : 0), 0)
  const peersTotal = enabledPeers.length
  const anyPending = enabledPeers.some(c => c.status === 'pending')

  const stat = (num: string, lbl: string) => (
    <div style={{ display: 'flex', flexDirection: 'column' }}>
      <span style={{ fontSize: 24, fontWeight: 700, letterSpacing: '-0.02em', fontVariantNumeric: 'tabular-nums' }}>{num}</span>
      <span style={{ fontSize: 11, color: 'var(--text-dim)', textTransform: 'uppercase', letterSpacing: '0.04em' }}>{lbl}</span>
    </div>
  )

  const allResponding = peersTotal > 0 && respondingCount === peersTotal

  return (
    <div>
      {/* aggregate strip */}
      <div style={{
        display: 'flex', flexWrap: 'wrap', gap: '16px 32px', alignItems: 'baseline',
        padding: '14px 18px', background: 'var(--bg-secondary)', border: '1px solid var(--border)',
        borderRadius: 'var(--radius)', marginBottom: 22,
      }}>
        {stat(data.catalogues.length.toLocaleString(), 'Catalogues')}
        {stat(peersTotal.toLocaleString(), 'Federated peers')}
        {stat(`${reachableTotal.toLocaleString()}${anyPending ? '+' : ''}`, 'Ontologies reachable')}
        {peersTotal > 0 && (
          <div style={{ marginLeft: 'auto', fontSize: 12, color: 'var(--text-dim)', display: 'flex', alignItems: 'center', gap: 6 }}>
            <span style={{ width: 8, height: 8, borderRadius: '50%', background: anyPending ? 'var(--text-dim)' : allResponding ? OK : WARN }} />
            {anyPending ? `checking ${peersTotal - respondingCount} of ${peersTotal}…` : `${respondingCount} of ${peersTotal} peers responding`}
          </div>
        )}
      </div>

      <div style={{ fontSize: 11, textTransform: 'uppercase', letterSpacing: '0.05em', color: 'var(--text-dim)', fontWeight: 600, margin: '2px 0 10px' }}>This instance</div>
      <div style={gridStyle}>
        {local.map(c => <Card key={c.id} c={c} onBrowse={onBrowse} />)}
      </div>

      {data.federation_enabled && (peers.length > 0 || isAdmin) && <>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', margin: '24px 0 10px' }}>
          <span style={{ fontSize: 11, textTransform: 'uppercase', letterSpacing: '0.05em', color: 'var(--text-dim)', fontWeight: 600 }}>Federated catalogues</span>
          {isAdmin && !adding && !editInit && (
            <button style={{ ...btn(), fontSize: 12.5, color: 'var(--accent)', borderColor: 'var(--accent)' }} onClick={() => { setErr(null); setEditInit(null); setAdding(true) }}>+ Add peer</button>
          )}
        </div>
        {err && <div style={{ fontSize: 12.5, color: 'var(--od-red, #c0392b)', marginBottom: 10 }}>{err}</div>}
        {isAdmin && adding && <AddPeerForm busy={busyId === '__new__'} onCancel={() => setAdding(false)} onSubmit={submitForm} />}
        {isAdmin && editInit && <AddPeerForm busy={busyId === editInit.peer_id} initial={editInit} isEdit onCancel={() => setEditInit(null)} onSubmit={submitForm} />}
        {peers.length > 0 && (
          <div style={gridStyle}>
            {peers.map(c => (
              <Card key={c.id} c={c} onBrowse={onBrowse} onOpenInApp={() => setBrowsing({ id: c.id, label: c.label })}
                admin={isAdmin ? { busy: busyId === c.id, onToggle: () => toggle(c), onRemove: () => remove(c), onEdit: () => startEdit(c) } : undefined} />
            ))}
          </div>
        )}
      </>}

      {!data.federation_enabled && (
        <p style={{ color: 'var(--text-dim)', fontSize: 'var(--font-size-sm)', marginTop: 20 }}>
          Federation is disabled on this instance — no remote catalogues are queried.
        </p>
      )}
    </div>
  )
}

const gridStyle: React.CSSProperties = {
  display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(280px, 1fr))', gap: 14,
}
