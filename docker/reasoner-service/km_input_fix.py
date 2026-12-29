"""Input fixes that only the km backend needs, and a check for what still gets lost.

km reads OWL that horned-owl converted from RDF. That reader silently drops some
definitions, and the backend then reported a complete answer for an ontology km had
only partly seen. rustdl reads both patterns below itself.
"""
from __future__ import annotations

import re

_OWL = "http://www.w3.org/2002/07/owl#"
_RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
_RDFS = "http://www.w3.org/2000/01/rdf-schema#"

_CLASS_EXPRESSIONS = ("intersectionOf", "unionOf", "complementOf", "oneOf")
# A subject with one of these types is not a class.
_NOT_A_CLASS = {_RDFS + "Datatype", _OWL + "DataRange", _OWL + "ObjectProperty",
                _OWL + "DatatypeProperty", _OWL + "AnnotationProperty"}


def _types(store, subject) -> set[str]:
    import pyoxigraph as ox

    return {q.object.value
            for q in store.quads_for_pattern(subject, ox.NamedNode(_RDF_TYPE), None, None)
            if isinstance(q.object, ox.NamedNode)}


def expand_named_class_expressions(store) -> int:
    """Rewrite ``C owl:intersectionOf (...)`` on a named class ``C`` (OWL 1 style; also
    unionOf, complementOf and oneOf) to ``C owl:equivalentClass [...]``, which means the
    same and which horned-owl reads. In place; returns the number rewritten.

    Run before the input repairs: they declare the operands of owl:equivalentClass.
    """
    import pyoxigraph as ox

    rdf_type, owl_class = ox.NamedNode(_RDF_TYPE), ox.NamedNode(_OWL + "Class")
    count = 0
    for name in _CLASS_EXPRESSIONS:
        predicate = ox.NamedNode(_OWL + name)
        for quad in list(store.quads_for_pattern(None, predicate, None, None)):
            subject, graph = quad.subject, quad.graph_name
            if not isinstance(subject, ox.NamedNode) or _types(store, subject) & _NOT_A_CLASS:
                continue
            node = ox.BlankNode()
            store.remove(quad)
            store.add(ox.Quad(node, rdf_type, owl_class, graph))
            store.add(ox.Quad(node, predicate, quad.object, graph))
            store.add(ox.Quad(subject, ox.NamedNode(_OWL + "equivalentClass"), node, graph))
            count += 1
    return count


def drop_annotation_data_literals(store) -> int:
    """Drop the literal values of properties declared both as annotation and as data
    property. In place; returns the number dropped.

    OWL 2 DL does not allow such a declaration, so the values have no defined reading.
    The OWL API and rustdl read them as annotations, which have no logical meaning.
    Read as data, plain metadata contradicts the declared range and makes the whole
    ontology inconsistent.
    """
    import pyoxigraph as ox

    rdf_type = ox.NamedNode(_RDF_TYPE)
    both = [q.subject for q in store.quads_for_pattern(
                None, rdf_type, ox.NamedNode(_OWL + "AnnotationProperty"), None)
            if isinstance(q.subject, ox.NamedNode)
            and _OWL + "DatatypeProperty" in _types(store, q.subject)]
    dropped = 0
    for prop in both:
        for quad in list(store.quads_for_pattern(None, prop, None, None)):
            if isinstance(quad.object, ox.Literal):
                store.remove(quad)
                dropped += 1
    return dropped


# One axiom per line, as horned-owl writes functional syntax. The defined class is an
# operand of the axiom itself: right after the parenthesis or before the closing one.
_AXIOM = re.compile(r"^\s*(SubClassOf|EquivalentClasses|DisjointClasses)\((.*)\)\s*$")
_FIRST = re.compile(r"^<([^>]*)> ")
_LAST = re.compile(r" <([^>]*)>$")


def lost_definitions(store, ofn: str) -> list[tuple[str, str]]:
    """Sorted ``(class, axiom kind)`` pairs that the graph states with an anonymous class
    expression but for which ``ofn``, the converted ontology, has no such axiom.

    Known case: a data range built with owl:intersectionOf inside a nested restriction
    (NEMO). How many definitions are lost there varies between runs of the same input.

    Compares classes, not axiom counts, because the conversion merges duplicates. A class
    that lost only some of several axioms of one kind is therefore not reported.
    """
    import pyoxigraph as ox

    found: set[tuple[str, str]] = set()
    for line in ofn.split("\n"):
        match = _AXIOM.match(line)
        if not match:
            continue
        kind, body = match.groups()
        first, last = _FIRST.match(body), _LAST.search(body)
        # Between two named classes: not one of the axioms looked for here.
        if first and last and body.count("<") == 2:
            continue
        if first:
            found.add((first.group(1), kind))
        if last and kind != "SubClassOf":
            found.add((last.group(1), kind))

    stated: set[tuple[str, str]] = set()
    for predicate, kind in ((_RDFS + "subClassOf", "SubClassOf"),
                            (_OWL + "equivalentClass", "EquivalentClasses"),
                            (_OWL + "disjointWith", "DisjointClasses")):
        for quad in store.quads_for_pattern(None, ox.NamedNode(predicate), None, None):
            if isinstance(quad.subject, ox.NamedNode) and isinstance(quad.object, ox.BlankNode):
                stated.add((quad.subject.value, kind))
    # Datatype definitions use owl:equivalentClass too, and are written differently.
    return sorted(pair for pair in stated - found
                  if not _types(store, ox.NamedNode(pair[0])) & _NOT_A_CLASS)
