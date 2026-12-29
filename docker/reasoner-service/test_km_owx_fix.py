"""Tests for the km OWL/XML input preparation (km_owx_fix).

Covers the pure OWL/XML transforms (annotations stripped, built-in
declarations dropped, missing declarations injected), end-to-end km
classifications that fail without them, and the backend's strict-then-lenient
km run.
"""
from __future__ import annotations

import shutil
import xml.etree.ElementTree as ET

import pytest

import km_owx_fix as kof

ONTO = "http://ex/onto"
A = f"{ONTO}/A"
B = f"{ONTO}/B"
C = f"{ONTO}/C"
P = "http://ex/p"
IAO_NOTE = "http://purl.obolibrary.org/obo/IAO_0000116"
DC_DATE = "http://purl.org/dc/terms/date"
RDFS_SUB = "http://www.w3.org/2000/01/rdf-schema#subClassOf"
RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
OWL = "http://www.w3.org/2002/07/owl#"
XSD_DATE = "http://www.w3.org/2001/XMLSchema#date"


def _owx(body: str, attrs: str = "", head: str = "") -> str:
    return ('<?xml version="1.0"?>\n'
            f'<Ontology xmlns="{OWL}"{attrs}>{head}{body}</Ontology>')


def _root(owx: str):
    return ET.fromstring(owx)


# ── pure OWL/XML transforms (no RDF / km deps) ──────────────────────────────────

def test_finds_used_but_undeclared_entities_by_kind():
    owx = _owx(
        f'<SubClassOf><Class IRI="{A}"/>'
        f'<ObjectSomeValuesFrom><ObjectProperty IRI="{P}"/><Class IRI="{B}"/>'
        "</ObjectSomeValuesFrom></SubClassOf>"
        f'<DataPropertyAssertion><DataProperty IRI="{IAO_NOTE}"/>'
        f'<NamedIndividual IRI="{A}"/><Literal>note</Literal></DataPropertyAssertion>'
    )
    assert kof.undeclared_entities(_root(owx)) == sorted([
        ("Class", A), ("Class", B), ("DataProperty", IAO_NOTE), ("ObjectProperty", P),
    ])


def test_declared_builtin_and_individual_entities_are_not_reported():
    owx = _owx(
        f'<Declaration><Class IRI="{A}"/></Declaration>'
        f'<SubClassOf><Class IRI="{A}"/><Class IRI="{OWL}Thing"/></SubClassOf>'
        f'<ClassAssertion><Class IRI="{A}"/><NamedIndividual IRI="http://ex/i"/></ClassAssertion>'
    )
    assert kof.undeclared_entities(_root(owx)) == []


def test_declaration_must_match_kind():
    owx = _owx(
        f'<Declaration><Class IRI="{A}"/></Declaration>'
        f'<ObjectPropertyDomain><ObjectProperty IRI="{A}"/><Class IRI="{A}"/></ObjectPropertyDomain>'
    )
    assert kof.undeclared_entities(_root(owx)) == [("ObjectProperty", A)]


def test_abbreviated_iris_are_resolved_through_prefixes():
    owx = _owx(
        f'<SubClassOf><Class abbreviatedIRI="ex:A"/><Class IRI="{B}"/></SubClassOf>',
        head=f'<Prefix name="ex" IRI="{ONTO}/"/>'
             '<Declaration><Class abbreviatedIRI="ex:B"/></Declaration>',
    )
    assert kof.undeclared_entities(_root(owx)) == [("Class", A)]


def test_strip_removes_every_annotation_and_keeps_the_header():
    owx = _owx(
        f'<Annotation><AnnotationProperty IRI="{OWL}versionIRI"/><IRI>{ONTO}/1.0</IRI></Annotation>'
        f'<Declaration><Class IRI="{A}"/></Declaration>'
        f'<SubClassOf><Annotation><AnnotationProperty IRI="{RDFS_LABEL}"/><Literal>x</Literal></Annotation>'
        f'<Class IRI="{A}"/><Class IRI="{B}"/></SubClassOf>'
        f'<AnnotationAssertion><AnnotationProperty IRI="{DC_DATE}"/><IRI>{A}</IRI>'
        f'<Literal datatypeIRI="{XSD_DATE}">2025-06-02</Literal></AnnotationAssertion>'
        f'<SubAnnotationPropertyOf><AnnotationProperty IRI="{IAO_NOTE}"/>'
        f'<AnnotationProperty IRI="{RDFS_LABEL}"/></SubAnnotationPropertyOf>',
        attrs=f' ontologyIRI="{ONTO}" versionIRI="{ONTO}/1.0"',
    )
    root = _root(owx)
    assert kof.strip_annotations(root) == 4
    # km v2.1.1 no longer mangles IRIs under the ontology IRI (km #6).
    assert root.attrib == {"ontologyIRI": ONTO, "versionIRI": f"{ONTO}/1.0"}
    tags = [kof._local(e.tag) for e in root.iter()]
    for gone in ("Annotation", "AnnotationAssertion", "SubAnnotationPropertyOf", "Literal"):
        assert gone not in tags
    assert tags.count("SubClassOf") == 1  # the logical axiom itself survives


