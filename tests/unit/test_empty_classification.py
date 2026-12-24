"""A run that infers nothing replaces the links of an earlier run, and an
all-unsatisfiable result is flagged on the version."""

import uuid
from unittest.mock import AsyncMock, patch

import pyoxigraph
import pytest

from ontoexplorer.clients.oxigraph import graph_iri
from ontoexplorer.models.db import Ontology, OntologyVersion
from ontoexplorer.modules.jobs import tasks

A, B = "http://e/A", "http://e/B"


@pytest.mark.asyncio
@pytest.mark.parametrize("result, links, repairs", [
    ({"superclasses": {A: [B]}, "class_count": 2, "unsatisfiable": []}, 1, {}),
    ({"superclasses": {}, "class_count": 2, "unsatisfiable": []}, 0, {}),
    ({"superclasses": {}, "class_count": 2, "unsatisfiable": [A]}, 0, {}),
    ({"superclasses": {}, "class_count": 2, "unsatisfiable": [A, B]}, 0,
     {"all_unsatisfiable": 1}),
    ({"superclasses": {}, "class_count": 0, "unsatisfiable": []}, 0, {}),
])
async def test_earlier_links_do_not_survive(db_session, result, links, repairs):
    tag = uuid.uuid4().hex
    ont = Ontology(iri=f"http://example.org/empty-{tag}.owl")
    db_session.add(ont)
    await db_session.flush()
    ver = OntologyVersion(ontology_id=ont.id, minio_key="k", sha256=tag,
                          format="turtle", status="ready", reasoner="rustdl")
    db_session.add(ver)
    await db_session.commit()

    store = pyoxigraph.Store()
    inferred = pyoxigraph.NamedNode(graph_iri(ont.id, ver.id, inferred=True))
    asserted = pyoxigraph.NamedNode(graph_iri(ont.id, ver.id))
    node = pyoxigraph.NamedNode("http://e/old")
    for graph in (inferred, asserted):
        store.add(pyoxigraph.Quad(node, node, node, graph))

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return result

    with patch("ontoexplorer.clients.reasoning.classify_v2", new=AsyncMock()), \
         patch("ontoexplorer.clients.oxigraph.get_store", return_value=store), \
         patch("httpx.AsyncClient.get", new=AsyncMock(return_value=_Resp())):
        await tasks._run_reasoning(db_session, ver.id)

    await db_session.refresh(ver)
    assert ver.reason_repairs == repairs
    stored = list(store.quads_for_pattern(None, None, None, inferred))
    assert len(stored) == links
    assert all(q.subject != node for q in stored)
    assert len(list(store.quads_for_pattern(None, None, None, asserted))) == 1
