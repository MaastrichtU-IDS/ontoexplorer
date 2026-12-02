import { render, screen, fireEvent, within } from '@testing-library/react'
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

test('federated "Browse →" opens the in-app peer panel', async () => {
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(overview())
  const browse = vi.spyOn(api.federation, 'browsePeer').mockResolvedValue({
    peer: { id: 'github-catalogue', label: 'OntoExplorer GitHub Catalogue' },
    results: [{
      iri: 'http://x/onto/FOO', acronym: 'FOO', title: 'Foo Ontology', description: 'desc',
      publisher: null, license: null, homepage: null,
      source_landing_url: 'http://gh.example.org/ontologies/FOO',
      source: { id: 'github-catalogue', label: 'OntoExplorer GitHub Catalogue' }, remote: true,
    }],
    total: 131, status: 'ok', page: 1, page_size: 25,
  })
  renderTab()
  await screen.findByText('OntoExplorer GitHub Catalogue')
  fireEvent.click(screen.getAllByText('Browse →')[0]) // GitHub is the first federated card
  // the panel loads the peer's catalogue in-app
  await screen.findByText('Foo Ontology')
  expect(browse).toHaveBeenCalledWith('github-catalogue', expect.objectContaining({ page: 1 }))
  expect(screen.getByText('← All sources')).toBeInTheDocument()
  expect(screen.getByText('131 ontologies')).toBeInTheDocument()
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
  expect(screen.getAllByText('1,913').length).toBeGreaterThanOrEqual(1)
})

test('non-admin sees no admin controls', async () => {
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(withDbPeer())
  renderTab()
  await screen.findByText('Industry Ontology Library')
  expect(screen.queryByText('+ Add peer')).not.toBeInTheDocument()
  expect(screen.queryByText('Disable')).not.toBeInTheDocument()
  expect(screen.queryByText('Remove')).not.toBeInTheDocument()
})

// The db peer's footer is the one containing "Remove" (config peers have no Remove).
const dbFooter = () => screen.getByText('Remove').closest('div') as HTMLElement

test('admin sees Add peer; DB peer gets Edit/Disable/Remove, config peers get Disable only', async () => {
  h.user = { is_admin: true }
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(withDbPeer())
  renderTab()
  await screen.findByText('Industry Ontology Library')
  expect(screen.getByText('+ Add peer')).toBeInTheDocument()
  // db peer: Edit + Disable + Remove
  const f = dbFooter()
  expect(within(f).getByText('Edit')).toBeInTheDocument()
  expect(within(f).getByText('Disable')).toBeInTheDocument()
  // config peers also expose Disable now (no Remove) → more than one Disable overall
  expect(screen.getAllByText('Disable').length).toBeGreaterThan(1)
  expect(screen.getAllByText('Remove')).toHaveLength(1)
})

test('admin DB-peer Disable calls updatePeer(enabled:false)', async () => {
  h.user = { is_admin: true }
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(withDbPeer())
  const upd = vi.spyOn(api.federation, 'updatePeer').mockResolvedValue({} as never)
  renderTab()
  await screen.findByText('Industry Ontology Library')
  fireEvent.click(within(dbFooter()).getByText('Disable'))
  expect(upd).toHaveBeenCalledWith('iof', { enabled: false })
})

test('admin can disable a config peer (override)', async () => {
  h.user = { is_admin: true }
  // just local + one config peer, so there's a single Disable button to target
  const o = overview({ catalogues: [overview().catalogues[0], overview().catalogues[1]], peers_total: 1, peers_responding: 1 })
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(o)
  const upd = vi.spyOn(api.federation, 'updatePeer').mockResolvedValue({} as never)
  renderTab()
  await screen.findByText('OntoExplorer GitHub Catalogue')
  expect(screen.getByText('Config peer:')).toBeInTheDocument()
  fireEvent.click(screen.getByText('Disable'))
  expect(upd).toHaveBeenCalledWith('github-catalogue', { enabled: false })
})

test('admin Edit loads the peer and saves via updatePeer', async () => {
  h.user = { is_admin: true }
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(withDbPeer())
  vi.spyOn(api.federation, 'listPeers').mockResolvedValue({ peers: [{
    peer_id: 'iof', label: 'Industry Ontology Library', base_url: 'https://iof.example.org',
    mod_path: '/mod', adapter: 'mod', ui_url: null, timeout_ms: 8000, enabled: true,
    auth_kind: null, auth_secret_ref: null, auth_name: null, managed_by: 'db', created_by: null, created_at: null,
  }] })
  const upd = vi.spyOn(api.federation, 'updatePeer').mockResolvedValue({} as never)
  renderTab()
  await screen.findByText('Industry Ontology Library')
  fireEvent.click(within(dbFooter()).getByText('Edit'))
  await screen.findByText('Edit federated peer')
  fireEvent.change(screen.getByDisplayValue('Industry Ontology Library'), { target: { value: 'IOF v2' } })
  fireEvent.click(screen.getByText('Save changes'))
  expect(upd).toHaveBeenCalledWith('iof', expect.objectContaining({ label: 'IOF v2' }))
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
  const hrefs = screen.getAllByText('Open ↗').map(el => el.closest('a')!.getAttribute('href'))
  expect(hrefs).toContain('https://gh.example.org/ontologies') // ui_url template → catalogue page
  expect(hrefs).toContain('https://data.agroportal.eu')        // ui_url null → base_url fallback
  hrefs.forEach(h => expect(h).not.toContain('{'))
})

test('a pending peer fetches its health and fills in the card', async () => {
  const o = overview()
  o.catalogues[1].status = 'pending'  // GitHub catalogue comes back pending
  o.catalogues[1].total = null
  vi.spyOn(api.federation, 'catalogues').mockResolvedValue(o)
  const hp = vi.spyOn(api.federation, 'peerHealth').mockResolvedValue({
    id: 'github-catalogue', status: 'ok', took_ms: 40, total: 137, checked_at: new Date().toISOString(),
  })
  renderTab()
  await screen.findByText('OntoExplorer GitHub Catalogue')
  // the card resolves asynchronously from the per-peer health call
  await screen.findByText(/Live · 40 ms/)
  expect(hp).toHaveBeenCalledWith('github-catalogue')
  expect(screen.getByText('137')).toBeInTheDocument()
})