def test_drops_declarations_of_builtin_iris_only():
    owx = _owx(
        f'<Declaration><Datatype IRI="{XSD_DATE}"/></Declaration>'
        f'<Declaration><Class IRI="{OWL}Thing"/></Declaration>'
        f'<Declaration><Class IRI="{A}"/></Declaration>'
        f'<SubClassOf><Class IRI="{A}"/><Class IRI="{OWL}Thing"/></SubClassOf>'
    )
    root = _root(owx)
    assert kof.drop_builtin_declarations(root) == 2
    decls = [kof._resolve(next(iter(d)), {}) for d in root if kof._local(d.tag) == "Declaration"]
    assert decls == [A]
    assert sum(1 for e in root if kof._local(e.tag) == "SubClassOf") == 1


def test_prepare_injects_and_round_trips():
    owx = _owx(f'<SubClassOf><Class IRI="{A}"/><Class IRI="{B}"/></SubClassOf>',
               attrs=f' ontologyIRI="{ONTO}" versionIRI="{ONTO}/1.0"')
    out, injected = kof.prepare_owx_for_km(owx)
    assert injected == [("Class", A), ("Class", B)]
    root = _root(out)
    assert root.tag == f"{{{OWL}}}Ontology"
    assert root.get("ontologyIRI") == ONTO
    assert kof.undeclared_entities(root) == []
    assert 'xmlns="http://www.w3.org/2002/07/owl#"' in out  # default ns kept, no ns0:


def test_prepare_escapes_iris():
    iri = 'http://ex/a?x=1&y="2"'
    owx = _owx('<SubClassOf><Class IRI="http://ex/a?x=1&amp;y=&quot;2&quot;"/>'
               f'<Class IRI="{B}"/></SubClassOf>')
    out, injected = kof.prepare_owx_for_km(owx)
    assert ("Class", iri) in injected
    assert kof.undeclared_entities(_root(out)) == []


def test_prepare_reports_nothing_when_fully_declared():
    owx = _owx(f'<Declaration><Class IRI="{A}"/></Declaration>'
               f'<SubClassOf><Class IRI="{A}"/><Class IRI="{OWL}Thing"/></SubClassOf>')
    _, injected = kof.prepare_owx_for_km(owx)
    assert injected == []


def test_prepare_leaves_malformed_input_untouched():
    bad = "<Ontology><SubClassOf>"
    assert kof.prepare_owx_for_km(bad) == (bad, [])


# ── end-to-end through KmBackend (needs pyoxigraph + pyhornedowl + km) ───────────

def _km_backend():
    pytest.importorskip("pyoxigraph")
    pytest.importorskip("pyhornedowl")
    if shutil.which("km") is None:
        pytest.skip("km binary not on PATH")
    from km_backend import KmBackend
    return KmBackend()


def _decl(iri: str) -> str:
    return f"<{iri}> <{RDF_TYPE}> <{OWL}Class> .\n"


def test_km_returns_full_iris_when_classes_extend_the_ontology_iri():
    """Classes under the ontology IRI (Pizza's layout). km v1.3.0 returned
    '/A'-style IRIs for them and km v1.5.3 failed to parse its own output, so
    the header IRIs used to be stripped; km v2.1.1 reads them as they are."""
    backend = _km_backend()
    nt = (f"<{ONTO}> <{RDF_TYPE}> <{OWL}Ontology> .\n"
          f"<{ONTO}> <{OWL}versionIRI> <{ONTO}/1.0> .\n"
          + _decl(A) + _decl(B) + _decl(C)
          + f"<{A}> <{RDFS_SUB}> <{B}> .\n<{B}> <{RDFS_SUB}> <{C}> .\n")
    result = backend.classify_ntriples(nt, "test-km-onto-iri")
    assert result.superclasses.get(A) == [C]
    every_iri = set(result.superclasses) | {o for v in result.superclasses.values() for o in v}
    assert all(i.startswith("http://") for i in every_iri)


