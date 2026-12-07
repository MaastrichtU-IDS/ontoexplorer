"""Pipeline-stage status: done-flags + timestamps derive correctly, on SQLite.

Uses flush() (not commit()) so nothing persists into the shared session-scoped
test DB, and asserts relative to its own ontologies (other tests may have left
committed rows), so it is order-independent in the full suite.
"""
import datetime as dt


async def test_version_pipeline_and_coverage(db_session):
    from ontoexplorer.models.db import Job, Ontology, OntologyVersion
    from ontoexplorer.modules.pipeline.status import coverage, version_pipeline

    # Ontology A: a ready version with a done reason job (reasoned, not the rest).
    oa = Ontology(iri="http://x/pipe-a.owl", shortname="pipe-aaa")
    db_session.add(oa)
    await db_session.flush()
    va = OntologyVersion(ontology_id=oa.id, minio_key="a", sha256="pipe-sa",
                         format="turtle", status="ready")
    db_session.add(va)
    await db_session.flush()
    db_session.add(Job(version_id=va.id, type="reason", status="done",
                       finished_at=dt.datetime(2026, 1, 2, 3, 4, tzinfo=dt.timezone.utc)))

    # Ontology B: a bare ingested version (only ingested).
    ob = Ontology(iri="http://x/pipe-b.owl", shortname="pipe-bbb")
    db_session.add(ob)
    await db_session.flush()
    vb = OntologyVersion(ontology_id=ob.id, minio_key="b", sha256="pipe-sb",
                         format="turtle", status="ingested")
    db_session.add(vb)
    await db_session.flush()

    pa = await version_pipeline(db_session, va.id)
    assert pa["ingested"]["done"] is True and pa["ingested"]["at"]
    assert pa["reasoned"]["done"] is True and pa["reasoned"]["at"].startswith("2026-01-02")
    assert pa["indexed"]["done"] is False and pa["indexed"]["at"] is None
    assert pa["profiled"]["done"] is False and pa["embedded"]["done"] is False

    cov = await coverage(db_session)
    by_id = {r["ontology_id"]: r for r in cov["ontologies"]}
    assert by_id[oa.id]["stages"] == {"ingested": True, "indexed": False,
                                      "profiled": False, "reasoned": True, "embedded": False}
    assert by_id[ob.id]["stages"]["reasoned"] is False
    # Counts aggregate every ontology in the DB; assert our contributions are present.
    assert cov["counts"]["reasoned"]["done"] >= 1
    assert cov["counts"]["indexed"]["missing"] >= 2


async def test_reasoned_stage_surfaces_profile_block(db_session):
    """A version that isn't reasoned AND whose OWL profile is uncomputable surfaces
    WHY on the reasoned stage: the strict reader that fails the profile is the same
    horned-owl reader the reasoner uses, so the profile category is an honest cause.
    Only attached when NOT reasoned; a version that reasoned anyway shows nothing."""
    from ontoexplorer.models.db import Job, Ontology, OntologyVersion
    from ontoexplorer.modules.pipeline.status import reasoning_blocked, version_pipeline

    o = Ontology(iri="http://x/blocked.owl", shortname="blocked-x")
    db_session.add(o)
    await db_session.flush()
    # (1) unreasoned + uncomputable profile → blocked reason surfaced.
    v_blocked = OntologyVersion(
        ontology_id=o.id, minio_key="b", sha256="blk-b", format="turtle", status="ready",
        owl_profile={"profiles_unavailable": True, "profiles_error_category": "property_kind",
                     "profiles_error_detail": "foo ≡ bar: cannot type property"})
    # (2) reasoned despite an uncomputable profile → NO blocked reason.
    v_ok = OntologyVersion(
        ontology_id=o.id, minio_key="k", sha256="blk-k", format="turtle", status="ready",
        owl_profile={"profiles_unavailable": True, "profiles_error_category": "property_kind"})
    # (3) unreasoned but profile computable → NO blocked reason.
    v_plain = OntologyVersion(
        ontology_id=o.id, minio_key="p", sha256="blk-p", format="turtle", status="ready",
        owl_profile={"language": {"tier": "owl"}})
    db_session.add_all([v_blocked, v_ok, v_plain])
    await db_session.flush()
    db_session.add(Job(version_id=v_ok.id, type="reason", status="done"))
    await db_session.flush()

    pb = await version_pipeline(db_session, v_blocked.id)
    assert pb["reasoned"]["done"] is False
    assert pb["reasoned"]["blocked"] == {
        "category": "property_kind", "detail": "foo ≡ bar: cannot type property"}

    pk = await version_pipeline(db_session, v_ok.id)
    assert pk["reasoned"]["done"] is True
    assert "blocked" not in pk["reasoned"]

    pp = await version_pipeline(db_session, v_plain.id)
    assert pp["reasoned"]["done"] is False
    assert "blocked" not in pp["reasoned"]

    # Pure helper: reasoned-done short-circuits; no category → None; JSON string parses.
    assert reasoning_blocked({"profiles_unavailable": True,
                              "profiles_error_category": "x"}, True) is None
    assert reasoning_blocked({"profiles_unavailable": True}, False) is None
    assert reasoning_blocked(
        '{"profiles_unavailable": true, "profiles_error_category": "rdf_syntax"}',
        False) == {"category": "rdf_syntax"}


async def test_reasoned_version_ids(db_session):
    """reasoned_version_ids returns exactly the versions with a done reason job —
    the durable 'classified for MOS' signal (inferred closure persisted in Oxigraph),
    independent of the reasoner cache TTL."""
    import datetime as _dt
    from ontoexplorer.models.db import Job, Ontology, OntologyVersion
    from ontoexplorer.modules.pipeline.status import reasoned_version_ids

    o = Ontology(iri="http://x/reasoned.owl", shortname="reasoned-x")
    db_session.add(o)
    await db_session.flush()
    v_reasoned = OntologyVersion(ontology_id=o.id, minio_key="r", sha256="rid-r",
                                 format="turtle", status="ready")
    v_unreasoned = OntologyVersion(ontology_id=o.id, minio_key="u", sha256="rid-u",
                                   format="turtle", status="ready")
    db_session.add_all([v_reasoned, v_unreasoned])
    await db_session.flush()
    db_session.add(Job(version_id=v_reasoned.id, type="reason", status="done",
                       finished_at=_dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc)))
    # A reason job that is NOT done must not count.
    db_session.add(Job(version_id=v_unreasoned.id, type="reason", status="running"))
    await db_session.flush()

    got = await reasoned_version_ids(db_session, [str(v_reasoned.id), str(v_unreasoned.id)])
    assert str(v_reasoned.id) in got
    assert str(v_unreasoned.id) not in got
    assert await reasoned_version_ids(db_session, []) == set()
