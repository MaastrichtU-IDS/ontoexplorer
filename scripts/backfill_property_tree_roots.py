#!/usr/bin/env python
"""One-shot backfill: unhide top-level object/data properties in the nav tree.

Some ontologies (e.g. SULO) assert ``?p rdfs:subPropertyOf owl:topObjectProperty``
on their top-level properties. Before the extract_edges fix those edges were
materialised into ``hierarchy_edge``, so the property marked ``is_root = false``
and dropped out of the object-property navigation panel entirely — its only
parent (owl:topObjectProperty) is a node the tree never renders. Classes never
hit this because owl:Thing was already dropped at extraction.

This fixes already-indexed versions without a full re-index:

  1. delete the stray ``kind='property'`` edges whose parent is
     owl:top{Object,Data}Property, and
  2. recompute ``entity_index.is_root`` for property entities that, after the
     delete, no longer appear as the child of any edge, and
  3. invalidate the (class) root cache for each touched version.

Idempotent and resumable: a second run finds no stray edges and touches nothing.
Reads/writes Postgres only (no Oxigraph, no RocksDB lock), so it runs from any pod:

    kubectl -n ontoexplorer-dev exec deploy/api -- \
        python scripts/backfill_property_tree_roots.py

    # pipe in without a release build:
    kubectl -n ontoexplorer-dev exec -i deploy/api -- \
        python - < scripts/backfill_property_tree_roots.py

Options:
    --dry-run   report affected versions and counts, change nothing
    --version-id ID   restrict to a single version
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from sqlalchemy import bindparam, text

from ontoexplorer.database import make_celery_db_session

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

# Inlined (not imported from modules.hierarchy.edges) so this one-off can run
# against a pod on the pre-fix image, before the code change is deployed.
PROPERTY_KIND = "property"
_PROP_TYPES = ["object_property", "data_property", "annotation_property"]


def _top_parent_sql(col: str) -> str:
    """Match owl:top{Object,Data}Property by local name, so the malformed www-less
    spelling (http://w3.org/2002/07/owl#topObjectProperty) is caught too."""
    return f"({col} LIKE '%#topObjectProperty' OR {col} LIKE '%#topDataProperty')"


async def _backfill(version_id: str | None, dry_run: bool) -> tuple[int, int, int]:
    Session = make_celery_db_session()

    # Which versions carry a stray top-property edge? (index scan; cheap)
    async with Session() as session:
        affected_stmt = text(
            "SELECT DISTINCT version_id FROM hierarchy_edge "
            f"WHERE kind = :kind AND {_top_parent_sql('parent')}"
            + (" AND version_id = :vid" if version_id else "")
        )
        params: dict = {"kind": PROPERTY_KIND}
        if version_id:
            params["vid"] = version_id
        affected = [r[0] for r in (await session.execute(affected_stmt, params)).all()]

    if not affected:
        log.info("nothing to backfill: no property->owl:top* edges remain")
        return 0, 0, 0
    log.info("%d version(s) carry stray top-property edges%s",
             len(affected), " (dry-run)" if dry_run else "")

    # Work one version at a time: each query hits a single entity_index partition
    # (hash-partitioned on version_id), which keeps it fast and avoids the
    # shared-memory blow-up a catalogue-wide IN-list + NOT EXISTS triggers.
    redis = None
    if not dry_run:
        try:
            from ontoexplorer.modules.search.indexer import _get_redis
            redis = _get_redis()
        except Exception as exc:  # cache is best-effort; TTL self-heals
            log.warning("root-cache invalidation unavailable: %s", exc)

    deleted = promoted = 0
    for i, vid in enumerate(affected, 1):
        async with Session() as session:
            if dry_run:
                n = (await session.execute(text(
                    "SELECT count(*) FROM entity_index e "
                    "WHERE e.version_id = :v AND e.is_root = false "
                    "  AND e.type IN :ptypes "
                    "  AND NOT EXISTS (SELECT 1 FROM hierarchy_edge h "
                    "    WHERE h.version_id = e.version_id AND h.child = e.iri "
                    f"      AND NOT (h.kind = :kind AND {_top_parent_sql('h.parent')}))"
                ).bindparams(bindparam("ptypes", expanding=True)),
                    {"v": vid, "ptypes": _PROP_TYPES, "kind": PROPERTY_KIND})).scalar_one()
                promoted += n
                continue

            d = (await session.execute(text(
                "DELETE FROM hierarchy_edge "
                f"WHERE version_id = :v AND kind = :kind AND {_top_parent_sql('parent')}"
            ), {"v": vid, "kind": PROPERTY_KIND})).rowcount
            p = (await session.execute(text(
                "UPDATE entity_index e SET is_root = true "
                "WHERE e.version_id = :v AND e.is_root = false "
                "  AND e.type IN :ptypes "
                "  AND NOT EXISTS (SELECT 1 FROM hierarchy_edge h "
                "    WHERE h.version_id = e.version_id AND h.child = e.iri)"
            ).bindparams(bindparam("ptypes", expanding=True)),
                {"v": vid, "ptypes": _PROP_TYPES})).rowcount
            await session.commit()
            deleted += d
            promoted += p

        if redis is not None:
            try:
                from ontoexplorer.modules.hierarchy.roots import invalidate_root_cache
                invalidate_root_cache(redis, vid)
            except Exception as exc:
                log.warning("  %s: cache invalidation skipped: %s", vid, exc)
        if i % 50 == 0:
            log.info("  ... %d/%d versions", i, len(affected))

    if dry_run:
        log.info("[dry-run] would unhide %d propertie(s) across %d version(s)",
                 promoted, len(affected))
    else:
        log.info("deleted %d stray edge(s); promoted %d propertie(s) to root across %d version(s)",
                 deleted, promoted, len(affected))
    return deleted, promoted, len(affected)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="report only, change nothing")
    ap.add_argument("--version-id", help="restrict to a single version")
    args = ap.parse_args()
    asyncio.run(_backfill(args.version_id, args.dry_run))
    return 0


if __name__ == "__main__":
    sys.exit(main())
