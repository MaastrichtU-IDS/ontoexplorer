import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import Ontologies from '../Ontologies'
import { api } from '../../lib/api'

// Heavy data hooks are stubbed: this test exercises the Repository-filter → browse
// wiring, not the local list or window virtualization.
vi.mock('../../hooks/useOntologiesInfinite', () => ({
  useOntologiesInfinite: () => ({
    ontologies: [], total: 0, isLoading: false,
    fetchNextPage: vi.fn(), hasNextPage: false, isFetchingNextPage: false,
  }),
}))
vi.mock('../../hooks/useRepositoryLanguages', () => ({ useRepositoryLanguages: () => [] }))
vi.mock('../../hooks/useIsMobile', () => ({ useIsMobile: () => false }))

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/ontologies']}><Ontologies /></MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('Ontologies — federated browse mode', () => {
  beforeEach(() => {
    vi.spyOn(api.federation, 'catalogues').mockResolvedValue({
      catalogues: [
        { id: 'local', label: 'OntoExplorer', kind: 'local', managed_by: 'config',
          enabled: true, status: 'local', took_ms: 0, total: 1913, checked_at: null,
          adapter: null, type_label: 'This instance', base_url: null, ui_url: null },
        { id: 'agroportal', label: 'AgroPortal', kind: 'federated', managed_by: 'db',
          enabled: true, status: 'ok', took_ms: 120, total: 347, checked_at: null,
          adapter: 'dcat2', type_label: 'MOD-API · DCAT2',
          base_url: 'https://data.agroportal.example', ui_url: 'https://agroportal.example' },
      ],
      peers_total: 1, peers_responding: 1, reachable_total: 2260, federation_enabled: true,
    } as never)
    vi.spyOn(api.owl_profile, 'fleet').mockResolvedValue({ ontologies: [] } as never)
    vi.spyOn(api.ontologies, 'licenseFacets').mockResolvedValue({ facets: [] } as never)
  })
  afterEach(() => vi.restoreAllMocks())

  test('selecting a federated catalogue (no query) browses it into the list, paged by page_size', async () => {
    const browseSpy = vi.spyOn(api.federation, 'browsePeer').mockResolvedValue({
      peer: { id: 'agroportal', label: 'AgroPortal' },
      results: [{
        iri: 'http://purl.obolibrary.org/obo/agro.owl', acronym: 'AGRO', title: 'Agronomy Ontology',
        description: 'd', publisher: null, license: null, homepage: null,
        source_landing_url: 'https://agroportal.example/ontologies/AGRO',
        source: { id: 'agroportal', label: 'AgroPortal' }, remote: true,
      }],
      total: 1, status: 'ok', page: 1, page_size: 50,
    } as never)

    renderPage()
    // Open the filters, then pick the AgroPortal repository chip.
    fireEvent.click(screen.getByText(/Advanced options/i))
    const chip = await screen.findByRole('button', { name: 'AgroPortal' })
    fireEvent.click(chip)

    // Browse mode fires the cached browse endpoint for the selected peer at page 1.
    await waitFor(() =>
      expect(browseSpy).toHaveBeenCalledWith('agroportal', { page: 1, pageSize: 50 }),
    )
    // The remote entry (and a count sourced from the peer's total) render in the list.
    expect(await screen.findByText('Agronomy Ontology')).toBeInTheDocument()
    expect(screen.getByText(/from AgroPortal/i)).toBeInTheDocument()
  })

  test('with no federated catalogue selected, the browse endpoint is not called', async () => {
    const browseSpy = vi.spyOn(api.federation, 'browsePeer').mockResolvedValue({
      peer: { id: 'agroportal', label: 'AgroPortal' }, results: [], total: 0,
      status: 'ok', page: 1, page_size: 50,
    } as never)
    renderPage()
    fireEvent.click(screen.getByText(/Advanced options/i))
    await screen.findByRole('button', { name: 'AgroPortal' })  // overview loaded
    // Default repository is OntoExplorer (local) only → no browse.
    await new Promise(r => setTimeout(r, 0))
    expect(browseSpy).not.toHaveBeenCalled()
  })
})
