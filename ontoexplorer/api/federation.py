"""Federation API: the catalogues overview behind the /ontologies Sources tab.

``GET /api/v1/federation/catalogues`` returns a directory of the local catalogue
plus every configured federated peer, each with a cached health probe and artefact
count (see :mod:`ontoexplorer.modules.federation.catalogues`). The local artefact
count reuses the MOD-API "ready ontologies" count so every card means the same
thing — the published artefacts a catalogue exposes to federation.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from ontoexplorer.api.mod import _ready_ontologies_with_latest
from ontoexplorer.database import get_db
from ontoexplorer.modules.federation.catalogues import catalogues_overview

router = APIRouter(prefix="/api/v1/federation", tags=["federation"])


@router.get(
    "/catalogues",
    summary="Federated catalogues overview (local + peers, with health and counts)",
)
async def federation_catalogues(db: AsyncSession = Depends(get_db)):
    """Directory of the local catalogue and every configured federated peer.

    The local card's ``total`` is this instance's published-artefact count (the
    same set its own MOD-API exposes). Each peer card carries a cached health probe
    (``status``/``took_ms``/``checked_at``) and the peer's ``hydra:totalItems``.
    Never fails on a peer — an unreachable peer is reported, not an error.
    """
    _pairs, local_total = await _ready_ontologies_with_latest(db, page=1, page_size=1)
    return await catalogues_overview(local_total)
