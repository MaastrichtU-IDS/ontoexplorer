"""incremental_km.ontology_to_clauses prepares its input like `km classify` (#513)."""
import shutil

import pytest

import incremental_km
from km_backend import prepare_ofn_for_km

_O = "<https://example.org/o>"
_TYPE = (f"{_O} <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> "
         "<http://www.w3.org/2002/07/owl#Ontology> .")
_VERSION = f"{_O} <http://www.w3.org/2002/07/owl#versionIRI> <https://example.org/o/1.0> ."
_ISSUED = (f'{_O} <http://purl.org/dc/terms/issued> '
           '"2026-05-19"^^<http://www.w3.org/2001/XMLSchema#date> .')
_BODY = [
    "<https://example.org/A> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> "
    "<http://www.w3.org/2002/07/owl#Class> .",
    "<https://example.org/B> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> "
    "<http://www.w3.org/2002/07/owl#Class> .",
    "<https://example.org/A> <http://www.w3.org/2000/01/rdf-schema#subClassOf> "
    "<https://example.org/B> .",
]

# With the type triple first, horned-owl reads owl:versionIRI as a header
# annotation (phillord/horned-owl#382), which km refuses as a reserved IRI.
_ORDERS = {
    "type_first": [_TYPE, _VERSION, *_BODY],
    "version_first": [_VERSION, _TYPE, *_BODY],
}


def _nt(lines):
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("order", sorted(_ORDERS))
def test_prepared_ofn_has_no_header_annotation_in_either_order(order):
    ofn, _repairs, _store = prepare_ofn_for_km(_nt(_ORDERS[order]))
    assert "versionIRI" not in ofn
    assert "SubClassOf(<https://example.org/A> <https://example.org/B>)" in ofn


_needs_km = pytest.mark.skipif(shutil.which(incremental_km._KM_BIN) is None,
                               reason="km binary not on PATH")


@_needs_km
@pytest.mark.parametrize("order", sorted(_ORDERS))
def test_ontology_to_clauses_accepts_the_header_in_either_order(order):
    clauses, iri_map = incremental_km.ontology_to_clauses(_nt(_ORDERS[order]))
    assert clauses
    assert "https://example.org/A" in iri_map.values()


@_needs_km
def test_ontology_to_clauses_ignores_non_owl2_annotation_literals():
    """An xsd:date header annotation (as in PRO) carries no logical content."""
    clauses, _ = incremental_km.ontology_to_clauses(_nt([_TYPE, _ISSUED, *_BODY]))
    assert clauses
