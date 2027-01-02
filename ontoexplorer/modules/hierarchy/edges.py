"""The asserted hierarchy, mirrored into Postgres and read back for the tree.

Oxigraph answers "which entities are roots?" by comparing the whole entity set
against the whole child set. That is inherent to the question, and on DRON
(784,921 classes) it costs ~12.8 s even after the SPARQL was tightened. The
same comparison against an indexed table, alongside the entities already in
`entity_index`, takes ~0.8 s — and a child page stops needing a second query to
discover which children are themselves expandable.

This module owns both directions: extracting edges from the store at index
time, and answering the tree's two questions from SQL.

The mirror is only as fresh as the last index run, so `has_materialised_hierarchy`
exists to let callers fall back to SPARQL for versions indexed before this
shipped. A version with no rows means "not materialised", never "no hierarchy".
"""

from __future__ import annotations

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

CLASS_KIND = "class"
PROPERTY_KIND = "property"
# Direct inferred parents, written by reasoning rather than indexing.
INFERRED_KIND = "inferred"

# Which kinds each writer owns. Indexing and reasoning are queued concurrently
# onto different Celery queues, so each must clear only its own rows.
ASSERTED_KINDS = (CLASS_KIND, PROPERTY_KIND)

_OWL_THING = "http://www.w3.org/2002/07/owl#Thing"

# Local names of the implicit top properties. Matched by suffix, not exact IRI,
# because some ontologies assert them under a malformed owl namespace (e.g. the
# www-less http://w3.org/2002/07/owl#topObjectProperty) — still never displayed.
_TOP_PROPERTY_SUFFIXES = ("#topObjectProperty", "#topDataProperty")


def _is_synthetic_top_parent(parent: str) -> bool:
    """A parent the navigation tree never renders: owl:Thing for classes, and
    owl:top{Object,Data}Property (any namespace spelling) for properties.

    Keeping such an edge marks a top-level entity as a child and strands it below
    a node with no root to reach it — e.g. SULO's isIn, asserted as a
    subPropertyOf owl:topObjectProperty, vanished from the property navigation.
    """
    return parent == _OWL_THING or parent.endswith(_TOP_PROPERTY_SUFFIXES)

# entity_index.type values that make up the "property" tree.
_PROPERTY_TYPES = ("object_property", "data_property", "annotation_property")

# Rows per executemany batch on the portable path (see replace_edges).
_INSERT_BATCH = 5_000

_EDGE_QUERY = """
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT ?child ?parent WHERE {{
    GRAPH <{graph}> {{
        ?child {predicate} ?parent .
        FILTER(isIRI(?child) && isIRI(?parent))
    }}
}}
"""


def extract_edges(store, graph: str) -> list[tuple[str, str, str]]:
    """Read both hierarchies out of the store as (child, parent, kind) rows.

    Synthetic top parents are dropped (owl:Thing for classes, owl:topObjectProperty
    and owl:topDataProperty for properties): the tree never displays these nodes,
    so keeping the edges would mark every top-level entity as having a parent and
    strand it below a node with no roots to reach it. An entity stated to be below
    itself is dropped too: that says nothing about its position.
    """
    edges: list[tuple[str, str, str]] = []
    for predicate, kind in (("rdfs:subClassOf", CLASS_KIND),
                            ("rdfs:subPropertyOf", PROPERTY_KIND)):
        for row in store.query(_EDGE_QUERY.format(graph=graph, predicate=predicate)):
            parent = row["parent"].value
            child = row["child"].value
            if child == parent or _is_synthetic_top_parent(parent):
                continue
            edges.append((child, parent, kind))
    return edges


def root_iris(edges, types: dict[str, str]) -> set[str]:
    """Which entities belong at the top of the asserted trees.

    `types` maps every indexed entity to its type. Each type has its own tree, so only
    a parent of the same type counts, and these are roots:
      * an entity without such a parent. A parent that the ontology only refers to,
        such as a class of an ontology that is not imported, is never displayed, and
        whatever is below it would be hidden.
      * every member of a loop (entities stated to be below each other) that nothing
        outside the loop is above. Nothing else leads to them.

    Indexing writes this to entity_index.is_root.
    """
    parents_of: dict[str, list[str]] = {iri: [] for iri in types}
    for child, parent, kind in edges:
        child_type = types.get(child)
        if (child != parent and child_type is not None and types.get(parent) == child_type
                and _edge_kind(child_type) == kind):
            parents_of[child].append(parent)
    roots = {iri for iri, parents in parents_of.items() if not parents}
    for loop in _top_loops(parents_of):
        roots.update(loop)
    return roots