def test_km_ignores_annotations_with_non_owl2_datatypes():
    """OBO-style metadata: an xsd:date literal (not in the OWL 2 datatype map)
    on the ontology and on a class. km >= v1.4.4 rejects such literals unless
    annotations are stripped; annotations have no logical meaning."""
    backend = _km_backend()
    nt = (f"<{ONTO}> <{RDF_TYPE}> <{OWL}Ontology> .\n"
          f'<{ONTO}> <{DC_DATE}> "2025-06-02"^^<{XSD_DATE}> .\n'
          f"<{DC_DATE}> <{RDF_TYPE}> <{OWL}AnnotationProperty> .\n"
          + _decl(A) + _decl(B) + _decl(C)
          + f'<{A}> <{DC_DATE}> "2025-06-02"^^<{XSD_DATE}> .\n'
          + f"<{A}> <{RDFS_SUB}> <{B}> .\n<{B}> <{RDFS_SUB}> <{C}> .\n")
    result = backend.classify_ntriples(nt, "test-km-xsd-date")
    assert result.superclasses.get(A) == [C]


def test_km_classifies_undeclared_classes_after_injection():
    """A ⊑ B ⊑ C with no owl:Class declarations: km >= v1.4.4 rejects this
    ('used as Class but has no matching declaration') unless declarations are
    injected. The inferred A ⊑ C must come back and the repair be reported."""
    backend = _km_backend()
    nt = f"<{A}> <{RDFS_SUB}> <{B}> .\n<{B}> <{RDFS_SUB}> <{C}> .\n"
    result = backend.classify_ntriples(nt, "test-km-undeclared")
    assert result.superclasses.get(A) == [C]
    assert result.repairs == {"injected_km_declarations": 3}


def test_km_classifies_with_undeclared_obo_annotation_property():
    backend = _km_backend()
    nt = (_decl(A) + _decl(B)
          + f"<{A}> <{RDFS_SUB}> <{B}> .\n"
          + f'<{A}> <{IAO_NOTE}> "note" .\n')
    result = backend.classify_ntriples(nt, "test-km-obo-annotation")
    assert result.direct_superclasses.get(A) == [B]


def test_km_fully_declared_input_reports_no_repair():
    backend = _km_backend()
    nt = (_decl(A) + _decl(B) + _decl(C)
          + f"<{A}> <{RDFS_SUB}> <{B}> .\n<{B}> <{RDFS_SUB}> <{C}> .\n")
    result = backend.classify_ntriples(nt, "test-km-declared")
    assert result.superclasses.get(A) == [C]
    assert result.repairs == {}


def test_km_classifies_unqualified_cardinality_on_data_property():
    """IAO's shape: C ⊑ ≥1 d with d an owl:DatatypeProperty and no qualifier.
    The OWL 2 RDF mapping makes that DataMinCardinality; py-horned-owl < 2.0
    read it as ObjectMinCardinality(1 d owl:Thing), so km saw d as both a data
    and an object property and rejected the ontology."""
    backend = _km_backend()
    d = "http://ex/d"
    nt = (_decl(A) + _decl(B) + _decl(C)
          + f"<{d}> <{RDF_TYPE}> <{OWL}DatatypeProperty> .\n"
          + f"<{A}> <{RDFS_SUB}> <{B}> .\n<{B}> <{RDFS_SUB}> <{C}> .\n"
          + f"<{A}> <{RDFS_SUB}> _:r .\n"
          + f"_:r <{RDF_TYPE}> <{OWL}Restriction> .\n"
          + f"_:r <{OWL}onProperty> <{d}> .\n"
          + f'_:r <{OWL}minCardinality> "1"^^<http://www.w3.org/2001/XMLSchema#nonNegativeInteger> .\n')
    result = backend.classify_ntriples(nt, "test-km-data-cardinality")
    assert result.superclasses.get(A) == [C]


