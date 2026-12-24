"""A reason job that keeps killing its worker must not be redelivered forever, and
the asserted graph reaches the reasoner without being rebuilt in rdflib."""

import re
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pyoxigraph
import pytest
from sqlalchemy import select

from ontoexplorer.clients.oxigraph import _HttpStoreProxy, fetch_graph_ntriples, graph_iri
from ontoexplorer.clients.reasoning import ReasoningFailed
from ontoexplorer.models.db import Job, Ontology, OntologyVersion
from ontoexplorer.modules.jobs import tasks


async def _version(db, history):
    """A version whose past reason jobs are `history`, oldest first."""
    tag = uuid.uuid4().hex
    ont = Ontology(iri=f"http://example.org/interrupted-{tag}.owl")
    db.add(ont)
    await db.flush()
    ver = OntologyVersion(ontology_id=ont.id, minio_key="k", sha256=tag,
                          format="turtle", status="ready", reasoner="rustdl")
    db.add(ver)
    await db.flush()
    start = datetime.now(UTC) - timedelta(days=len(history) + 1)
    for n, status in enumerate(history):
        db.add(Job(id=f"past-{tag}-{n}", version_id=ver.id, type="reason", status=status,
                   error=tasks.INTERRUPTED_ERROR if status == "failed" else None,
                   created_at=start + timedelta(days=n)))
    await db.commit()
    return ver.id


@pytest.mark.asyncio
@pytest.mark.parametrize("history, redelivered, runs", [
    (["failed", "failed"], True, False),
    (["failed"], True, True),                      # one restart, e.g. a deploy: recover
    (["failed", "failed"], False, True),           # a new request always runs
    (["failed", "failed", "done"], True, True),    # a success clears the history
])
async def test_redelivered_job_stops_after_repeated_interruptions(
        db_session, history, redelivered, runs):
    version_id = await _version(db_session, history)
    with patch.object(tasks, "_reason_and_persist",
                      new=AsyncMock(return_value={"inferred_count": 0})) as body:
        if runs:
            await tasks._run_reasoning(db_session, version_id, redelivered=redelivered)
        else:
            with pytest.raises(ReasoningFailed, match="Not retried"):
                await tasks._run_reasoning(db_session, version_id, redelivered=redelivered)
    assert body.await_count == int(runs)
    if not runs:
        job = (await db_session.execute(select(Job).where(
            Job.version_id == version_id, Job.id.not_like("past-%")))).scalar_one()
        await db_session.refresh(job)
        assert job.status == "failed"
        assert "Not retried" in job.error


@pytest.mark.parametrize("flag", [True, False])
def test_task_passes_the_brokers_redelivered_flag(flag):
    run = AsyncMock(return_value={"inferred_count": 0})
    task = tasks.reason_ontology
    task.push_request(delivery_info={"redelivered": flag})
    try:
        with patch.object(tasks, "_run_reasoning", new=run):
            task.run("v1")
    finally:
        task.pop_request()
    assert run.await_args.kwargs["redelivered"] is flag


NT = '<http://e/a> <http://e/p> "caf\u00e9 \\"q\\"\\n"@fr .\n<http://e/a> <http://e/q> _:b0 .\n'


def test_fetch_graph_ntriples_embedded_store():
    store = pyoxigraph.Store()
    target = pyoxigraph.NamedNode(graph_iri("o", "v"))
    store.load(NT.encode(), format=pyoxigraph.RdfFormat.N_TRIPLES, to_graph=target)
    store.add(pyoxigraph.Quad(target, target, target, pyoxigraph.NamedNode("http://other")))
    with patch("ontoexplorer.clients.oxigraph.get_store", return_value=store):
        # pyoxigraph relabels blank nodes on load, so compare up to the label.
        got = sorted(re.sub(r"_:\w+", "_:b0", fetch_graph_ntriples("o", "v")).splitlines())
        assert got == sorted(NT.splitlines())
        assert fetch_graph_ntriples("o", "missing") == ""


def test_fetch_graph_ntriples_http_store():
    with patch("ontoexplorer.clients.oxigraph.get_store",
               return_value=_HttpStoreProxy("http://ox:7878/")), \
         patch("ontoexplorer.clients.oxigraph._http_fetch_graph",
               return_value=NT.encode()) as fetch:
        assert fetch_graph_ntriples("o", "v") == NT
    fetch.assert_called_once_with("http://ox:7878", graph_iri("o", "v"))


def test_fetch_graph_ntriples_keeps_owl_restrictions():
    """Blank-node structure must survive, or restrictions would reach the reasoner broken."""
    import rdflib
    from rdflib.compare import isomorphic

    turtle = """
        @prefix : <http://e/> . @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        :A rdfs:subClassOf [ a owl:Restriction ; owl:onProperty :p ; owl:someValuesFrom :B ] ,
            [ a owl:Class ; owl:intersectionOf ( :B [ a owl:Restriction ;
              owl:onProperty :q ; owl:allValuesFrom :C ] ) ] .
    """
    store = pyoxigraph.Store()
    store.load(turtle.encode(), format=pyoxigraph.RdfFormat.TURTLE,
               to_graph=pyoxigraph.NamedNode(graph_iri("o", "v")))
    with patch("ontoexplorer.clients.oxigraph.get_store", return_value=store):
        got = rdflib.Graph().parse(data=fetch_graph_ntriples("o", "v"), format="nt")
    assert isomorphic(got, rdflib.Graph().parse(data=turtle, format="turtle"))