async def replace_edges(
    db: AsyncSession,
    version_id: str,
    edges: list[tuple[str, str, str]],
    kinds: tuple[str, ...] = ASSERTED_KINDS,
) -> int:
    """Replace this version's edges *of the given kinds*. Returns rows written.

    Delete-then-insert rather than upsert: a re-run must also drop edges the
    ontology no longer has, and the table has no unique key to upsert on.

    Scoped by kind because indexing (asserted) and reasoning (inferred) write
    the same table from different Celery queues with no ordering between them.
    A version-wide delete would let whichever finished last erase the other's
    hierarchy.
    """
    await db.execute(
        text("DELETE FROM hierarchy_edge WHERE version_id = :v AND kind IN :kinds")
        .bindparams(bindparam("kinds", expanding=True)),
        {"v": version_id, "kinds": list(kinds)},
    )
    if edges:
        await _insert_edges(db, version_id, edges)
    await db.commit()
    return len(edges)


async def _insert_edges(db: AsyncSession, version_id: str, edges) -> None:
    """COPY under asyncpg; batched INSERT anywhere else.

    COPY moves DRON's ~778k rows in ~0.4 s, but it is asyncpg-specific, so the
    portable path keeps this module usable under sqlite in tests.
    """
    raw = await db.connection()
    driver_conn = getattr(await raw.get_raw_connection(), "driver_connection", None)
    if hasattr(driver_conn, "copy_records_to_table"):
        await driver_conn.copy_records_to_table(
            "hierarchy_edge",
            records=((version_id, c, p, k) for c, p, k in edges),
            columns=["version_id", "child", "parent", "kind"],
        )
        return

    stmt = text(
        "INSERT INTO hierarchy_edge (version_id, child, parent, kind) "
        "VALUES (:v, :c, :p, :k)"
    )
    for start in range(0, len(edges), _INSERT_BATCH):
        await db.execute(stmt, [
            {"v": version_id, "c": c, "p": p, "k": k}
            for c, p, k in edges[start:start + _INSERT_BATCH]
        ])


async def has_materialised_hierarchy(
    db: AsyncSession, version_id: str, kinds: tuple[str, ...] = ASSERTED_KINDS,
) -> bool:
    """Whether this version's edges *of the given kinds* have been mirrored.

    Callers use this to decide between the SQL path and the SPARQL fallback: an
    empty result from the SQL path is indistinguishable from a genuinely empty
    tree, so absence has to be detected before querying, not after.

    Scoped by kind for the same reason `replace_edges` is. Indexing writes the
    asserted kinds and reasoning writes `inferred`, independently and from
    different queues. An unscoped check answered "materialised" as soon as
    *either* writer had run, so a version that had been reasoned but never
    indexed took the SQL path for its asserted tree, read root flags indexing
    had never set, and rendered empty -- with the SPARQL fallback that would
    have answered correctly skipped entirely.
    """
    found = (await db.execute(
        text("SELECT 1 FROM hierarchy_edge WHERE version_id = :v AND kind IN :kinds LIMIT 1")
        .bindparams(bindparam("kinds", expanding=True)),
        {"v": version_id, "kinds": list(kinds)},
    )).scalar()
    return found is not None


def resolve_label(
    labels: dict | None, primary_label: str, primary_lang: str | None,
    lang: str | None,
) -> tuple[str, str | None]:
    """Pick a label and report its language, mirroring the SPARQL path's scoring.

    Order: requested language > English > untagged > anything else. Matches
    _label_score in the terms endpoint, so switching between the SQL and
    Oxigraph paths does not change which label a user sees.

    Untagged labels are keyed "" in the map but reported as None: there is no
    tag to show, and the tree badges anything non-null.
    """
    # Raw text() SQL declares no column types, so the driver hands JSON back as
    # a string rather than a dict — asyncpg and sqlite alike.
    if isinstance(labels, str):
        import json
        try:
            labels = json.loads(labels)
        except ValueError:
            labels = {}
    labels = labels or {}
    if not labels:
        # Indexed before labels were recorded — still render, and report the
        # primary label's language if it happens to be known.
        return primary_label, primary_lang or None
    if lang and lang in labels:
        return labels[lang], lang
    if not lang:
        return primary_label, primary_lang or None
    if "en" in labels:
        return labels["en"], "en"
    if "" in labels:
        return labels[""], None
    tag = sorted(labels)[0]
    return labels[tag], (tag or None)


