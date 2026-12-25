"""Partial results and undetermined consistency checks are flagged on the version."""

import uuid
from unittest.mock import AsyncMock, patch

import pyoxigraph
import pytest

from ontoexplorer.models.db import Ontology, OntologyVersion
from ontoexplorer.modules.jobs import tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("result, expected", [
    ({"complete": False, "repairs": {"x": 2}}, {"x": 2, "partial": 1}),
    ({"complete": True}, {}),
    ({"complete": True, "consistency_undetermined": True}, {"consistency_undetermined": 1}),
    ({"consistency_undetermined": False}, {}),
    ({}, {}),  # older reasoner builds do not report completeness
])
async def test_partial_result_is_flagged(db_session, result, expected):
    tag = uuid.uuid4().hex
    ont = Ontology(iri=f"http://example.org/partial-{tag}.owl")
    db_session.add(ont)
    await db_session.flush()
    ver = OntologyVersion(ontology_id=ont.id, minio_key="k", sha256=tag,
                          format="turtle", status="ready", reasoner="rustdl")
    db_session.add(ver)
    await db_session.commit()

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"superclasses": {}, **result}

    with patch("ontoexplorer.clients.reasoning.classify_v2", new=AsyncMock()), \
         patch("ontoexplorer.clients.oxigraph.get_store", return_value=pyoxigraph.Store()), \
         patch("httpx.AsyncClient.get", new=AsyncMock(return_value=_Resp())):
        await tasks._run_reasoning(db_session, ver.id)
    await db_session.refresh(ver)
    assert ver.reason_repairs == expected
