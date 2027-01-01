"""Tests for the km input fixes (km_input_fix) and the shared repairs (input_repairs)."""
from __future__ import annotations

import io
import logging
import shutil

import pytest

pytest.importorskip("pyoxigraph")
pytest.importorskip("pyhornedowl")

import pyoxigraph as ox

import input_repairs
import km_input_fix

E = "http://ex/"
PREFIXES = """
@prefix : <http://ex/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
"""


def _nt(ttl: str) -> str:
    triples = ox.parse(io.BytesIO((PREFIXES + ttl).encode()), format=ox.RdfFormat.TURTLE)
    return ox.serialize((q.triple for q in triples), format=ox.RdfFormat.N_TRIPLES).decode()


def _store(ttl: str) -> ox.Store:
    store = ox.Store()
    store.bulk_load(io.BytesIO(_nt(ttl).encode()), format=ox.RdfFormat.N_TRIPLES)
    return store


def _convert(ttl: str):
    from km_backend import prepare_ofn_for_km
    ofn, repairs, _store_ = prepare_ofn_for_km(_nt(ttl), "test")
    return ofn, repairs


def _classify(ttl: str):
    if shutil.which("km") is None:
        pytest.skip("km binary not on PATH")
    from km_backend import KmBackend
    return KmBackend().classify_ntriples(_nt(ttl), "test")


# W3C food ontology style: the definition sits on the named class itself.
FOOD = """
:Course a owl:Class . :Fish a owl:Class .
:FishCourse a owl:Class ; owl:intersectionOf ( :Course :Fish ) .
"""


def test_owl1_definition_on_a_named_class_reaches_km():
    ofn, repairs = _convert(FOOD)
    assert repairs["expanded_class_definitions"] == 1
    assert "km_lost_definitions" not in repairs
    assert "ObjectIntersectionOf(<http://ex/Course> <http://ex/Fish>)" in ofn


def test_km_infers_from_an_owl1_definition():
    result = _classify(FOOD)
    assert sorted(result.superclasses[E + "FishCourse"]) == [E + "Course", E + "Fish"]
    assert result.complete is True


@pytest.mark.parametrize("definition", [
    "owl:unionOf ( :B :C )", "owl:complementOf :B", "owl:oneOf ( :i :j )"])
def test_other_owl1_definitions_are_expanded_too(definition):
    ofn, repairs = _convert(f":B a owl:Class . :C a owl:Class . :A a owl:Class ; {definition} .")
    assert repairs["expanded_class_definitions"] == 1
    assert "EquivalentClasses(<http://ex/A> " in ofn


def test_owl1_definition_on_an_undeclared_class_is_readable():
    """The defined class is not declared: without the declaration that the shared
    repairs add afterwards, horned-owl refuses the whole ontology."""
    ofn, repairs = _convert(":B a owl:Class . :C a owl:Class . :A owl:unionOf ( :B :C ) .")
    assert repairs["injected_class_declarations"] == 1
    assert "EquivalentClasses(<http://ex/A> " in ofn


@pytest.mark.parametrize("kind", ["TransitiveProperty", "FunctionalProperty"])
def test_a_property_stated_only_by_its_characteristic_is_not_a_class(kind):
    # http://purl.org/theatre#part_of_season
    ttl = f":p a owl:{kind} ; owl:unionOf ( :A :B ) . :A a owl:Class . :B a owl:Class ."
    assert km_input_fix.expand_named_class_expressions(_store(ttl)) == 0
    _convert(ttl)


def test_anonymous_expressions_and_datatypes_are_left_alone():
    store = _store("""
    :A a owl:Class ; owl:equivalentClass [ a owl:Class ; owl:unionOf ( :B :C ) ] .
    :D a rdfs:Datatype ; owl:oneOf ( "x" "y" ) .
    """)
    before = len(store)
    assert km_input_fix.expand_named_class_expressions(store) == 0
    assert len(store) == before


# ── properties declared both as annotation and as data property ────────────────

