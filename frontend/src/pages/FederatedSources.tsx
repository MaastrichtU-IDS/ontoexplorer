import { useQuery } from '@tanstack/react-query'
import { api, type CatalogueOverview } from '../lib/api'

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

function Card({ c, onBrowse }: { c: CatalogueOverview; onBrowse: (id: string) => void }) {
  const isLocal = c.kind === 'local'
  const h = health(c)
  const open = httpOnly(c.ui_url) ?? httpOnly(c.base_url)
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
        <button style={btn(true)} onClick={() => onBrowse(c.id)}>
          {isLocal ? 'Browse all' : 'Search this source →'}
        </button>
        {!isLocal && open && (
          <a style={btn()} href={open} target="_blank" rel="noopener noreferrer">Open ↗</a>
        )}
      </div>
    </div>
  )
}

export default function FederatedSources({ onBrowse }: { onBrowse: (id: string) => void }) {
  const { data, isLoading, isError } = useQuery({
    queryKey: ['federation-catalogues'],
    queryFn: () => api.federation.catalogues(),
    staleTime: 60_000,
  })

  if (isLoading) return <p style={{ color: 'var(--text-dim)', fontSize: 'var(--font-size-sm)' }}>Probing catalogues…</p>
  if (isError || !data) return <p style={{ color: 'var(--text-dim)', fontSize: 'var(--font-size-sm)' }}>Could not load the catalogues overview.</p>

  const local = data.catalogues.filter(c => c.kind === 'local')
  const peers = data.catalogues.filter(c => c.kind === 'federated')

  const stat = (num: string, lbl: string) => (
    <div style={{ display: 'flex', flexDirection: 'column' }}>
      <span style={{ fontSize: 24, fontWeight: 700, letterSpacing: '-0.02em', fontVariantNumeric: 'tabular-nums' }}>{num}</span>
      <span style={{ fontSize: 11, color: 'var(--text-dim)', textTransform: 'uppercase', letterSpacing: '0.04em' }}>{lbl}</span>
    </div>
  )

  const allResponding = data.peers_total > 0 && data.peers_responding === data.peers_total

  return (
    <div>
      {/* aggregate strip */}
      <div style={{
        display: 'flex', flexWrap: 'wrap', gap: '16px 32px', alignItems: 'baseline',
        padding: '14px 18px', background: 'var(--bg-secondary)', border: '1px solid var(--border)',
        borderRadius: 'var(--radius)', marginBottom: 22,
      }}>
        {stat(data.catalogues.length.toLocaleString(), 'Catalogues')}
        {stat(data.peers_total.toLocaleString(), 'Federated peers')}
        {stat(data.reachable_total.toLocaleString(), 'Ontologies reachable')}
        {data.peers_total > 0 && (
          <div style={{ marginLeft: 'auto', fontSize: 12, color: 'var(--text-dim)', display: 'flex', alignItems: 'center', gap: 6 }}>
            <span style={{ width: 8, height: 8, borderRadius: '50%', background: allResponding ? OK : WARN }} />
            {data.peers_responding} of {data.peers_total} peers responding
          </div>
        )}
      </div>

      <div style={{ fontSize: 11, textTransform: 'uppercase', letterSpacing: '0.05em', color: 'var(--text-dim)', fontWeight: 600, margin: '2px 0 10px' }}>This instance</div>
      <div style={gridStyle}>
        {local.map(c => <Card key={c.id} c={c} onBrowse={onBrowse} />)}
      </div>

      {data.federation_enabled && peers.length > 0 && <>
        <div style={{ fontSize: 11, textTransform: 'uppercase', letterSpacing: '0.05em', color: 'var(--text-dim)', fontWeight: 600, margin: '24px 0 10px' }}>Federated catalogues</div>
        <div style={gridStyle}>
          {peers.map(c => <Card key={c.id} c={c} onBrowse={onBrowse} />)}
        </div>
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