def _type_clause(entity_type: str) -> tuple[str, dict]:
    """SQL fragment + params selecting the entity_index rows for this tree."""
    if entity_type == "property":
        return ("e.type IN :types", {"types": _PROPERTY_TYPES})
    return ("e.type = :etype", {"etype": entity_type})


def _edge_kind(entity_type: str) -> str:
    return CLASS_KIND if entity_type in ("class", "individual") else PROPERTY_KIND


def _rows_to_terms(rows, lang: str | None) -> list[dict]:
    """Resolve each row's label for `lang` and sort on what is displayed.

    Sorting happens here rather than in SQL: the label depends on the requested
    language, so no single index can order every language, and the result sets
    these paths return are already narrowed by a root flag or a parent.
    """
    terms = []
    for r in rows:
        label, tag = resolve_label(r.labels, r.primary_label, r.primary_lang, lang)
        terms.append({"iri": r.iri, "label": label, "lang": tag,
                      "has_children": bool(r.has_children),
                      # Source chip (reuse/import origin). Previously omitted from
                      # every SELECT here, so the inferred tree showed no source
                      # tags at all. entity_index.source is NULL for host-native
                      # terms -> "". #<source-tags>
                      "source": (r.source or "")})
    terms.sort(key=lambda t: ((t["label"] or t["iri"]).lower(), t["iri"]))
    return terms


async def fetch_roots(
    db: AsyncSession,
    version_id: str,
    entity_type: str,
    *,
    hide_obsolete: bool,
    limit: int,
    offset: int,
    lang: str | None = None,
) -> list[dict]:
    """Entities of this type with no parent, read from the precomputed flag.

    Not an anti-join against hierarchy_edge: only 5 of DRON's 771,512 classes
    are roots, and with a LIMIT the planner assumed it could stop early, chose a
    nested loop, and spent 26 s sorting every row to disk and probing the index
    once per entity. The flag turns it into an indexed filter.
    """
    type_sql, params = _type_clause(entity_type)
    obsolete_sql = "AND e.deprecated = false" if hide_obsolete else ""

    sql = text(f"""
        SELECT e.iri, e.primary_label, e.primary_lang, e.labels, e.source,
               EXISTS (
                   SELECT 1 FROM hierarchy_edge c
                   WHERE c.version_id = e.version_id
                     AND c.kind = :kind
                     AND c.parent = e.iri
               ) AS has_children
        FROM entity_index e
        WHERE e.version_id = :v
          AND {type_sql}
          {obsolete_sql}
          AND e.is_root
        ORDER BY lower(e.primary_label), e.iri
        LIMIT :limit OFFSET :offset
    """)   # paginate on a stable key; display order applied after resolution
    if entity_type == "property":
        sql = sql.bindparams(bindparam("types", expanding=True))

    rows = (await db.execute(sql, {
        "v": version_id, "kind": _edge_kind(entity_type),
        "limit": limit, "offset": offset, **params,
    })).all()
    return _rows_to_terms(rows, lang)


async def fetch_children(
    db: AsyncSession,
    version_id: str,
    parent: str,
    entity_type: str,
    *,
    hide_obsolete: bool,
    limit: int,
    offset: int,
    lang: str | None = None,
) -> list[dict]:
    """Direct children of `parent`, each flagged with whether it expands further.

    has_children is computed inline. The SPARQL path needed a second round trip
    with a VALUES block over the whole page to answer the same thing.
    """
    type_sql, params = _type_clause(entity_type)
    obsolete_sql = "AND e.deprecated = false" if hide_obsolete else ""
    kind = _edge_kind(entity_type)

    # No DISTINCT: the edge key makes (version_id, child, parent, kind) unique
    # and entity_index is keyed on (version_id, iri), so the join is 1:1 and
    # cannot duplicate a child. Postgres also rejects SELECT DISTINCT alongside
    # an ORDER BY expression that is not in the select list, which sqlite allows
    # — so a DISTINCT here fails only in production.
    sql = text(f"""
        SELECT e.iri, e.primary_label, e.primary_lang, e.labels, e.source,
               EXISTS (
                   SELECT 1 FROM hierarchy_edge c
                   WHERE c.version_id = h.version_id
                     AND c.kind = h.kind
                     AND c.parent = h.child
               ) AS has_children
        FROM hierarchy_edge h
        JOIN entity_index e
          ON e.version_id = h.version_id AND e.iri = h.child
        WHERE h.version_id = :v
          AND h.kind = :kind
          AND h.parent = :parent
          AND {type_sql}
          {obsolete_sql}
        ORDER BY lower(e.primary_label), e.iri
        LIMIT :limit OFFSET :offset
    """)   # paginate on a stable key; display order applied after resolution
    if entity_type == "property":
        sql = sql.bindparams(bindparam("types", expanding=True))

    rows = (await db.execute(sql, {
        "v": version_id, "kind": kind, "parent": parent,
        "limit": limit, "offset": offset, **params,
    })).all()
    return _rows_to_terms(rows, lang)


