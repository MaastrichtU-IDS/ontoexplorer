import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import Home from '../Home'
import { api, type FederatedBlock } from '../../lib/api'
import { safeHttp } from '../../lib/safeUrl'

vi.mock('../../hooks/useSearch', () => ({ useGlobalSearch: () => ({ data: undefined }) }))
vi.mock('../../hooks/useOntologies', () => ({ useOntologies: () => ({ ontologies: [] }) }))
vi.mock('../../hooks/useVersions', () => ({ useVersions: () => ({ data: undefined }) }))
vi.mock('../../components/OntologyPicker', () => ({ default: () => <div /> }))

const BLOCK: FederatedBlock = {
  catalogues: [
    { id: 'agro', label: 'AgroPortal', status: 'ok', count: 1, took_ms: 120 },
    { id: 'oe2', label: 'OntoExplorer B', status: 'empty', count: 0, took_ms: 80 },
    { id: 'slow', label: 'Slow Portal', status: 'timeout', count: 0, took_ms: 2000 },
  ],
  results: [
    {
      iri: 'http://example.org/crop', acronym: 'CROP', title: 'Crop Ontology',
      description: 'd', publisher: null, license: null, homepage: null,
      source_landing_url: 'http://agroportal.example/ontologies/CROP',
      source: { id: 'agro', label: 'AgroPortal' }, remote: true,
    },
  ],
}

describe('api.ontologies.list federated opt', () => {
  const urls: string[] = []
  beforeEach(() => {
    urls.length = 0
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      urls.push(String(url))
      return new Response(JSON.stringify({ ontologies: [], offset: 0, limit: 50, total: 0 }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      })
    }))
  })
  afterEach(() => vi.unstubAllGlobals())

  const listUrl = () => urls.find(u => u.includes('/ontologies?'))!

  test('sends federated=true when set in opts', async () => {
    await api.ontologies.list(0, 50, 'crop', undefined, undefined, undefined, false, undefined, 'list', { federated: true })
    expect(listUrl()).toContain('federated=true')
  })

  test('omits federated when not set', async () => {
    await api.ontologies.list(0, 50, 'crop', undefined, undefined, undefined, false, undefined, 'list')
    expect(listUrl()).not.toContain('federated')
  })
})

describe('Home unified ontology search', () => {
  function renderHome() {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    return render(
      <QueryClientProvider client={qc}>
        <MemoryRouter><Home /></MemoryRouter>
      </QueryClientProvider>
    )
  }

  const LOCAL = { id: 'o1', iri: 'http://example.org/local', shortname: 'LOCALONTO', label: 'Local Crop Thing' }

  beforeEach(() => {
    // FederationStats self-hides when there are no peers — keep it out of these tests.
    vi.spyOn(api.federation, 'catalogues').mockResolvedValue({
      catalogues: [], peers_total: 0, peers_responding: 0, reachable_total: 0, federation_enabled: false,
    } as never)
  })
  afterEach(() => vi.restoreAllMocks())

  test('searches local + federated with no opt-in, tagging each row with its source', async () => {
    const spy = vi.spyOn(api.ontologies, 'list').mockImplementation(((...args: unknown[]) => {
      const opts = args[9] as { federated?: boolean } | undefined
      return Promise.resolve(opts?.federated
        ? { ontologies: [LOCAL], offset: 0, limit: 50, total: 1, federated: BLOCK }
        : { ontologies: [LOCAL], offset: 0, limit: 50, total: 1 })
    }) as never)
    renderHome()
    // No opt-in checkbox any more — it is unified.
    expect(screen.queryByLabelText(/Include federated catalogues/i)).toBeNull()
    fireEvent.change(screen.getByPlaceholderText(/Search all catalogues/i), { target: { value: 'crop' } })

    // Local (navigable) and federated (outbound) rows share one list.
    expect(await screen.findByText('Local Crop Thing')).toBeInTheDocument()
    const fed = await screen.findByRole('link', { name: /Crop Ontology/i })
    expect(fed).toHaveAttribute('target', '_blank')
    expect(fed).toHaveAttribute('href', 'http://agroportal.example/ontologies/CROP')
    // Each row indicates its source via a badge.
    expect(screen.getByTitle(/From ontology: OntoExplorer/i)).toBeInTheDocument()
    expect(screen.getByTitle(/From ontology: AgroPortal/i)).toBeInTheDocument()
    // The federated fan-out fired without any toggle.
    await waitFor(() =>
      expect(spy.mock.calls.some(c => (c[9] as { federated?: boolean } | undefined)?.federated === true)).toBe(true)
    )
    expect(screen.getByText(/2 of 3 federated catalogues responded/i)).toBeInTheDocument()
  })

  test('local results render while the federated request is still pending', async () => {
    vi.spyOn(api.ontologies, 'list').mockImplementation(((...args: unknown[]) => {
      const opts = args[9] as { federated?: boolean } | undefined
      if (opts?.federated) return new Promise(() => {})  // a peer that never answers
      return Promise.resolve({ ontologies: [LOCAL], offset: 0, limit: 50, total: 1 })
    }) as never)
    renderHome()
    fireEvent.change(screen.getByPlaceholderText(/Search all catalogues/i), { target: { value: 'crop' } })
    expect(await screen.findByText('Local Crop Thing')).toBeInTheDocument()
    expect(screen.getByText(/Searching other catalogues/i)).toBeInTheDocument()
  })

  test('a federated result with an unsafe landing URL is not a link', async () => {
    const unsafe: FederatedBlock = {
      catalogues: BLOCK.catalogues,
      results: [{ ...BLOCK.results[0], source_landing_url: 'javascript:alert(1)', iri: 'javascript:alert(2)' }],
    }
    vi.spyOn(api.ontologies, 'list').mockImplementation(((...args: unknown[]) => {
      const opts = args[9] as { federated?: boolean } | undefined
      return Promise.resolve(opts?.federated
        ? { ontologies: [], offset: 0, limit: 50, total: 0, federated: unsafe }
        : { ontologies: [], offset: 0, limit: 50, total: 0 })
    }) as never)
    const { container } = renderHome()
    fireEvent.change(screen.getByPlaceholderText(/Search all catalogues/i), { target: { value: 'crop' } })
    expect(await screen.findByText('Crop Ontology')).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /Crop Ontology/i })).toBeNull()
    expect(container.innerHTML).not.toContain('javascript:')
  })
})

describe('safeHttp', () => {
  test('keeps http and https URLs', () => {
    expect(safeHttp('http://example.org/a')).toBe('http://example.org/a')
    expect(safeHttp('https://example.org/a')).toBe('https://example.org/a')
  })
  test('rejects other schemes, junk and empty values', () => {
    for (const u of ['javascript:alert(1)', 'data:text/html,x', 'ftp://example.org', 'not a url', '', null, undefined]) {
      expect(safeHttp(u)).toBeNull()
    }
  })
})
