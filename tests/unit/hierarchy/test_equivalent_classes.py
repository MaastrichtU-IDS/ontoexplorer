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