async def fetch_parents(
    db: AsyncSession,
    version_id: str,
    child: str,
    entity_type: str,
    *,
    hide_obsolete: bool,
    limit: int,
    offset: int,
    lang: str | None = None,
) -> list[dict]:
    """Direct asserted parents of `child` — the reverse of `fetch_children`.

    Replaces the OLS `_asserted_parents_sync` path (an `hget(..., "parents")` the
    indexer never writes, so SPARQL in production) with an indexed edge lookup.
    """
    type_sql, params = _type_clause(entity_type)
    obsolete_sql = "AND e.deprecated = false" if hide_obsolete else ""
    sql = text(f"""
        SELECT e.iri, e.primary_label, e.primary_lang, e.labels, e.source,
               EXISTS (
                   SELECT 1 FROM hierarchy_edge c
                   WHERE c.version_id = h.version_id
                     AND c.kind = h.kind
                     AND c.parent = h.parent
               ) AS has_children
        FROM hierarchy_edge h
        JOIN entity_index e
          ON e.version_id = h.version_id AND e.iri = h.parent
        WHERE h.version_id = :v
          AND h.kind = :kind
          AND h.child = :child
          AND {type_sql}
          {obsolete_sql}
        ORDER BY lower(e.primary_label), e.iri
        LIMIT :limit OFFSET :offset
    """)
    if entity_type == "property":
        sql = sql.bindparams(bindparam("types", expanding=True))
    rows = (await db.execute(sql, {
        "v": version_id, "kind": _edge_kind(entity_type), "child": child,
        "limit": limit, "offset": offset, **params,
    })).all()
    return _rows_to_terms(rows, lang)


async def fetch_ancestors(
    db: AsyncSession,
    version_id: str,
    start: str,
    entity_type: str,
    *,
    hide_obsolete: bool,
    limit: int,
    offset: int,
    lang: str | None = None,
) -> list[dict]:
    """Transitive asserted parents of `start` (a recursive walk up the edges).

    `UNION` (not `UNION ALL`) dedups and terminates on a cyclic hierarchy. owl:Thing
    is already absent from hierarchy_edge (dropped at extract time), so the root is
    naturally excluded.
    """
    return await _fetch_transitive(
        db, version_id, start, entity_type, direction="up",
        hide_obsolete=hide_obsolete, limit=limit, offset=offset, lang=lang)


async def fetch_descendants(
    db: AsyncSession,
    version_id: str,
    start: str,
    entity_type: str,
    *,
    hide_obsolete: bool,
    limit: int,
    offset: int,
    lang: str | None = None,
) -> list[dict]:
    """Transitive asserted children of `start` (a recursive walk down the edges)."""
    return await _fetch_transitive(
        db, version_id, start, entity_type, direction="down",
        hide_obsolete=hide_obsolete, limit=limit, offset=offset, lang=lang)


async def _fetch_transitive(
    db: AsyncSession,
    version_id: str,
    start: str,
    entity_type: str,
    *,
    direction: str,      # "up" = ancestors, "down" = descendants
    hide_obsolete: bool,
    limit: int,
    offset: int,
    lang: str | None,
) -> list[dict]:
    type_sql, params = _type_clause(entity_type)
    obsolete_sql = "AND e.deprecated = false" if hide_obsolete else ""
    # "up": from child=start, collect parent, then walk child->parent.
    # "down": from parent=start, collect child, then walk parent->child.
    seed_match, step_join = (
        ("h.child = :start", "h.child = w.iri") if direction == "up"
        else ("h.parent = :start", "h.parent = w.iri")
    )
    collect = "h.parent" if direction == "up" else "h.child"
    sql = text(f"""
        WITH RECURSIVE walk(iri) AS (
            SELECT {collect} FROM hierarchy_edge h
              WHERE h.version_id = :v AND h.kind = :kind AND {seed_match}
          UNION
            SELECT {collect} FROM hierarchy_edge h
              JOIN walk w ON {step_join}
              WHERE h.version_id = :v AND h.kind = :kind
        )
        SELECT e.iri, e.primary_label, e.primary_lang, e.labels, e.source,
               EXISTS (
                   SELECT 1 FROM hierarchy_edge c
                   WHERE c.version_id = :v AND c.kind = :kind AND c.parent = e.iri
               ) AS has_children
        FROM walk
        JOIN entity_index e ON e.version_id = :v AND e.iri = walk.iri
        WHERE {type_sql}
          {obsolete_sql}
        ORDER BY lower(e.primary_label), e.iri
        LIMIT :limit OFFSET :offset
    """)
    if entity_type == "property":
        sql = sql.bindparams(bindparam("types", expanding=True))
    rows = (await db.execute(sql, {
        "v": version_id, "kind": _edge_kind(entity_type), "start": start,
        "limit": limit, "offset": offset, **params,
    })).all()
    return _rows_to_terms(rows, lang)


