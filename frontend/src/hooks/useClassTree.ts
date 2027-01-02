import { useInfiniteQuery } from '@tanstack/react-query'
import { api } from '../lib/api'

export type EntityType = 'class' | 'property' | 'object_property' | 'data_property' | 'annotation_property' | 'concept'

// The first page matches the listing the server prepares at index time.
const FIRST_PAGE = 200
const NEXT_PAGE = 1000
const pageSize = (offset: number) => offset === 0 ? FIRST_PAGE : NEXT_PAGE

export function useClassTreeNodes(
  ontologyId: string | null,
  versionId: string | null,
  parent: string | null,
  entityType: EntityType = 'class',
  hideInverse = false,
  hideObsolete = true,
  lang?: string | null,
) {
  return useInfiniteQuery({
    queryKey: ['class-tree', ontologyId, versionId, parent ?? 'root', entityType, hideInverse, hideObsolete, lang ?? ''],
    queryFn: ({ pageParam }) =>
      api.ontologies.terms(ontologyId!, versionId!, parent, entityType, hideInverse, hideObsolete, pageSize(pageParam), pageParam, lang),
    initialPageParam: 0,
    // A full page may be followed by another one.
    getNextPageParam: (last, _pages, offset) =>
      last.terms.length >= pageSize(offset) ? offset + pageSize(offset) : undefined,
    select: data => ({ terms: data.pages.flatMap(p => p.terms) }),
    enabled: !!ontologyId && !!versionId,
    staleTime: 60_000,
  })
}