CODE = """
:code a owl:DatatypeProperty, owl:AnnotationProperty ; rdfs:range xsd:nonNegativeInteger .
:A a owl:Class ; rdfs:subClassOf :B . :B a owl:Class ; rdfs:subClassOf :C . :C a owl:Class .
:i a owl:NamedIndividual, :A ; :code "1" .
"""


def test_literals_of_annotation_and_data_properties_are_read_as_annotations():
    ofn, repairs = _convert(CODE)
    assert repairs["annotation_data_literals"] == 1
    assert "DataPropertyAssertion" not in ofn


# FaBiO: two merged ontologies, each with a date that contradicts the declared range.
ONTOLOGY_DATES = """
:created a owl:DatatypeProperty ; rdfs:range xsd:dateTime .
:o1 a owl:Ontology ; :created "2011-06-29" .
:o2 a owl:Ontology ; :created "2012-01-01" .
:A a owl:Class ; rdfs:subClassOf :B . :B a owl:Class ; rdfs:subClassOf :C . :C a owl:Class .
:i a :A ; :created "2011-06-29T00:00:00"^^xsd:dateTime .
"""


def test_dates_of_an_ontology_are_not_read_as_data():
    ofn, repairs = _convert(ONTOLOGY_DATES)
    assert repairs["annotation_data_literals"] == 2
    assert ofn.count("DataPropertyAssertion(") == 1  # the one on the individual stays


def test_dates_of_an_ontology_do_not_make_it_inconsistent():
    result = _classify(ONTOLOGY_DATES)
    assert not result.inconsistent
    assert result.superclasses[E + "A"] == [E + "C"]


def test_values_of_an_ontology_that_is_also_an_individual_are_kept():
    store = _store(ONTOLOGY_DATES + ":o1 a owl:NamedIndividual . :o2 a owl:NamedIndividual .")
    assert km_input_fix.drop_annotation_data_literals(store) == 0


def test_plain_data_property_values_are_kept():
    ofn, repairs = _convert(CODE.replace(", owl:AnnotationProperty", ""))
    assert "annotation_data_literals" not in repairs
    assert "DataPropertyAssertion" in ofn


def test_metadata_does_not_make_the_ontology_inconsistent():
    result = _classify(CODE)
    assert result.inconsistent is False
    assert result.superclasses[E + "A"] == [E + "C"]
    # The same value on a real data property does contradict its range.
    assert _classify(CODE.replace(", owl:AnnotationProperty", "")).inconsistent is True


# ── definitions lost in the conversion ─────────────────────────────────────────

def _range(low: str, high: str) -> str:
    return (f"[ a rdfs:Datatype ; owl:onDatatype xsd:decimal ; owl:withRestrictions "
            f"( [ xsd:minInclusive {low} ] [ xsd:maxInclusive {high} ] ) ]")


NAMED = """
:A a owl:Class ; rdfs:subClassOf [ a owl:Restriction ; owl:onProperty :p ; owl:someValuesFrom :B ] .
:B a owl:Class ; owl:equivalentClass [ a owl:Class ; owl:unionOf ( :C :D ) ] .
:C a owl:Class ; owl:disjointWith [ a owl:Class ; owl:complementOf :C2 ] .
:C2 a owl:Class . :D a owl:Class ; owl:equivalentClass :C2 ; rdfs:subClassOf :C2 .
:p a owl:ObjectProperty .
"""


def test_nothing_is_reported_when_the_conversion_kept_everything():
    ofn, repairs = _convert(NAMED)
    assert "km_lost_definitions" not in repairs


@pytest.mark.parametrize("kind, name", [
    ("SubClassOf", "A"), ("EquivalentClasses", "B"), ("DisjointClasses", "C")])
def test_a_lost_definition_is_found(kind, name):
    ofn, _repairs = _convert(NAMED)
    kept = "\n".join(ln for ln in ofn.split("\n")
                     if not (kind in ln and f"<{E}{name}>" in ln))
    assert km_input_fix.lost_definitions(_store(NAMED), kept) == [(E + name, kind)]