async def related_iris(
    db: AsyncSession,
    version_id: str,
    start: str,
    kind: str,
    *,
    direction: str,       # "up" = parents/ancestors, "down" = children/descendants
    transitive: bool,
) -> list[str]:
    """Raw asserted-relative IRIs from hierarchy_edge — no entity_index join, no
    pagination — the drop-in for the OLS `_asserted_*` discovery that previously
    read a never-written Redis `parents` field and fell back to SPARQL.

    Not joined to entity_index on purpose: it mirrors the old graph-level SPARQL
    result (every asserted neighbour), leaving type/obsolete rendering to the caller.
    owl:Thing is already absent from hierarchy_edge. `UNION` dedups + terminates on
    a cyclic hierarchy.
    """
    seed, step = (
        ("h.child = :start", "h.child = w.iri") if direction == "up"
        else ("h.parent = :start", "h.parent = w.iri")
    )
    collect = "h.parent" if direction == "up" else "h.child"
    if transitive:
        sql = text(f"""
            WITH RECURSIVE walk(iri) AS (
                SELECT {collect} FROM hierarchy_edge h
                  WHERE h.version_id = :v AND h.kind = :k AND {seed}
              UNION
                SELECT {collect} FROM hierarchy_edge h
                  JOIN walk w ON {step}
                  WHERE h.version_id = :v AND h.kind = :k
            )
            SELECT iri FROM walk
        """)
    else:
        sql = text(
            f"SELECT DISTINCT {collect} AS iri FROM hierarchy_edge h "
            f"WHERE h.version_id = :v AND h.kind = :k AND {seed}"
        )
    rows = (await db.execute(sql, {"v": version_id, "k": kind, "start": start})).all()
    return [r.iri for r in rows]


async def warm_root_cache_sql(
    db: AsyncSession, redis, version_id: str, *, limit: int = 200
) -> int:
    """Populate the root cache from the mirrored edges. Returns roots cached.

    The SPARQL warmer re-derives roots from the whole graph — ~17 s per index
    run on DRON. Once the edges are mirrored the same answer is ~0.7 s, so this
    is preferred whenever indexing has just written them.

    Writes the payload list_terms returns, and clears the other variants first,
    exactly as the SPARQL warmer does.
    """
    import json

    from ontoexplorer.modules.hierarchy.roots import (
        ROOT_CACHE_TTL,
        invalidate_root_cache,
        root_cache_key,
    )

    invalidate_root_cache(redis, version_id)
    terms = await fetch_roots(
        db, version_id, "class", hide_obsolete=True, limit=limit, offset=0)
    payload = {"terms": terms, "offset": 0, "limit": limit, "parent": "root"}
    redis.setex(
        root_cache_key(version_id, "class", limit, True, None),
        ROOT_CACHE_TTL,
        json.dumps(payload),
    )
    return len(terms)


# ── inferred hierarchy ────────────────────────────────────────────────────────

_OWL_NOTHING = "http://www.w3.org/2002/07/owl#Nothing"