def test_km_ignores_declared_builtin_datatype():
    """OWL API output for OBO ontologies (IAO): xsd:date declared as an
    rdfs:Datatype because annotation literals use it. km >= v1.4.4 refuses
    declaring a reserved IRI; the declaration has no logical meaning."""
    backend = _km_backend()
    nt = (f"<{XSD_DATE}> <{RDF_TYPE}> <http://www.w3.org/2000/01/rdf-schema#Datatype> .\n"
          f"<{DC_DATE}> <{RDF_TYPE}> <{OWL}AnnotationProperty> .\n"
          + _decl(A) + _decl(B) + _decl(C)
          + f'<{A}> <{DC_DATE}> "2025-06-02"^^<{XSD_DATE}> .\n'
          + f"<{A}> <{RDFS_SUB}> <{B}> .\n<{B}> <{RDFS_SUB}> <{C}> .\n")
    result = backend.classify_ntriples(nt, "test-km-builtin-datatype")
    assert result.superclasses.get(A) == [C]


def test_backend_feeds_km_functional_syntax_and_asks_for_full_iris(monkeypatch):
    """The backend hands km functional syntax (what `km ofn` for /incremental
    reads too) and asks for full IRIs, so km never echoes prefixed names back
    (km #8). Runs without the km binary: subprocess.run is replaced."""
    pytest.importorskip("pyoxigraph")
    pytest.importorskip("pyhornedowl")
    import json
    import subprocess

    from km_backend import KmBackend

    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        with open(cmd[-1]) as fh:
            seen["input"] = fh.read()
        out = {"consistent": True, "subsumptions": [[A, B], [A, C], [B, C]],
               "unsatisfiable": [], "dropped": 0}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    nt = (f"<{ONTO}> <{RDF_TYPE}> <{OWL}Ontology> .\n"
          f"<{A}> <{RDFS_SUB}> <{B}> .\n<{B}> <{RDFS_SUB}> <{C}> .\n")
    result = KmBackend().classify_ntriples(nt, "test-km-functional", {"route": "auto"})

    cmd = seen["cmd"]
    assert cmd[1:8] == ["classify", "--route", "auto", "--format", "functional",
                        "--iris", "full"]
    assert "--lenient" not in cmd
    assert cmd[-1].endswith(".ofn")
    text = seen["input"]
    assert text.lstrip().startswith("Ontology(")
    assert f"SubClassOf(<{A}> <{B}>)" in text
    assert result.superclasses.get(A) == [C]
    assert result.complete is True
    assert result.repairs == {"injected_km_declarations": 3}


_NOT_DL = ('invalid OWL 2 DL input: literal "2007"^^<http://www.w3.org/2001/XMLSchema#date> '
           "has no lexical interpretation in the OWL 2 datatype map\n"
           "hint: --lenient ignores the parts of the input that are not OWL 2 DL, with a "
           "warning, and classifies the rest")


def _fake_km(monkeypatch, strict, lenient_warnings=()):
    """Replace subprocess.run with a km that answers ``strict`` = (rc, stderr)
    without --lenient and A ⊑ B ⊑ C with the given warnings with it."""
    import json
    import subprocess

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "--lenient" not in cmd:
            rc, err = strict
            if rc:
                return subprocess.CompletedProcess(cmd, rc, stdout="", stderr=err)
        out = {"consistent": True, "subsumptions": [[A, B], [A, C], [B, C]],
               "unsatisfiable": [], "dropped": 0}
        if "--lenient" in cmd:
            out["lenient"] = list(lenient_warnings)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def _abc_nt() -> str:
    return _decl(A) + _decl(B) + _decl(C) + f"<{A}> <{RDFS_SUB}> <{B}> .\n<{B}> <{RDFS_SUB}> <{C}> .\n"


def test_backend_retries_with_lenient_when_km_rejects_non_dl_input(monkeypatch):
    pytest.importorskip("pyoxigraph")
    pytest.importorskip("pyhornedowl")
    from km_backend import KmBackend

    calls = _fake_km(monkeypatch, (2, _NOT_DL), [
        "accepted 1 unknown datatype occurrence(s) as free",
        "read 1 data property assertion(s) with a value of a datatype outside OWL 2 "
        "(<http://www.w3.org/2001/XMLSchema#date>) as an unknown value"])
    result = KmBackend().classify_ntriples(_abc_nt(), "test-km-lenient")
    assert [("--lenient" in c) for c in calls] == [False, True]
    assert result.superclasses.get(A) == [C]
    assert result.repairs == {"km_lenient_rewrites": 2}
    assert result.complete is True  # nothing logical was ignored


