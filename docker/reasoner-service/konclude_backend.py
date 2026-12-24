"""Konclude backend (prebuilt binary subprocess). Classify + consistency only."""
from __future__ import annotations

import shutil
from registry import ReasonerInfo
from classifier import ClassificationResult

_KONCLUDE_BIN = shutil.which("Konclude")

OWL_THING = "http://www.w3.org/2002/07/owl#Thing"
OWL_NOTHING = "http://www.w3.org/2002/07/owl#Nothing"


def _parse_taxonomy(owx: str) -> tuple[dict[str, set[str]], list[str], bool]:
    """Read Konclude's OWL/XML output: (child -> direct parents, unsatisfiable
    classes, inconsistent).

    Konclude writes equal classes as one n-ary EquivalentClasses axiom and attaches
    their parents to a single member. Unsatisfiable classes are the ones equivalent
    to owl:Nothing; if owl:Thing is among them, the ontology is inconsistent. A class
    equivalent to owl:Thing is a superclass of every class, which Konclude leaves
    implicit.
    """
    import xml.etree.ElementTree as ET
    from collections import defaultdict

    ns = "{http://www.w3.org/2002/07/owl#}"
    root = ET.fromstring(owx)
    prefixes = {p.get("name", ""): p.get("IRI", "") for p in root.iter(ns + "Prefix")}

    def names(axiom) -> list[str]:
        out = []
        for c in axiom.findall(ns + "Class"):
            iri = c.get("IRI")
            if iri is None:
                prefix, _, local = c.get("abbreviatedIRI", "").partition(":")
                iri = prefixes.get(prefix, "") + local
            out.append(iri)
        return out

    parents: dict[str, set[str]] = defaultdict(set)
    unsatisfiable: set[str] = set()
    for axiom in root.findall(ns + "SubClassOf"):
        pair = names(axiom)
        if len(pair) != 2:
            continue
        sub, sup = pair
        if sup == OWL_NOTHING:
            unsatisfiable.add(sub)
        elif sub not in (sup, OWL_NOTHING) and sup != OWL_THING:
            parents[sub].add(sup)

    groups = [set(names(a)) for a in root.findall(ns + "EquivalentClasses")]
    for group in groups:
        if OWL_NOTHING in group:
            unsatisfiable |= group
    for group in groups:
        if group & unsatisfiable:
            continue
        # Give every member all the parents plus the other members, so the closure
        # does not depend on which member Konclude attached the parents to.
        shared = set().union(*(parents.get(m, set()) for m in group)) | group
        for member in group - {OWL_THING}:
            parents[member] = shared - {member, OWL_THING}

    inconsistent = OWL_THING in unsatisfiable
    top = set().union(*(g for g in groups if OWL_THING in g)) - {OWL_THING}
    if top and not inconsistent:
        for axiom in root:
            for cls in names(axiom):
                if cls not in (OWL_THING, OWL_NOTHING):
                    parents[cls] |= top - {cls}

    unsatisfiable -= {OWL_THING, OWL_NOTHING}
    for cls in unsatisfiable:
        parents.pop(cls, None)
    return parents, sorted(unsatisfiable), inconsistent


def _transitive_superclasses(
    parents: dict[str, set[str]], asserted: set[tuple[str, str]]
) -> dict[str, list[str]]:
    """Compute the transitive closure of a child -> direct-parents map and
    return the *inferred-only* superclasses per class (self-loops and
    asserted subsumption/equivalentClass pairs excluded).

    Konclude's `classification -o out.owx` output contains only the direct
    subsumption taxonomy (told + direct-inferred edges), not the full
    transitive closure — unlike whelk (`inferred_axioms()`) and rustdl
    (`superclasses_of()`), which both return the closure natively. This
    walks `parents` per class (DFS with memoization) to reproduce that
    closure, then filters it the same way rustdl_backend.py does:
    ``[s for s in cls.superclasses_of(c) if s != c and (c, s) not in asserted]``.

    A `visiting` cycle guard handles owl:equivalentClass loops (A<->B via
    mutual subClassOf edges) without infinite recursion; those pairs are
    still correctly excluded by the final `asserted` filter regardless of
    traversal order, since equivalentClass pairs are added to `asserted` in
    both directions by the caller.
    """
    memo: dict[str, frozenset[str]] = {}

    def ancestors(c: str, visiting: frozenset[str]) -> frozenset[str]:
        cached = memo.get(c)
        if cached is not None:
            return cached
        if c in visiting:
            return frozenset()  # cycle guard; final filter drops self anyway
        visiting = visiting | {c}
        result: set[str] = set()
        for p in parents.get(c, ()):
            result.add(p)
            result |= ancestors(p, visiting)
        memo[c] = frozenset(result)
        return memo[c]

    nodes: set[str] = set(parents.keys())
    for ps in parents.values():
        nodes |= ps

    superclasses: dict[str, list[str]] = {}
    for c in nodes:
        inferred = sorted(
            p for p in ancestors(c, frozenset())
            if p != c and (c, p) not in asserted
        )
        if inferred:
            superclasses[c] = inferred
    return superclasses


