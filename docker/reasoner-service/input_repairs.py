"""The input repairs every horned-owl based backend needs before reasoning.

Published ontologies often contain triples that make horned-owl's strict RDF reader
abort the whole parse. Each repair below works around one such pattern, on the
pyoxigraph store, before the backend serializes it. rustdl and km share them, so a
version that one of them can read, the other can read too.
"""
from __future__ import annotations

import logging


def apply_input_repairs(store, reasoner: str, version_id: str) -> dict:
    """Repair ``store`` in place. Returns ``{repair: count}`` for those that applied."""
    import equiv_class_fix
    import ontology_type_fix
    import property_pun_fix
    import reserved_predicate_fix
    import restriction_property_fix

    steps = (
        # Extra rdf:type on the ontology node (voaf:Vocabulary, adms, dcat):
        # "Invalid annotation found".
        ("stripped_ontology_types", ontology_type_fix.strip_extra_ontology_types),
        # owl:equivalentClass operand that is not declared a class:
        # "Unknown entity in equivalent class statement".
        ("injected_class_declarations",
         lambda s: len(equiv_class_fix.inject_equivalent_class_declarations(s))),
        # owl:equivalentProperty / rdfs:subPropertyOf between properties of different
        # kinds: "Types of two properties do not match".
        ("dropped_property_axioms", property_pun_fix.drop_mismatched_property_axioms),
        # Leaked RDF/XML syntax (rdf:about, rdf:resource) used as a predicate, which
        # RDF/XML cannot represent. It has no OWL meaning, so dropping it is lossless.
        ("dropped_reserved_syntax_predicates",
         reserved_predicate_fix.drop_reserved_syntax_predicate_triples),
        # Restriction on a property of a kind horned-owl does not accept there:
        # "Unexpected property kind in restriction".
        ("reconciled_restriction_properties",
         restriction_property_fix.reconcile_restriction_property_kinds),
    )
    repairs: dict = {}
    for name, step in steps:
        count = step(store)
        if count:
            repairs[name] = count
            logging.getLogger("reasoner-service").info(
                "%s_%s version_id=%s count=%s", reasoner, name, version_id, count)
    return repairs
