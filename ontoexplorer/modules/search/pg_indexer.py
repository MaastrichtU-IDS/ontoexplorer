"""Populate the Postgres `entity_index` table — the authoritative search index.

`indexer.build_index` owns the heavy SPARQL → label/synonym/definition assembly and
hands its in-memory output straight to `populate_entity_index`, which projects a
slim per-entity row into Postgres so /search runs as one SQL query with real
tsvector ranking and trigram fuzzy matching. (Before #242 Workstream B this read
the records back out of the Redis search index; that index is gone.)
"""
from __future__ import annotations

import json
import logging
import re

from sqlalchemy import insert, text

from ontoexplorer.models.db import EntityIndex
from ontoexplorer.modules.hierarchy.edges import root_iris
from ontoexplorer.modules.search.lang import canonical_lang
from ontoexplorer.modules.search.indexer import normalise_label


# Insert a space at every camelCase boundary: `aB → a B` and `XMLP → XML P`.
# Also splits snake_case and kebab-case. Critical because Postgres's `simple`
# tokenizer treats `PizzaSauce` as a single lexeme `pizzasauce`, which makes
# queries like `pizza sauce` fail to match it. By splitting before tsvector
# generation, the same label tokenizes as `pizza` + `sauce`.
_CAMEL_BOUNDARY_1 = re.compile(r"([a-z0-9])([A-Z])")  # aB
_CAMEL_BOUNDARY_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")  # XMLP → XML P


def split_compound_labels(s: str) -> str:
    """Split camelCase / snake_case / kebab-case so tsvector & LIKE-prefix work.

    Examples:
        PizzaSauce            → Pizza Sauce
        pizza_sauce           → pizza sauce
        G-protein-coupled     → G protein coupled
        RNAPolymerase         → RNA Polymerase
    """
    if not s:
        return s
    s = _CAMEL_BOUNDARY_1.sub(r"\1 \2", s)
    s = _CAMEL_BOUNDARY_2.sub(r"\1 \2", s)
    s = s.replace("_", " ").replace("-", " ")
    return s

logger = logging.getLogger(__name__)

_ENTITY_TYPES = ("class", "object_property", "data_property", "annotation_property", "individual")


def _build_search_text(entity: dict) -> str:
    """Concatenate every label + synonym for tsvector indexing.

    Each piece is also passed through split_compound_labels so camelCase /
    snake_case labels (`PizzaSauce`, `pizza_sauce`) tokenize as separate words
    in the tsvector. Both the raw and decamelized forms go in so the user can
    still match by the original spelling via prefix lookup.
    """
    parts: list[str] = []

    def _add(val: str) -> None:
        if not val:
            return
        if val not in parts:
            parts.append(val)
        decam = split_compound_labels(val)
        if decam != val and decam not in parts:
            parts.append(decam)

    _add(entity.get("primary_label") or entity.get("label") or "")
    _add(entity.get("short", ""))

    for field in ("labels", "synonyms"):
        raw = entity.get(field, "[]")
        try:
            items = json.loads(raw) if raw else []
        except (json.JSONDecodeError, ValueError):
            continue
        for item in items:
            _add(item.get("value", ""))

    return " ".join(parts)


