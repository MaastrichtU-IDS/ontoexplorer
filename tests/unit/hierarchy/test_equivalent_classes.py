"""Equivalent classes are each other's superclasses. They must share one position in
the hierarchy, not hide each other: that flattened everything around them to roots."""

from unittest.mock import patch

import pyoxigraph
import pytest

from ontoexplorer.clients.oxigraph import graph_iri
from ontoexplorer.clients.reasoning import _oxi_related
from ontoexplorer.modules.hierarchy.edges import reduce_direct_inferred

# A = B = C, all below D; E below them.
CLOSURE = {"A": "BCD", "B": "ACD", "C": "ABD", "E": "ABCD"}


def _tree(asserted):
    direct = {c: list(p) for c, p in asserted.items()}
    inferred = {c: [p for p in ps if p not in asserted.get(c, "")] for c, ps in CLOSURE.items()}
    edges, roots = reduce_direct_inferred(direct, inferred, [], set("ABCDE"), set("ABCDE"))
    return {(c, p) for c, p, _ in edges}, roots


def test_inferred_equivalents_keep_their_parent_and_children():
    edges, roots = _tree({})
    assert edges == {("A", "D"), ("B", "D"), ("C", "D"), ("E", "A"), ("E", "B"), ("E", "C")}
    assert roots == {"D"}


def test_asserted_link_between_equivalents_is_kept():
    edges, roots = _tree({"A": "B"})
    assert ("A", "B") in edges
    assert ("B", "A") not in edges and ("B", "D") in edges
    assert roots == {"D"}


def test_equivalents_joined_by_an_external_class_do_not_form_a_loop():
    edges, roots = reduce_direct_inferred(
        {"A": ["X"], "B": ["X"]}, {"A": ["B"], "B": ["A"], "X": ["A", "B"]},
        [], {"A", "B", "X"}, {"A", "B"})
    assert edges == [] and roots == {"A", "B"}


@pytest.mark.parametrize("asserted, cls, parents, children", [
    ("", "A", "D", "E"), ("", "D", "", "ABC"), ("", "E", "ABC", ""),
    ("AB", "A", "BD", "E"), ("AB", "B", "D", "AE"),
])
def test_term_page_direct_neighbours(asserted, cls, parents, children):
    store, sub = pyoxigraph.Store(), pyoxigraph.NamedNode("http://www.w3.org/2000/01/rdf-schema#subClassOf")
    node = lambda c: pyoxigraph.NamedNode(f"http://e/{c}")  # noqa: E731
    for c, ps in CLOSURE.items():
        for p in ps:
            graph = graph_iri("o", "v", inferred=c + p != asserted)
            store.add(pyoxigraph.Quad(node(c), sub, node(p), pyoxigraph.NamedNode(graph)))
    with patch("ontoexplorer.clients.oxigraph.get_store", return_value=store):
        got = ["".join(sorted(i[-1] for i in _oxi_related("o", "v", f"http://e/{cls}", down, True)))
               for down in (False, True)]
    assert got == [parents, children]


THING = "http://www.w3.org/2002/07/owl#Thing"


def test_class_stated_only_under_thing_gets_its_inferred_parent():
    # A ⊑ owl:Thing is stated; A ⊑ B ⊑ C is inferred.
    edges, roots = reduce_direct_inferred(
        {"A": [THING], "B": [THING]}, {"A": ["B", "C"], "B": ["C"]}, [],
        set("ABC"), set("ABC"))
    assert {(c, p) for c, p, _ in edges} == {("A", "B"), ("B", "C")}
    assert roots == {"C"}


def test_equivalent_classes_stated_only_under_thing_stay_roots():
    edges, roots = reduce_direct_inferred(
        {"A": [THING], "B": [THING]}, {"A": ["B"], "B": ["A"]}, [], set("AB"), set("AB"))
    assert edges == []
    assert roots == {"A", "B"}


def test_external_stated_parent_without_ancestors_does_not_hide_inferred_parent():
    # A ⊑ X is stated and X is external with nothing above it; A ⊑ B ⊑ C is inferred.
    edges, roots = reduce_direct_inferred(
        {"A": ["X", THING]}, {"A": ["B", "C"], "B": ["C"]}, [], set("ABCX"), set("ABC"))
    assert {(c, p) for c, p, _ in edges} == {("A", "B"), ("B", "C")}
    assert roots == {"C"}


def test_external_stated_parent_does_not_put_a_class_below_its_equivalent():
    edges, roots = reduce_direct_inferred(
        {"A": ["X"]}, {"A": ["B"], "B": ["A", "X"]}, [], set("ABX"), set("AB"))
    assert edges == []
    assert roots == {"A", "B"}


def test_inferred_parent_is_the_nearest_one_when_the_link_above_it_is_stated():
    # B ⊑ C is stated, so it is not among the inferred links.
    edges, _ = reduce_direct_inferred(
        {"A": [THING], "B": ["C"]}, {"A": ["B", "C"]}, [], set("ABC"), set("ABC"))
    assert {(c, p) for c, p, _ in edges} == {("A", "B"), ("B", "C")}


def test_external_parent_is_bypassed_through_its_stated_parent():
    # X is external. A ⊑ X ⊑ B ⊑ C, where X ⊑ B is stated and the rest inferred.
    edges, roots = reduce_direct_inferred(
        {"A": [THING], "X": ["B"]}, {"A": ["X", "B", "C"], "X": ["C"], "B": ["C"]}, [],
        set("ABCX"), set("ABC"))
    assert {(c, p) for c, p, _ in edges} == {("A", "B"), ("B", "C")}
    assert roots == {"C"}