class InferredParents:
    """Direct parents of a class in a classification.

    Equivalent classes are each other's superclasses, so "drop a parent that is an
    ancestor of another parent" would drop all of them and leave their children
    without a parent. They count as one position in the hierarchy instead: none
    hides another, and none is a parent of another unless that link was asserted.
    """

    def __init__(self, direct_superclasses: dict[str, list[str]],
                 superclasses: dict[str, list[str]]):
        self._direct = direct_superclasses
        self._all = superclasses
        self._sets: dict[str, frozenset[str]] = {}

    def _inferred(self, cls: str) -> frozenset[str]:
        found = self._sets.get(cls)
        if found is None:
            found = self._sets[cls] = frozenset(self._all.get(cls, ()))
        return found

    def is_below(self, cls: str, other: str) -> bool:
        """`other` is a superclass of `cls`, asserted or inferred."""
        return other in self._inferred(cls) or other in self._direct.get(cls, ())

    def nearest(self, candidates) -> list[str]:
        """Drop each candidate that is strictly above another one."""
        return [p for p in candidates
                if not any(p in self._inferred(q) and not self.is_below(p, q)
                           for q in candidates if q != p)]

    def of(self, cls: str) -> list[str]:
        # owl:Thing says nothing about the position, so a class stated only under it
        # is placed by what was inferred.
        stated = [p for p in self._direct.get(cls, ()) if p != _OWL_THING]
        return stated or self.nearest_inferred(cls)

    def nearest_inferred(self, cls: str, among=None) -> list[str]:
        """Nearest inferred superclasses of `cls`, only those in `among` if given."""
        found = self.nearest([p for p in self._all.get(cls, ())
                              if p != _OWL_THING and (among is None or p in among)
                              and not self.is_below(p, cls)])
        # `nearest` sees inferred links only; drop what is above through a stated one.
        return [p for p in found
                if not any(self.is_below(q, p) and not self.is_below(p, q)
                           for q in found if q != p)]


def _top_loops(parents_of: dict[str, list[str]]) -> list[list[str]]:
    """Groups of classes that are each other's ancestors and have no parent outside.

    Nothing leads to such a group from the top of the tree, so it would be hidden
    with everything below it. Tarjan's algorithm, iterative so that a deep hierarchy
    cannot exhaust the stack; every class in `parents_of` is visited once.
    """
    order: dict[str, int] = {}
    low: dict[str, int] = {}
    group_of: dict[str, int] = {}
    path: list[str] = []
    loops: list[list[str]] = []
    groups = 0
    for start in parents_of:
        if start in order:
            continue
        order[start] = low[start] = len(order)
        path.append(start)
        work = [(start, iter(parents_of[start]))]
        while work:
            cls, todo = work[-1]
            for p in todo:
                if p not in order:
                    order[p] = low[p] = len(order)
                    path.append(p)
                    work.append((p, iter(parents_of.get(p, ()))))
                    break
                if p not in group_of:
                    low[cls] = min(low[cls], order[p])
            else:
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[cls])
                if low[cls] == order[cls]:
                    group = []
                    while not group or group[-1] != cls:
                        group.append(path.pop())
                        group_of[group[-1]] = groups
                    if len(group) > 1 and all(
                            group_of[p] == groups for c in group for p in parents_of.get(c, ())):
                        loops.append(sorted(group))
                    groups += 1
    return loops