def _konclude_version() -> str:
    try:
        import subprocess, re
        out = subprocess.run([_KONCLUDE_BIN or "Konclude", "-h"],
                             capture_output=True, text=True, timeout=10)
        m = re.search(r"Version (v[\w.\-]+)", (out.stdout or "") + (out.stderr or ""))
        return m.group(1) if m else ""
    except Exception:
        return ""


class KoncludeBackend:
    info = ReasonerInfo(
        name="konclude", profile="OWL 2 (all profiles)",
        capabilities=frozenset({"classify", "consistency"}),
        available=_KONCLUDE_BIN is not None,
        version=_konclude_version(),
    )

    def classify_ntriples(
        self, ntriples: str, version_id: str, params: dict | None = None
    ) -> ClassificationResult:
        import io, time, tempfile, subprocess, os, shutil as _sh
        from collections import defaultdict
        from datetime import datetime, timezone
        import pyoxigraph
        import pyhornedowl

        t0 = time.monotonic()

        # NT -> RDF/XML -> OWL/XML (Konclude reads OWL/XML).
        store = pyoxigraph.Store()
        store.bulk_load(io.BytesIO(ntriples.encode("utf-8")),
                        format=pyoxigraph.RdfFormat.N_TRIPLES)
        rdfxml = pyoxigraph.serialize(
            (q.triple for q in store.quads_for_pattern(None, None, None, None)),
            format=pyoxigraph.RdfFormat.RDF_XML,
        ).decode("utf-8")
        onto = pyhornedowl.open_ontology_from_string(rdfxml, serialization="rdf")
        owx = onto.save_to_string(serialization="owx")
        # horned-owl's RDF reader drops owl:AllDisjointClasses; reinstate it in the
        # OWL/XML fed to Konclude so disjointness-dependent inferences survive.
        import disjoint_fix
        owx = disjoint_fix.owl_xml_with_disjointness(owx, store)

        tmp = tempfile.mkdtemp()
        in_owx, out_owx = os.path.join(tmp, "in.owx"), os.path.join(tmp, "out.owx")
        try:
            with open(in_owx, "w") as fh:
                fh.write(owx)
            subprocess.run([os.getenv("KONCLUDE_BIN", "Konclude"),
                            "classification", "-w", "AUTO", "-i", in_owx, "-o", out_owx],
                           check=True, capture_output=True, timeout=600)

            with open(out_owx, encoding="utf-8") as fh:
                parents, unsatisfiable, inconsistent = _parse_taxonomy(fh.read())
        finally:
            _sh.rmtree(tmp, ignore_errors=True)

        asserted: set[tuple[str, str]] = set()
        classes: set[str] = set()

        # Collect asserted subClassOf from the input store.
        RDFS_SUB_NN = pyoxigraph.NamedNode("http://www.w3.org/2000/01/rdf-schema#subClassOf")
        OWL_EQUIV = pyoxigraph.NamedNode("http://www.w3.org/2002/07/owl#equivalentClass")
        direct_sup: dict[str, list[str]] = defaultdict(list)
        for q in store.quads_for_pattern(None, RDFS_SUB_NN, None, None):
            if isinstance(q.subject, pyoxigraph.NamedNode) and isinstance(q.object, pyoxigraph.NamedNode):
                classes.add(q.subject.value); classes.add(q.object.value)
                if q.subject.value != q.object.value:
                    asserted.add((q.subject.value, q.object.value))
                    direct_sup[q.subject.value].append(q.object.value)

        # Asserted owl:equivalentClass pairs are also asserted subsumption in
        # both directions — exclude them from `superclasses` and surface the
        # partner in `direct_superclasses` (mirrors rustdl_backend.py /
        # whelk_classifier._project_finalize).
        for q in store.quads_for_pattern(None, OWL_EQUIV, None, None):
            if isinstance(q.subject, pyoxigraph.NamedNode) and isinstance(q.object, pyoxigraph.NamedNode):
                s, o = q.subject.value, q.object.value
                if s != o:
                    asserted.add((s, o))
                    asserted.add((o, s))
                    if o not in direct_sup[s]:
                        direct_sup[s].append(o)

        # Konclude's output only carries direct edges, not the full transitive closure.
        superclasses = _transitive_superclasses(parents, asserted)

        subclasses: dict[str, list[str]] = defaultdict(list)
        for c, sups in superclasses.items():
            for s in sups:
                subclasses[s].append(c)
        direct_subs: dict[str, list[str]] = defaultdict(list)
        for c, sups in direct_sup.items():
            for s in sups:
                direct_subs[s].append(c)

        classes.discard(OWL_THING); classes.discard(OWL_NOTHING)
        return ClassificationResult(
            version_id=version_id,
            classified_at=datetime.now(timezone.utc).isoformat(),
            class_count=len(classes),
            superclasses=dict(superclasses),
            subclasses=dict(subclasses),
            direct_superclasses={k: sorted(v) for k, v in direct_sup.items()},
            direct_subclasses=dict(direct_subs),
            unsatisfiable=unsatisfiable,
            proof_traces={},
            duration_ms=round((time.monotonic() - t0) * 1000, 1),
            inconsistent=inconsistent,
        )

    def justify(self, ntriples, sub, sup, max_justifications, version_id=None):
        raise NotImplementedError("Konclude has no justification facility")
