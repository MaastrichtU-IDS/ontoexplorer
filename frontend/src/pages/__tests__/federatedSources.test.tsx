import { render, screen, fireEvent } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import FederatedSources from '../FederatedSources'
import { api, type CataloguesOverview } from '../../lib/api'

const h = vi.hoisted(() => ({ user: null as { is_admin?: boolean } | null }))
vi.mock('../../hooks/useAuth', () => ({
  useAuth: () => ({ user: h.user, isAuthenticated: !!h.user, isLoading: false }),
}))

function overview(over: Partial<CataloguesOverview> = {}): CataloguesOverview {
  return {
    catalogues: [
      { id: 'local', label: 'OntoExplorer', kind: 'local', managed_by: 'config', adapter: null,
        type_label: 'This instance', base_url: null, ui_url: null, enabled: true,
        status: 'local', took_ms: 0, total: 1913, checked_at: new Date().toISOString() },
      { id: 'github-catalogue', label: 'OntoExplorer GitHub Catalogue', kind: 'federated',
        managed_by: 'config', adapter: 'mod', type_label: 'MOD-API',
        base_url: 'https://gh.example.org', ui_url: 'https://gh.example.org/ontologies/{acronym}',
        enabled: true, status: 'ok', took_ms: 48, total: 137, checked_at: new Date().toISOString() },
      { id: 'agroportal', label: 'AgroPortal', kind: 'federated', managed_by: 'config',
        adapter: 'dcat2', type_label: 'MOD-API · DCAT2', base_url: 'https://data.agroportal.eu',
        ui_url: null, enabled: true, status: 'unauthorized', took_ms: 300, total: null,
        checked_at: new Date().toISOString() },
    ],
    peers_total: 2, peers_responding: 1, reachable_total: 2050, federation_enabled: true,
    ...over,
  }
}

function renderTab(onBrowse = vi.fn()) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={qc}>
      <FederatedSources onBrowse={onBrowse} />
    </QueryClientProvider>,
  )
  return onBrowse
}

afterEach(() => { vi.restoreAllMocks(); h.user = null })

function withDbPeer(): CataloguesOverview {
  const o = overview()
  o.catalogues.push({
    id: 'iof', label: 'Industry Ontology Library', kind: 'federated', managed_by: 'db',
    adapter: 'mod', type_label: 'MOD-API', base_url: 'https://iof.example.org', ui_url: null,
    enabled: true, status: 'ok', took_ms: 60, total: 64, checked_at: new Date().toISOString(),
  })
  return o
}

test('renders local + federated cards with counts and health', async () => {
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(overview())
  renderTab()

  expect(await screen.findByText('OntoExplorer GitHub Catalogue')).toBeInTheDocument()
  // counts
  expect(screen.getByText('1,913')).toBeInTheDocument()
  expect(screen.getByText('137')).toBeInTheDocument()
  // aggregate strip
  expect(screen.getByText('1 of 2 peers responding')).toBeInTheDocument()
  // health line for the live peer
  expect(screen.getByText(/Live · 48 ms/)).toBeInTheDocument()
  // unauthorized peer: no count, auth chip
  expect(screen.getByText('🔑 authenticated')).toBeInTheDocument()
})

test('"Search this source" calls onBrowse with the peer id', async () => {
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(overview())
  const onBrowse = renderTab()
  await screen.findByText('OntoExplorer GitHub Catalogue')

  const searchBtns = screen.getAllByText('Search this source →')
  fireEvent.click(searchBtns[0])  // GitHub catalogue is first federated card
  expect(onBrowse).toHaveBeenCalledWith('github-catalogue')
})

test('"Browse all" on the local card browses local', async () => {
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(overview())
  const onBrowse = renderTab()
  await screen.findByText('Browse all')
  fireEvent.click(screen.getByText('Browse all'))
  expect(onBrowse).toHaveBeenCalledWith('local')
})

test('federation disabled shows only the local card + a note', async () => {
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(
    overview({ catalogues: [overview().catalogues[0]], peers_total: 0, peers_responding: 0, federation_enabled: false }),
  )
  renderTab()
  await screen.findByText(/Federation is disabled/)
  expect(screen.queryByText('OntoExplorer GitHub Catalogue')).not.toBeInTheDocument()
  expect(screen.getByText('1,913')).toBeInTheDocument()
})

test('non-admin sees no admin controls', async () => {
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(withDbPeer())
  renderTab()
  await screen.findByText('Industry Ontology Library')
  expect(screen.queryByText('+ Add peer')).not.toBeInTheDocument()
  expect(screen.queryByText('Disable')).not.toBeInTheDocument()
})

test('admin sees Add peer + per-DB-peer Disable/Remove', async () => {
  h.user = { is_admin: true }
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(withDbPeer())
  renderTab()
  await screen.findByText('Industry Ontology Library')
  expect(screen.getByText('+ Add peer')).toBeInTheDocument()
  // DB peer gets management controls; config peers (GitHub/AgroPortal) do not
  expect(screen.getByText('Disable')).toBeInTheDocument()
  expect(screen.getByText('Remove')).toBeInTheDocument()
})

test('admin Disable calls updatePeer(enabled:false)', async () => {
  h.user = { is_admin: true }
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(withDbPeer())
  const upd = vi.spyOn(api.federation, 'updatePeer').mockResolvedValue({} as never)
  renderTab()
  await screen.findByText('Industry Ontology Library')
  fireEvent.click(screen.getByText('Disable'))
  expect(upd).toHaveBeenCalledWith('iof', { enabled: false })
})

test('admin Add peer form submits createPeer', async () => {
  h.user = { is_admin: true }
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(overview())
  const create = vi.spyOn(api.federation, 'createPeer').mockResolvedValue({} as never)
  renderTab()
  await screen.findByText('+ Add peer')
  fireEvent.click(screen.getByText('+ Add peer'))
  fireEvent.change(screen.getByPlaceholderText('Industry Ontology Library'), { target: { value: 'IOF' } })
  fireEvent.change(screen.getByPlaceholderText('iof-library'), { target: { value: 'iof' } })
  fireEvent.change(screen.getByPlaceholderText('https://ontologies.example.org'), { target: { value: 'https://iof.example.org' } })
  fireEvent.click(screen.getByText('Add peer'))
  expect(create).toHaveBeenCalledWith(expect.objectContaining({ peer_id: 'iof', label: 'IOF', base_url: 'https://iof.example.org' }))
})

test('Browse link de-templates ui_url (no literal {acronym})', async () => {
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(overview())
  renderTab()
  await screen.findByText('OntoExplorer GitHub Catalogue')
  const hrefs = screen.getAllByText('Browse ↗').map(el => el.closest('a')!.getAttribute('href'))
  expect(hrefs).toContain('https://gh.example.org/ontologies') // ui_url template → catalogue page
  expect(hrefs).toContain('https://data.agroportal.eu')        // ui_url null → base_url fallback
  hrefs.forEach(h => expect(h).not.toContain('{'))
})
