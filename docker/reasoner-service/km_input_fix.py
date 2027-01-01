"""Input fixes that only the km backend needs, and a check for what still gets lost.

km reads OWL that horned-owl converted from RDF. That reader silently drops some
definitions, and the backend then reported a complete answer for an ontology km had
only partly seen. rustdl reads both patterns below itself.
"""
from __future__ import annotations

import io
import re

_OWL = "http://www.w3.org/2002/07/owl#"
_RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
_RDFS = "http://www.w3.org/2000/01/rdf-schema#"

_CLASS_EXPRESSIONS = ("intersectionOf", "unionOf", "complementOf", "oneOf")
# A subject with one of these types is not a class.
_NOT_A_CLASS = {
    _RDFS + "Datatype", _OWL + "DataRange",
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#Property",
    # The property characteristics too: some ontologies state only those.
    *(_OWL + name for name in (
        "ObjectProperty", "DatatypeProperty", "AnnotationProperty", "FunctionalProperty",
        "InverseFunctionalProperty", "TransitiveProperty", "SymmetricProperty",
        "AsymmetricProperty", "ReflexiveProperty", "IrreflexiveProperty")),
}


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
    """Drop literal values that are metadata but would be read as data. In place;
    returns the number dropped. Two cases:

    * The property is declared both as annotation and as data property. OWL 2 DL does
      not allow that, so the values have no defined reading. The OWL API and rustdl
      read them as annotations, which have no logical meaning.
    * A data property describes an ontology itself, such as its dcterms:created date.
      With several ontology nodes in the graph (merged imports), horned-owl takes one as
      the header and reads the values of the others as data. Which one depends on the
      order of the triples, so the answer for FaBiO changed between runs.

    Read as data, plain metadata contradicts the declared range and makes the whole
    ontology inconsistent.
    """
    import pyoxigraph as ox

    rdf_type = ox.NamedNode(_RDF_TYPE)

    def typed(name: str) -> list:
        return [q.subject for q in store.quads_for_pattern(
                    None, rdf_type, ox.NamedNode(_OWL + name), None)]

    metadata = []
    for prop in typed("AnnotationProperty"):
        if isinstance(prop, ox.NamedNode) and _OWL + "DatatypeProperty" in _types(store, prop):
            metadata += store.quads_for_pattern(None, prop, None, None)
    for ontology in typed("Ontology"):
        # Also declared an individual: its values may be meant as data.
        if _OWL + "NamedIndividual" in _types(store, ontology):
            continue
        metadata += [q for q in store.quads_for_pattern(ontology, None, None, None)
                     if _OWL + "DatatypeProperty" in _types(store, q.predicate)]
    literals = {q for q in metadata if isinstance(q.object, ox.Literal)}
    for quad in literals:
        store.remove(quad)
    return len(literals)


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


def individuals_first(ofn: str) -> str:
    """Move the ``ClassAssertion`` axioms in front of the other axioms.

    The order of axioms has no meaning in OWL, but km 2.1.5 never finishes on
    ito-ontology when they come last, as horned-owl writes them, and takes seconds
    when they come first (kobayashi-marust #16). Expects horned-owl's layout: one
    indented statement per line, where only a literal can span several lines.
    """
    if "\n    ClassAssertion(" not in ofn:
        return ofn
    head: list[str] = []
    assertions: list[str] = []
    rest: list[str] = []
    target, in_literal = head, False
    for line in io.StringIO(ofn, newline="\n"):
        if not in_literal:
            if line.startswith("    ClassAssertion("):
                target = assertions
            elif line.startswith(("    Declaration(", "Ontology(", "Prefix(")):
                target = head
            else:
                target = rest
        target.append(line)
        if '"' in line and re.sub(r"\\.", "", line.rstrip("\n")).count('"') % 2:
            in_literal = not in_literal
    return "".join(head + assertions + rest)
