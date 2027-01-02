import { renderHook, waitFor, act } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useClassTreeNodes } from './useClassTree'
import { useInferredTreeNodes } from './useInferredTree'
import { api } from '../lib/api'

function wrapper({ children }: { children: React.ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>
}
const terms = (from: number, n: number) =>
  Array.from({ length: n }, (_, i) => ({ iri: `http://x/${from + i}`, label: `L${from + i}` }))

afterEach(() => vi.restoreAllMocks())

test('stated tree: loads page after page until one is not full', async () => {
  const total = 1250
  const spy = vi.spyOn(api.ontologies, 'terms').mockImplementation(
    async (_o, _v, parent, _t, _hi, _ho, limit = 200, offset = 0) =>
      ({ terms: terms(offset, Math.min(limit, total - offset)), offset, limit, parent: parent ?? null }) as any)
  const { result } = renderHook(() => useClassTreeNodes('o', 'v', null), { wrapper })
  await waitFor(() => expect(result.current.data?.terms).toHaveLength(200))
  expect(result.current.hasNextPage).toBe(true)
  await act(async () => { await result.current.fetchNextPage() })
  await waitFor(() => expect(result.current.data?.terms).toHaveLength(1200))
  await act(async () => { await result.current.fetchNextPage() })
  await waitFor(() => expect(result.current.data?.terms).toHaveLength(total))
  expect(result.current.hasNextPage).toBe(false)
  expect(new Set(result.current.data!.terms.map(t => t.iri)).size).toBe(total)
  expect(spy.mock.calls.map(c => [c[6], c[7]])).toEqual([[200, 0], [1000, 200], [1000, 1200]])
})

test('inferred tree: follows has_more and keeps reasoning_available', async () => {
  const spy = vi.spyOn(api.ontologies, 'inferredChildren').mockImplementation(
    async (_o, _v, _c, _l, _h, limit = 1000, offset = 0) =>
      ({ terms: terms(offset, offset ? 5 : limit), has_more: offset === 0, reasoning_available: true }) as any)
  const { result } = renderHook(() => useInferredTreeNodes('o', 'v', null), { wrapper })
  await waitFor(() => expect(result.current.data?.terms).toHaveLength(1000))
  await act(async () => { await result.current.fetchNextPage() })
  await waitFor(() => expect(result.current.data?.terms).toHaveLength(1005))
  expect(result.current.hasNextPage).toBe(false)
  expect(result.current.data?.reasoning_available).toBe(true)
  expect(spy.mock.calls.map(c => c[6])).toEqual([0, 1000])
})