def test_an_axiom_between_named_classes_does_not_hide_a_lost_definition():
    ttl = NAMED + ":B owl:equivalentClass :E . :E a owl:Class ."
    ofn, _repairs = _convert(ttl)
    kept = "\n".join(ln for ln in ofn.split("\n") if "ObjectUnionOf" not in ln)
    assert "EquivalentClasses(" in kept
    assert km_input_fix.lost_definitions(_store(ttl), kept) == [(E + "B", "EquivalentClasses")]


def test_a_datatype_definition_is_not_a_lost_class_definition():
    _ofn, repairs = _convert(f":Small a rdfs:Datatype ; owl:equivalentClass {_range('0', '1')} .")
    assert "km_lost_definitions" not in repairs


def test_result_is_incomplete_when_a_definition_was_lost(monkeypatch):
    monkeypatch.setattr(km_input_fix, "lost_definitions",
                        lambda store, ofn: [(E + "A", "EquivalentClasses")])
    result = _classify(FOOD)
    assert result.repairs["km_lost_definitions"] == 1
    assert result.complete is False


# ── shared repairs ─────────────────────────────────────────────────────────────

NEEDS_REPAIR = """
:onto a owl:Ontology, <http://purl.org/vocommons/voaf#Vocabulary> .
:A a owl:Class ; owl:equivalentClass :Undeclared .
"""


def test_input_repairs_report_what_they_did(caplog):
    with caplog.at_level(logging.INFO, "reasoner-service"):
        repairs = input_repairs.apply_input_repairs(_store(NEEDS_REPAIR), "km", "v1")
    assert repairs == {"stripped_ontology_types": 1, "injected_class_declarations": 1}
    assert "km_stripped_ontology_types version_id=v1 count=1" in caplog.text


def test_km_reads_an_ontology_that_needs_the_input_repairs():
    ofn, repairs = _convert(NEEDS_REPAIR)
    assert repairs["stripped_ontology_types"] == 1
    assert "EquivalentClasses(" in ofn


# ── order of the axioms ────────────────────────────────────────────────────────

def _statements(ofn):
    return [ln.strip().split("(")[0] for ln in ofn.splitlines() if ln.startswith("    ")]


def test_class_assertions_come_before_the_other_axioms():
    """km 2.1.5 never finishes on ito-ontology when they come last (km #16)."""
    ofn, _repairs = _convert(":o a owl:Ontology . :A a owl:Class ; rdfs:subClassOf :B . :B a owl:Class ."
                             " :i a owl:NamedIndividual, :A . :j a owl:NamedIndividual, :B .")
    assert _statements(ofn) == ["Declaration"] * 4 + ["ClassAssertion"] * 2 + ["SubClassOf"]


def test_reordering_keeps_every_statement_whole():
    """A literal can span lines and contain text that looks like a statement."""
    literal = 'DataPropertyAssertion(<e:d> <e:i> "a \\"b\\" \\\\\n    ClassAssertion(<e:X> <e:y>)\nc\u2028d\re")\n'
    ofn = ("Ontology(<e:o>\n    Declaration(Class(<e:A>))\n    SubClassOf(<e:A> <e:B>)\n    "
           + literal + "    ClassAssertion(<e:A> <e:i>)\n)\n")
    assert km_input_fix.individuals_first(ofn) == (
        "Ontology(<e:o>\n    Declaration(Class(<e:A>))\n    ClassAssertion(<e:A> <e:i>)\n"
        "    SubClassOf(<e:A> <e:B>)\n    " + literal + ")\n")


def test_an_ontology_without_individuals_is_unchanged():
    ofn = "Ontology(<e:o>\n    Declaration(Class(<e:A>))\n    SubClassOf(<e:A> <e:B>)\n)\n"
    assert km_input_fix.individuals_first(ofn) is ofn
