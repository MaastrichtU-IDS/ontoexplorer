"""Prepare the OWL/XML fed to km so km reads exactly the logical content.

Three km input checks (km >= v1.4.4, still in v2.1.3) reject content that is
common in published ontologies but has no logical meaning. Each is fixed
losslessly on the OWL/XML that horned-owl produces (after the disjointness
fix), before ``km classify`` sees it (the backend then converts the result to
functional syntax, see km_backend):

1. **Annotations.** km refuses annotation content such as an ontology
   annotation using the reserved ``owl:versionIRI`` property (which horned-owl
   emits when ``owl:versionIRI`` precedes the ``owl:Ontology`` type triple,
   phillord/horned-owl#382), or literals typed with non-OWL-2 datatypes such as
   ``xsd:date`` (ubiquitous in OBO metadata). Fix: remove all annotations
   (ontology header annotations, annotation assertions, annotation property
   axioms, and annotations nested in axioms). Annotations have no logical
   meaning in OWL 2, so classification and consistency are unchanged.

2. **Declarations of built-in IRIs.** OWL API writes
   ``xsd:date rdf:type rdfs:Datatype`` whenever annotations use ``xsd:date``
   literals (IAO and many OBO ontologies), and km refuses declaring a reserved
   IRI. Fix: drop every declaration of an owl:/rdf:/rdfs:/xsd: IRI. Built-ins
   need no declaration, and dropping one never hides a genuine misuse: an
   ``xsd:date`` used in a logical axiom is still rejected there by km.

3. **Undeclared entities.** km refuses any entity used without a matching
   declaration, and horned-owl emits no declarations for undeclared entities
   (very common, e.g. classes that appear only in axioms). Fix: add a
   ``<Declaration>`` for every (kind, IRI) that is used but not declared.
   Declarations carry no logical meaning either.

Scope of (3) mirrors km's own check: individuals are not declared (km does not
require it); built-in owl:/rdf:/rdfs:/xsd: IRIs are implicitly declared; an IRI
used with incompatible kinds (e.g. ObjectProperty and DataProperty) gets both
declarations so km reports the genuine "incompatible entity types" error, which
is a real OWL 2 DL violation this module deliberately does not paper over (the
backend's ``--lenient`` retry handles it, and reports that it did).

Two earlier fixes are gone. km v2.1.1 no longer mangles IRIs that start with
the ontology IRI (km #6), so the header IRIs stay. And the backend asks km for
full IRIs with ``--iris full`` instead of expanding prefixed names here (km #8).
"""
from __future__ import annotations

_OWL = "http://www.w3.org/2002/07/owl#"
_RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
_RDFS = "http://www.w3.org/2000/01/rdf-schema#"
_XSD = "http://www.w3.org/2001/XMLSchema#"

_BUILTIN_NS = (_OWL, _RDF, _RDFS, _XSD)

# OWL/XML entity element names km requires a declaration for (NamedIndividual
# is deliberately absent, matching km).
_KINDS = ("Class", "ObjectProperty", "DataProperty", "AnnotationProperty", "Datatype")

# Elements that carry only annotation (non-logical) content.
_ANNOTATION_ELEMENTS = (
    "Annotation", "AnnotationAssertion", "SubAnnotationPropertyOf",
    "AnnotationPropertyDomain", "AnnotationPropertyRange",
)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _resolve(elem, prefixes: dict[str, str]) -> str | None:
    iri = elem.get("IRI")
    if iri is not None:
        return iri
    abbrev = elem.get("abbreviatedIRI")
    if abbrev is not None and ":" in abbrev:
        pfx, local = abbrev.split(":", 1)
        if pfx in prefixes:
            return prefixes[pfx] + local
    return None


def _prefixes(root) -> dict[str, str]:
    return {p.get("name", ""): p.get("IRI", "") for p in root if _local(p.tag) == "Prefix"}


def strip_annotations(root) -> int:
    """Remove every annotation element under ``root``, in place. Returns the
    number removed."""
    removed = 0

    def prune(elem) -> None:
        nonlocal removed
        # Rebuild the child list once: elem.remove() scans from the start each
        # time, which is quadratic on a root with millions of annotations.
        kept = [c for c in elem if _local(c.tag) not in _ANNOTATION_ELEMENTS]
        if len(kept) != len(elem):
            removed += len(elem) - len(kept)
            elem[:] = kept
        for child in kept:
            prune(child)

    prune(root)
    return removed


def drop_builtin_declarations(root) -> int:
    """Remove top-level declarations of built-in (owl:/rdf:/rdfs:/xsd:) IRIs,
    in place. Returns the number removed."""
    prefixes = _prefixes(root)

    def builtin(e) -> bool:
        if _local(e.tag) != "Declaration":
            return False
        entity = next(iter(e), None)
        iri = _resolve(entity, prefixes) if entity is not None else None
        return iri is not None and iri.startswith(_BUILTIN_NS)

    kept = [e for e in root if not builtin(e)]
    removed = len(root) - len(kept)
    if removed:
        root[:] = kept
    return removed


def undeclared_entities(root) -> list[tuple[str, str]]:
    """Sorted ``(kind, iri)`` pairs used under ``root`` without a matching declaration."""
    prefixes = _prefixes(root)
    declared: set[tuple[str, str]] = set()
    used: set[tuple[str, str]] = set()

    def walk(elem, in_declaration: bool) -> None:
        name = _local(elem.tag)
        if name in _KINDS:
            iri = _resolve(elem, prefixes)
            if iri is not None and not iri.startswith(_BUILTIN_NS):
                (declared if in_declaration else used).add((name, iri))
        inside = in_declaration or name == "Declaration"
        for child in elem:
            walk(child, inside)

    walk(root, False)
    return sorted(used - declared)


def prepare_owx_for_km(owx: str) -> tuple[str, list[tuple[str, str]]]:
    """Return ``(owx_for_km, injected_declarations)``.

    Applies (1)-(3) from the module docstring. If ``owx`` is not well-formed XML
    it is returned untouched (with nothing injected) so km reports the real
    problem. Safe to call unconditionally.
    """
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(owx)
    except ET.ParseError:
        return owx, []
    if _local(root.tag) != "Ontology":
        return owx, []

    strip_annotations(root)
    drop_builtin_declarations(root)
    missing = undeclared_entities(root)
    if missing:
        ns = root.tag[: root.tag.index("}") + 1] if root.tag.startswith("{") else ""
        for kind, iri in missing:
            decl = ET.SubElement(root, ns + "Declaration")
            ET.SubElement(decl, ns + kind, {"IRI": iri})

    if root.tag.startswith("{"):
        ET.register_namespace("", root.tag[1: root.tag.index("}")])
    return ET.tostring(root, encoding="unicode", short_empty_elements=False), missing
