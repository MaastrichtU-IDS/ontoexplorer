import { useInfiniteQuery } from '@tanstack/react-query'
import { api } from '../lib/api'

const OWL_THING = 'http://www.w3.org/2002/07/owl#Thing'
const PAGE = 1000

export function useInferredTreeNodes(
  ontologyId: string | null,
  versionId: string | null,
  parent: string | null,  // null = root (owl:Thing)
  lang?: string | null,
  hideObsolete = true,
) {
  const cls = parent ?? OWL_THING
  return useInfiniteQuery({
    queryKey: ['inferred-tree', ontologyId, versionId, cls, lang ?? '', hideObsolete],
    queryFn: ({ pageParam }) =>
      api.ontologies.inferredChildren(ontologyId!, versionId!, cls, lang, hideObsolete, PAGE, pageParam),
    initialPageParam: 0,
    getNextPageParam: (last, _pages, offset) => last.has_more ? offset + PAGE : undefined,
    select: data => ({
      terms: data.pages.flatMap(p => p.terms),
      reasoning_available: data.pages[0].reasoning_available,
    }),
    enabled: !!ontologyId && !!versionId,
    staleTime: 60_000,
  })
}
