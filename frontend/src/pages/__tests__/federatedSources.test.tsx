import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import FederatedSources from '../FederatedSources'
import { api, type CataloguesOverview } from '../../lib/api'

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

afterEach(() => vi.restoreAllMocks())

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