def reduce_direct_inferred(
    direct_superclasses: dict[str, list[str]],
    superclasses: dict[str, list[str]],
    unsatisfiable,
    all_classes: set[str],
    declared_classes: set[str] | None = None,
) -> tuple[list[tuple[str, str, str]], set[str]]:
    """Reduce a classification to (direct inferred edges, root IRIs).

    Done once per reasoning run. Previously this ran on every /inferred-children
    request, after fetching and parsing the whole classification — 16 s to
    return two terms on DRON.

    Conventions preserved from that implementation:
      * owl:Thing is never a parent; every class subclasses it, so keeping it
        would leave the tree with no roots.
      * An unsatisfiable class gets owl:Nothing as its direct parent, the
        Protégé "broken corner", and so is not a root.
      * owl:Nothing is not itself recorded as a root — the read surfaces it only
        when something actually hangs beneath it.
      * A class absent from both maps is still a root: EL reasoners omit classes
        with no non-trivial subsumptions, and those are exactly the top-level
        classes with no subclasses.
      * Classes stated to be below each other are equivalent. If none of them has a
        parent outside the group, they are placed side by side like other equivalent
        classes: below the parent inferred for them, or else as roots.

    `declared_classes`, when given, is the set of classes actually declared in
    the ontology (owl:Class / rdfs:Class) — the only classes that are navigable
    tree nodes, since the inferred-root read INNER JOINs entity_index. Then:
      * External, reference-only classes (a foreign superclass such as
        opencyc:Event, or the external side of an owl:equivalentClass the
        reasoner chose as representative) are never emitted as roots or nodes.
        Left in, such a class becomes an inferred root that renders as nothing
        and silently orphans its whole native subtree.
      * A native class whose inferred parents are all external is a root — the
        asserted tree already treats it that way. External parents are bypassed
        by lifting to the nearest *declared* ancestor, so a native→external→
        native chain reattaches under the native ancestor.
    The external inferred parents are not lost to users: the term page reads them
    straight from the live classification. When `declared_classes` is None,
    behaviour is unchanged (every class is a candidate node). See issue #180.
    """
    unsat = set(unsatisfiable or ())
    parents_of: dict[str, list[str]] = {}

    inferred_parents = InferredParents(direct_superclasses, superclasses)

    for cls in sorted(all_classes):
        if cls == _OWL_NOTHING:
            continue
        # External, reference-only classes are not navigable tree nodes.
        if declared_classes is not None and cls not in declared_classes:
            continue
        parents = inferred_parents.of(cls)

        if declared_classes is not None:
            # Keep declared parents; bypass each external parent by lifting to
            # its nearest declared ancestor(s), then reduce to nearest overall.
            # Exclude `cls` itself: an equivalence A≡B(external) surfaces as
            # B ⊑ A in the classification, so lifting A's external parent B would
            # otherwise re-add A as its own parent and wrongly demote it.
            lifted: set[str] = set()
            for p in parents:
                if p == cls:
                    continue
                if p in declared_classes:
                    lifted.add(p)
                else:
                    lifted.update(
                        a for a in (*superclasses.get(p, ()), *direct_superclasses.get(p, ()))
                        if a != _OWL_THING and a != cls and a in declared_classes
                        and not inferred_parents.is_below(a, cls)
                    )
            # External parents that lead nowhere must not hide an inferred parent.
            parents = (inferred_parents.nearest(lifted)
                       or inferred_parents.nearest_inferred(cls, among=declared_classes))

        if cls in unsat and _OWL_NOTHING not in parents:
            parents.append(_OWL_NOTHING)

        parents_of[cls] = parents

    for loop in _top_loops(parents_of):
        above = {p for c in loop
                 for p in inferred_parents.nearest_inferred(c, among=declared_classes)}
        for c in loop:
            parents_of[c] = sorted(above.difference(loop))
    # A parent placed above a loop can itself lead back to it if the classification
    # is incomplete. Those loops go to the top.
    for loop in _top_loops(parents_of):
        for c in loop:
            parents_of[c] = []

    edges = [(c, p, INFERRED_KIND) for c, parents in parents_of.items() for p in parents]
    return edges, {c for c, parents in parents_of.items() if not parents}


async def replace_inferred_roots(db: AsyncSession, version_id: str, iris) -> int:
    """Make this version's inferred-root set exactly `iris`."""
    await db.execute(
        text("DELETE FROM inferred_root WHERE version_id = :v"), {"v": version_id}
    )
    rows = sorted(iris)
    if rows:
        await db.execute(
            text("INSERT INTO inferred_root (version_id, iri) VALUES (:v, :iri)"),
            [{"v": version_id, "iri": i} for i in rows],
        )
    await db.commit()
    return len(rows)


async def has_materialised_inferred(db: AsyncSession, version_id: str) -> bool:
    """Whether reasoning has written this version's inferred tree.

    Roots count as well as edges: when no class is below another, the tree is a
    flat list of roots with no edges at all.

    Absence means "not reasoned, or reasoned before this shipped" — the caller
    falls back rather than showing an empty inferred tree.
    """
    found = (await db.execute(
        text("SELECT 1 WHERE EXISTS (SELECT 1 FROM hierarchy_edge"
             " WHERE version_id = :v AND kind = :k)"
             " OR EXISTS (SELECT 1 FROM inferred_root WHERE version_id = :v)"),
        {"v": version_id, "k": INFERRED_KIND},
    )).scalar()
    return found is not None


async def fetch_inferred_children(
    db: AsyncSession, version_id: str, parent: str, *,
    hide_obsolete: bool, limit: int, offset: int, lang: str | None = None,
) -> tuple[list[dict], bool]:
    """One page of the direct inferred children of `parent`, and whether more follow."""
    obsolete_sql = "AND e.deprecated = false" if hide_obsolete else ""
    rows = (await db.execute(text(f"""
        SELECT e.iri, e.primary_label, e.primary_lang, e.labels, e.source,
               EXISTS (
                   SELECT 1 FROM hierarchy_edge c
                   WHERE c.version_id = h.version_id AND c.kind = h.kind
                     AND c.parent = h.child
               ) AS has_children
        FROM hierarchy_edge h
        JOIN entity_index e
          ON e.version_id = h.version_id AND e.iri = h.child
        WHERE h.version_id = :v AND h.kind = :kind AND h.parent = :parent
          AND e.type = 'class'
          {obsolete_sql}
        ORDER BY lower(e.primary_label), e.iri
        LIMIT :limit OFFSET :offset
    """), {"v": version_id, "kind": INFERRED_KIND, "parent": parent,
           "limit": limit + 1, "offset": offset})).all()
    return _rows_to_terms(rows[:limit], lang), len(rows) > limit