def test_lenient_result_that_ignored_axioms_is_marked_incomplete(monkeypatch):
    pytest.importorskip("pyoxigraph")
    pytest.importorskip("pyhornedowl")
    from km_backend import KmBackend

    _fake_km(monkeypatch, (2, _NOT_DL), [
        "accepted 4 unknown datatype occurrence(s) as free",
        "ignored 4 axiom(s) outside OWL 2 DL: IRI <...> is used with incompatible "
        "entity types {ObjectProperty, DataProperty, Individual}"])
    result = KmBackend().classify_ntriples(_abc_nt(), "test-km-lenient-ignored")
    assert result.repairs == {"km_lenient_rewrites": 2, "km_lenient_ignored_axioms": 4}
    assert result.complete is False


@pytest.mark.parametrize("warning, ignored", [
    ("ignored 3 rule(s) with SWRL built-in atoms that km could not process; entailments "
     "that need these rules are missing from the answer", 3),
    ("ignored 31 data property assertion(s) outside OWL 2 DL: the value has a datatype "
     "that is not in the OWL 2 datatype map", 31),
])
def test_ignored_rules_and_data_assertions_make_the_result_incomplete(
        monkeypatch, warning, ignored):
    pytest.importorskip("pyoxigraph")
    pytest.importorskip("pyhornedowl")
    from km_backend import KmBackend

    _fake_km(monkeypatch, (2, _NOT_DL), [
        "ignored 11 annotation(s) without checking them; annotations do not affect reasoning",
        warning])
    result = KmBackend().classify_ntriples(_abc_nt(), "test-km-lenient-rules")
    assert result.repairs == {"km_lenient_rewrites": 2, "km_lenient_ignored_axioms": ignored}
    assert result.complete is False


def test_ignored_annotations_leave_the_result_complete(monkeypatch):
    pytest.importorskip("pyoxigraph")
    pytest.importorskip("pyhornedowl")
    from km_backend import KmBackend

    _fake_km(monkeypatch, (2, _NOT_DL), [
        "ignored 11 annotation(s) without checking them; annotations do not affect reasoning"])
    result = KmBackend().classify_ntriples(_abc_nt(), "test-km-lenient-annotations")
    assert result.repairs == {"km_lenient_rewrites": 1}
    assert result.complete is True


def test_stripping_many_annotations_takes_linear_time():
    """elem.remove() in a loop took an hour on ontologies with over a million
    annotations. 200,000 of them took minutes that way; now well under a second."""
    import time

    root = ET.Element("Ontology")
    for i in range(200_000):
        ET.SubElement(root, "AnnotationAssertion")
        if i % 1000 == 0:
            ET.SubElement(root, "SubClassOf")
    start = time.monotonic()
    assert kof.strip_annotations(root) == 200_000
    assert time.monotonic() - start < 10
    assert len(root) == 200 and {e.tag for e in root} == {"SubClassOf"}


@pytest.mark.parametrize("rc, err", [
    (2, "error: something else went wrong"),           # no --lenient hint
    (3, "unsupported: cannot validate or reason over unresolved owl:imports"),
])
def test_backend_does_not_retry_other_km_failures(monkeypatch, rc, err):
    pytest.importorskip("pyoxigraph")
    pytest.importorskip("pyhornedowl")
    from km_backend import KmBackend

    calls = _fake_km(monkeypatch, (rc, err))
    with pytest.raises(ValueError if rc == 3 else RuntimeError):
        KmBackend().classify_ntriples(_abc_nt(), "test-km-no-retry")
    assert len(calls) == 1


def test_km_classifies_a_malformed_data_literal_via_lenient():
    """A data property assertion whose literal is outside xsd:date's lexical
    space: strict km rejects the ontology (exit 2), the lenient retry reads the
    value as opaque and the class hierarchy still comes back."""
    backend = _km_backend()
    p, i = "http://ex/p", "http://ex/i"
    nt = (_abc_nt()
          + f"<{p}> <{RDF_TYPE}> <{OWL}DatatypeProperty> .\n"
          + f"<{i}> <{RDF_TYPE}> <{OWL}NamedIndividual> .\n"
          + f'<{i}> <{p}> "2007"^^<{XSD_DATE}> .\n')
    result = backend.classify_ntriples(nt, "test-km-lenient-real")
    assert result.superclasses.get(A) == [C]
    assert result.repairs.get("km_lenient_rewrites", 0) >= 1
    assert result.complete is True


