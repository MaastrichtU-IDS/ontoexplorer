"""The navigation tree is built from the run's own result. It used to go through an
in-process cache, so a rerun within ten minutes rebuilt the previous tree."""

import uuid
from unittest.mock import AsyncMock, patch

import pyoxigraph
import pytest
from sqlalchemy import text

from ontoexplorer.clients import reasoning
from ontoexplorer.models.db import Ontology, OntologyVersion
from ontoexplorer.modules.jobs import tasks

TYPE = pyoxigraph.NamedNode("http://www.w3.org/1999/02/22-rdf-syntax-ns#type")
CLASS = pyoxigraph.NamedNode("http://www.w3.org/2002/07/owl#Class")


@pytest.mark.asyncio
async def test_second_run_replaces_the_tree(db_session):
    from ontoexplorer.clients.oxigraph import graph_iri

    tag = uuid.uuid4().hex
    ont = Ontology(iri=f"http://example.org/fresh-{tag}.owl")
    db_session.add(ont)
    await db_session.flush()
    ver = OntologyVersion(ontology_id=ont.id, minio_key="k", sha256=tag,
                          format="turtle", status="ready", reasoner="rustdl")
    db_session.add(ver)
    await db_session.commit()
    store = pyoxigraph.Store()
    for c in "ABC":
        store.add(pyoxigraph.Quad(pyoxigraph.NamedNode(f"http://e/{c}"), TYPE, CLASS,
                                  pyoxigraph.NamedNode(graph_iri(ont.id, ver.id))))

    async def run(parent):
        class _Resp:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"superclasses": {"http://e/A": [f"http://e/{parent}"]}}

        with patch("ontoexplorer.clients.reasoning.classify_v2", new=AsyncMock()), \
             patch("ontoexplorer.clients.oxigraph.get_store", return_value=store), \
             patch("httpx.AsyncClient.get", new=AsyncMock(return_value=_Resp())):
            await tasks._run_reasoning(db_session, ver.id)
        rows = await db_session.execute(text(
            "SELECT child, parent FROM hierarchy_edge WHERE version_id = :v AND kind = 'inferred'"),
            {"v": ver.id})
        return [tuple(r) for r in rows]

    assert await run("B") == [("http://e/A", "http://e/B")]
    assert await run("C") == [("http://e/A", "http://e/C")]
    assert ver.id not in reasoning._CLASSIFICATION_CACHE