async def populate_entity_index(
    session, version_id: str, ontology_id: str,
    edges: list[tuple[str, str, str]] | None = None,
    *,
    entities_in: dict,
    deprecated_in: set,
    individuals_in: set,
) -> int:
    """Populate the `entity_index` table for *version_id*.

    Deletes existing rows for the version first, then bulk-inserts. Returns the number
    of rows written. Safe to re-run; uses a single transaction.

    The per-entity records come straight from `build_index`'s in-memory output
    (#242 Workstream B — the exact hash dicts + sets it just built). `deprecated_in`
    lets the SQL-backed tree honour hide_obsolete; `individuals_in` is independent of
    `type` so a punned Class/NamedIndividual still lists as an individual.
    """
    deprecated = deprecated_in
    individuals = individuals_in

    # Stored so that the tree can filter on a flag: the anti-join against the edges
    # is one the planner handles badly. Without edges, everything is a root.
    roots = root_iris(edges or (), {
        iri: entity.get("type", "class") for iri, entity in entities_in.items() if entity})

    def _iter_entities():
        yield from entities_in.items()

    rows: list[dict] = []
    for iri, entity in _iter_entities():
        if not entity:
            continue

        primary_label = entity.get("primary_label") or entity.get("label") or entity.get("short", "")
        # lang -> label, untagged under "". Lets the SQL-backed tree answer a
        # language-specific request instead of falling back to Oxigraph, and
        # lets it report which language each label is in. Later entries win, so
        # an entity with two labels in one language keeps the last.
        try:
            _label_entries = json.loads(entity.get("labels") or "[]")
        except ValueError:
            _label_entries = []
        # Keyed by primary subtag: requests carry canonical tags ("en") while
        # ontologies label with regional ones ("en-GB"), and /languages already
        # collapses them. Without this, asking for English on a class labelled
        # only en-GB fell through to whatever language sorted first.
        labels_by_lang = {
            canonical_lang(e.get("lang") or ""): e.get("value")
            for e in _label_entries if e.get("value")
        }
        primary_lang = next(
            (lg for lg, v in labels_by_lang.items() if v == primary_label and lg),
            None,
        ) or None
        # Decamelize so `PizzaSauce` matches query `pizza sauce` via the fast
        # prefix tier. Both display label and original-spelling search are
        # preserved (search_text still includes the original form).
        primary_label_norm = normalise_label(split_compound_labels(primary_label))
        search_text = _build_search_text(entity)

        # Mirror synonyms + definitions from the Redis hash into entity_index (#242
        # Stage 0). Stored as JSON lists; malformed/missing -> [].
        try:
            synonyms = json.loads(entity.get("synonyms") or "[]")
        except ValueError:
            synonyms = []
        try:
            definitions = json.loads(entity.get("definitions") or "[]")
        except ValueError:
            definitions = []
        # rdf:type classes for an individual, mirrored from the Redis hash (#242
        # Stage 1 PR 5). Only individuals carry it; everything else -> [].
        try:
            types = json.loads(entity.get("types") or "[]")
        except ValueError:
            types = []

        rows.append({
            "version_id": version_id,
            "iri": iri,
            "ontology_id": ontology_id,
            "type": entity.get("type", "class"),
            "primary_label": primary_label,
            "primary_label_norm": primary_label_norm,
            "short": entity.get("short", ""),
            "source": entity.get("source") or None,
            "search_text": search_text,
            "deprecated": iri in deprecated,
            "is_root": iri in roots,
            "is_individual": iri in individuals,
            "labels": labels_by_lang,
            "primary_lang": primary_lang,
            "synonyms": synonyms,
            "definitions": definitions,
            "types": types,
        })

    # Clear any prior rows for this version, then bulk insert.
    await session.execute(
        text("DELETE FROM entity_index WHERE version_id = :vid"),
        {"vid": version_id},
    )

    if rows:
        # Core insert() (not text()) so SQLAlchemy 2.x insertmanyvalues batches the
        # rows into a few multi-row INSERTs. A text() executemany round-trips
        # per-row, which is network-bound: ~0.9s locally but ~49s on dev for an 8k
        # ontology (worker→postgres RTT × rows) — the dominant entity_index cost
        # (#185). Batching cuts it to a handful of round-trips. `labels` is passed
        # as a dict; the JSON/JSONB column handles serialization (SQLite + PG).
        await session.execute(insert(EntityIndex), rows)

    await session.commit()
    logger.info("entity_index populated", extra={"version_id": version_id, "rows": len(rows)})
    return len(rows)


def populate_entity_index_sync(
    version_id: str, ontology_id: str,
    edges: list[tuple[str, str, str]] | None = None,
    *,
    entities_in: dict,
    deprecated_in: set,
    individuals_in: set,
) -> int:
    """Synchronous wrapper for use inside Celery tasks."""
    import asyncio

    from ontoexplorer.database import make_celery_db_session

    async def _run() -> int:
        async with make_celery_db_session()() as session:
            return await populate_entity_index(
                session, version_id, ontology_id, edges,
                entities_in=entities_in, deprecated_in=deprecated_in,
                individuals_in=individuals_in)

    return asyncio.run(_run())