async def fetch_inferred_roots(
    db: AsyncSession, version_id: str, *,
    hide_obsolete: bool, limit: int, offset: int, lang: str | None = None,
) -> tuple[list[dict], bool]:
    """One page of the inferred tree's top level, and whether more follow.

    owl:Nothing is prepended when anything is unsatisfiable, so the broken
    classes are reachable from the root — it is a synthetic node, derived from
    the edges rather than stored as a root. It comes on top of `limit`.
    """
    obsolete_sql = "AND e.deprecated = false" if hide_obsolete else ""
    rows = (await db.execute(text(f"""
        SELECT e.iri, e.primary_label, e.primary_lang, e.labels, e.source,
               EXISTS (
                   SELECT 1 FROM hierarchy_edge c
                   WHERE c.version_id = r.version_id AND c.kind = :kind
                     AND c.parent = e.iri
               ) AS has_children
        FROM inferred_root r
        JOIN entity_index e
          ON e.version_id = r.version_id AND e.iri = r.iri
        WHERE r.version_id = :v
          AND e.type = 'class'
          {obsolete_sql}
        ORDER BY lower(e.primary_label), e.iri
        LIMIT :limit OFFSET :offset
    """), {"v": version_id, "kind": INFERRED_KIND,
           "limit": limit + 1, "offset": offset})).all()
    roots = _rows_to_terms(rows[:limit], lang)

    if offset == 0:
        unsat = (await db.execute(
            text("SELECT 1 FROM hierarchy_edge WHERE version_id = :v AND kind = :k "
                 "AND parent = :n LIMIT 1"),
            {"v": version_id, "k": INFERRED_KIND, "n": _OWL_NOTHING},
        )).scalar()
        if unsat is not None:
            roots.insert(0, {"iri": _OWL_NOTHING, "label": "Nothing",
                             "lang": None, "has_children": True, "source": ""})
    return roots, len(rows) > limit


# ── individuals ───────────────────────────────────────────────────────────────

async def has_individual_index(db: AsyncSession, version_id: str) -> bool:
    """Whether this version has individuals mirrored into entity_index.

    Gates the SQL listing. A version indexed before is_individual existed — or
    before the individual cap was raised — has no flagged rows, which is
    indistinguishable from an ontology with no individuals, so the caller falls
    back to Oxigraph rather than reporting an empty tab.
    """
    found = (await db.execute(
        text("SELECT 1 FROM entity_index WHERE version_id = :v AND is_individual LIMIT 1"),
        {"v": version_id},
    )).scalar()
    return found is not None


async def fetch_individuals(
    db: AsyncSession, version_id: str, *,
    hide_obsolete: bool, limit: int, offset: int, lang: str | None = None,
) -> list[dict]:
    """Named individuals as a flat, paginated list.

    Not a hierarchy, but it was the last entity type still answered from
    Oxigraph, by a query that joined labels and sorted the entire set before
    applying LIMIT. That is invisible on an ontology with 19 individuals and
    costs 14 s at 771k — the same shape that made class roots slow. entity_index
    already holds individuals with their labels, so the listing is an indexed
    read like every other tab.

    Filtered on is_individual rather than type='individual', so punned
    Class/NamedIndividual entities are listed here as well as in the class
    tree — matching what the Oxigraph query returned.

    has_children is always False: individuals are leaves in this tree.
    """
    obsolete_sql = "AND deprecated = false" if hide_obsolete else ""
    rows = (await db.execute(text(f"""
        SELECT iri, primary_label, primary_lang, labels, source,
               false AS has_children
        FROM entity_index
        WHERE version_id = :v
          AND is_individual
          {obsolete_sql}
        ORDER BY lower(primary_label), iri
        LIMIT :limit OFFSET :offset
    """), {"v": version_id, "limit": limit, "offset": offset})).all()
    return _rows_to_terms(rows, lang)
