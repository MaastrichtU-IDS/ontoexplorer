"""Inconsistent ontologies are reported as such by every backend. The backend cases
need the reasoner binaries and run in the image; the parser cases run anywhere."""
import json
import shutil
import sys

import pytest

import consistency_worker
from konclude_backend import OWL_NOTHING, OWL_THING, _parse_taxonomy, _transitive_superclasses

A, B, C, D = (f"http://e/{c}" for c in "ABCD")
OWL = "http://www.w3.org/2002/07/owl#"
TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
SUB = "http://www.w3.org/2000/01/rdf-schema#subClassOf"


def _owx(*axioms):
    body = "".join(
        f"<{kind}>" + "".join(f'<Class IRI="{c}"/>' for c in classes) + f"</{kind}>"
        for kind, *classes in axioms)
    return f'<?xml version="1.0"?><Ontology xmlns="{OWL}">{body}</Ontology>'


def test_parse_inconsistent():
    parents, unsat, inconsistent = _parse_taxonomy(
        _owx(("EquivalentClasses", OWL_THING, A, OWL_NOTHING, B)))
    assert (dict(parents), unsat, inconsistent) == ({}, [A, B], True)


def test_parse_unsatisfiable_class_is_not_inconsistent():
    parents, unsat, inconsistent = _parse_taxonomy(
        _owx(("EquivalentClasses", OWL_NOTHING, C), ("SubClassOf", A, OWL_THING)))
    assert (dict(parents), unsat, inconsistent) == ({}, [C], False)


@pytest.mark.parametrize("attached_to", [A, B])
def test_equivalent_classes_share_ancestors(attached_to):
    parents, unsat, inconsistent = _parse_taxonomy(_owx(
        ("EquivalentClasses", A, B), ("SubClassOf", attached_to, C), ("SubClassOf", C, D)))
    assert not unsat and not inconsistent
    assert _transitive_superclasses(parents, set()) == {A: [B, C, D], B: [A, C, D], C: [D]}


def test_class_equivalent_to_thing_is_above_every_class():
    owx = _owx(("EquivalentClasses", OWL_THING, A, B), ("SubClassOf", C, OWL_THING),
               ("SubClassOf", D, C), ("EquivalentClasses", OWL_NOTHING, "http://e/U"))
    parents, unsat, inconsistent = _parse_taxonomy(owx)
    assert (unsat, inconsistent) == (["http://e/U"], False)
    assert _transitive_superclasses(parents, set()) == {
        A: [B], B: [A], C: [A, B], D: [A, B, C]}


def test_parse_abbreviated_iris():
    owx = (f'<Ontology xmlns="{OWL}"><Prefix name="owl" IRI="{OWL}"/><EquivalentClasses>'
           f'<Class abbreviatedIRI="owl:Nothing"/><Class IRI="{A}"/></EquivalentClasses></Ontology>')
    assert _parse_taxonomy(owx)[1:] == ([A], False)


BASE = "".join(f"<{c}> <{TYPE}> <{OWL}Class> .\n" for c in (A, B, C)) + (
    f"<{A}> <{OWL}disjointWith> <{B}> .\n"
    f"<http://e/i> <{TYPE}> <{OWL}NamedIndividual> .\n<http://e/i> <{TYPE}> <{A}> .\n")


@pytest.mark.parametrize("reasoner, needs", [
    ("rustdl", None), ("konclude", "Konclude"), ("km", "km")])
@pytest.mark.parametrize("extra, unsat, inconsistent", [
    ("", set(), False),
    (f"<{C}> <{SUB}> <{A}> .\n<{C}> <{SUB}> <{B}> .\n", {C}, False),
    (f"<http://e/i> <{TYPE}> <{B}> .\n", {A, B, C}, True),
])
def test_backends_and_worker(reasoner, needs, extra, unsat, inconsistent,
                             tmp_path, monkeypatch, capsys):
    pytest.importorskip("rustdl")
    pytest.importorskip("pyhornedowl")
    if needs and shutil.which(needs) is None:
        pytest.skip(f"{needs} not on PATH")
    path = tmp_path / "in.nt"
    path.write_text(BASE + extra)
    monkeypatch.setattr(sys, "argv", ["w", str(path), reasoner, "{}"])
    monkeypatch.setattr(consistency_worker, "_apply_memory_cap", lambda: None)
    assert consistency_worker.main() == 0
    got = set(json.loads(capsys.readouterr().out.strip().splitlines()[-1])["unsatisfiable"])
    assert got == unsat | ({OWL_THING} if inconsistent else set())