def test_km_reports_unsatisfiable_class_via_empty_property_domain():
    """km E7 (fixed in v1.6.5): ObjectPropertyDomain(r owl:Nothing) was dropped
    without being counted, so A ⊑ ∃r.B was not reported unsatisfiable and km
    still said dropped 0. km v1.5.3 returned no unsatisfiable classes here."""
    backend = _km_backend()
    r = "http://ex/r"
    nt = (_decl(A) + _decl(B)
          + f"<{r}> <{RDF_TYPE}> <{OWL}ObjectProperty> .\n"
          + f"<{r}> <http://www.w3.org/2000/01/rdf-schema#domain> <{OWL}Nothing> .\n"
          + f"<{A}> <{RDFS_SUB}> _:x .\n"
          + f"_:x <{RDF_TYPE}> <{OWL}Restriction> .\n"
          + f"_:x <{OWL}onProperty> <{r}> .\n"
          + f"_:x <{OWL}someValuesFrom> <{B}> .\n")
    result = backend.classify_ntriples(nt, "test-km-empty-domain")
    assert A in result.unsatisfiable


def test_km_forced_route_declines_instead_of_approximating():
    """A forced route that would drop a nominal must refuse (km >= v1.6: exit
    3), not return an approximate answer; the backend surfaces it as a
    ValueError naming the reason. 'auto' handles the same input exactly."""
    backend = _km_backend()
    p, a = "http://ex/p", "http://ex/a"
    nt = (_decl(A) + _decl(B) + _decl(C)
          + f"<{p}> <{RDF_TYPE}> <{OWL}ObjectProperty> .\n"
          + f"<{a}> <{RDF_TYPE}> <{OWL}NamedIndividual> .\n"
          + f"<{a}> <{RDF_TYPE}> <{C}> .\n"
          # A ⊑ p value a ; B ≡ ∃p.C  ⇒  A ⊑ B
          + f"<{A}> <{RDFS_SUB}> _:v .\n"
          + f"_:v <{RDF_TYPE}> <{OWL}Restriction> .\n"
          + f"_:v <{OWL}onProperty> <{p}> .\n"
          + f"_:v <{OWL}hasValue> <{a}> .\n"
          + f"<{B}> <{OWL}equivalentClass> _:e .\n"
          + f"_:e <{RDF_TYPE}> <{OWL}Restriction> .\n"
          + f"_:e <{OWL}onProperty> <{p}> .\n"
          + f"_:e <{OWL}someValuesFrom> <{C}> .\n")
    assert backend.classify_ntriples(nt, "test-km-auto").superclasses.get(A) == [B]
    with pytest.raises(ValueError, match="km declined: .*approximate"):
        backend.classify_ntriples(nt, "test-km-forced", {"route": "cb_absorb8"})


def test_km_dropped_axioms_mark_the_result_incomplete(monkeypatch):
    """km's `dropped` > 0 means clauses outside the handled fragment were left
    out: a sound but possibly incomplete answer. The result must say so."""
    pytest.importorskip("pyoxigraph")
    pytest.importorskip("pyhornedowl")
    import json
    import subprocess

    from km_backend import KmBackend

    def fake_run(cmd, **kwargs):
        out = {"consistent": True, "subsumptions": [[A, B], [A, C], [B, C]],
               "unsatisfiable": [], "dropped": 2}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = KmBackend().classify_ntriples(_abc_nt(), "test-km-dropped")
    assert result.complete is False
    assert result.repairs == {"km_dropped_axioms": 2}
    assert result.superclasses.get(A) == [C]


def test_empty_literal_is_not_written_as_a_self_closing_tag():
    """horned-owl's OWL/XML reader allocates memory without end on
    ``<Literal/>``, but reads ``<Literal></Literal>`` fine."""
    owx, _ = kof.prepare_owx_for_km(_owx(
        f'<DataPropertyAssertion><DataProperty IRI="{P}"/>'
        f'<NamedIndividual IRI="{A}"/><Literal></Literal></DataPropertyAssertion>'))
    # Check the text before parsing it: a regression must fail here, not
    # exhaust the memory of the machine that runs the tests.
    assert "<Literal></Literal>" in owx
    assert "/>" not in owx

    pyhornedowl = pytest.importorskip("pyhornedowl")
    onto = pyhornedowl.open_ontology_from_string(owx, serialization="owx")
    assert f'DataPropertyAssertion(<{P}> <{A}> "")' in onto.save_to_string(serialization="ofn")
