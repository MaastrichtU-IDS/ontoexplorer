"""kobayashi-marust (km) backend — prebuilt Rust binary subprocess.

km is a sound consequence-based reasoner for SROIQ / OWL 2 DL. We build
OWL/XML (same conversion Konclude uses), prepare it for km (km_owx_fix), convert
it to functional syntax and run `km classify`, which emits JSON:

    {"consistent": bool,
     "subsumptions": [[sub_iri, sup_iri], ...],   # full transitive closure
     "unsatisfiable": [iri, ...],
     "dropped": int}                              # axioms dropped as out-of-fragment

km runs strict first. If it rejects the input as not OWL 2 DL (for example a
data literal outside its datatype's lexical space), the backend retries once
with `--lenient` and records that in `repairs` (``km_lenient_rewrites``, plus
``km_lenient_ignored_axioms`` and an incomplete result when km ignored logical
axioms).

Unlike Konclude, `subsumptions` is already the transitive closure of named
subsumptions (like whelk/rustdl), so no closure reconstruction is needed.
Classify + consistency only; km has soundness certificates, not user-facing
justifications.
"""
from __future__ import annotations

import os
import shutil
from registry import ReasonerInfo
from classifier import ClassificationResult

_KM_BIN = shutil.which("km")


def prepare_ofn_for_km(ntriples: str, version_id: str = ""):
    """N-Triples -> ``(ofn, repairs, store)``: the OWL functional syntax km reads,
    the repairs made on the way, and the loaded pyoxigraph store.

    Used by ``km classify`` here and by the /incremental sessions
    (incremental_km), so both see the same logical content.
    """
    import io
    import logging
    import pyoxigraph
    import pyhornedowl

    # Drop owl:imports marker triples. The stored graph already holds the
    # import closure materialised at ingest, so the markers are inert — but km
    # refuses to classify while any is present (exit 3, "unresolved
    # owl:imports"). Stripping them is lossless and lets km reason over the
    # same single graph every other backend uses. Shared with robot_backend.
    from imports_fix import strip_imports
    ntriples, removed_imports = strip_imports(ntriples)

    # NT -> RDF/XML -> OWL/XML -> functional syntax. Converting with
    # horned-owl rather than handing km RDF matches Konclude's proven path and
    # sidesteps km's stricter "RDF-to-OWL conversion must be complete or
    # decline" rule.
    store = pyoxigraph.Store()
    store.bulk_load(io.BytesIO(ntriples.encode("utf-8")),
                    format=pyoxigraph.RdfFormat.N_TRIPLES)
    # Make the graph readable for horned-owl. The rewrite of OWL 1 style class
    # definitions comes first: the shared repairs then declare the classes it uses.
    import input_repairs
    import km_input_fix
    repairs: dict = {}
    expanded = km_input_fix.expand_named_class_expressions(store)
    if expanded:
        repairs["expanded_class_definitions"] = expanded
    literals = km_input_fix.drop_annotation_data_literals(store)
    if literals:
        repairs["annotation_data_literals"] = literals
    repairs.update(input_repairs.apply_input_repairs(store, "km", version_id))
    rdfxml = pyoxigraph.serialize(
        (q.triple for q in store.quads_for_pattern(None, None, None, None)),
        format=pyoxigraph.RdfFormat.RDF_XML,
    ).decode("utf-8")
    onto = pyhornedowl.open_ontology_from_string(rdfxml, serialization="rdf")
    owx = onto.save_to_string(serialization="owx")
    # horned-owl's RDF reader drops owl:AllDisjointClasses; reinstate it in the
    # OWL/XML fed to km so disjointness-dependent inferences survive.
    import disjoint_fix
    owx = disjoint_fix.owl_xml_with_disjointness(owx, store)
    # Feed km only the logical content: drop all annotations (km rejects
    # reserved annotation properties and non-OWL-2 literal types such as
    # xsd:date), drop declarations of built-in IRIs such as xsd:date (km
    # rejects them), and declare used-but-undeclared entities (km requires
    # it). All are lossless for classification, and all are still needed with
    # km v2.1.1. See km_owx_fix. Dropping the annotations also covers
    # horned-owl reading owl:versionIRI as a header annotation when it
    # precedes the owl:Ontology type triple (phillord/horned-owl#382).
    import km_owx_fix
    owx, _injected = km_owx_fix.prepare_owx_for_km(owx)
    # Hand km functional syntax: `km ofn`, which the /incremental sessions
    # run on this output, reads functional syntax only. (km v2.1.1 answers
    # the same on OWL/XML at the same speed; the old OWL/XML slow route,
    # km #7, is gone.)
    ofn = pyhornedowl.open_ontology_from_string(
        owx, serialization="owx").save_to_string(serialization="ofn")
    lost = km_input_fix.lost_definitions(store, ofn)
    if lost:
        logging.getLogger("reasoner-service").warning(
            "km_lost_definitions version_id=%s count=%d first=%s",
            version_id, len(lost), lost[:3])
        repairs["km_lost_definitions"] = len(lost)
    ofn = km_input_fix.individuals_first(ofn)
    if _injected:
        repairs["injected_km_declarations"] = len(_injected)
    if removed_imports:
        repairs["stripped_imports"] = removed_imports
    return ofn, repairs, store


class KmBackend:
    info = ReasonerInfo(
        name="km", profile="SROIQ / OWL 2 DL",
        capabilities=frozenset({"classify", "consistency"}),
        available=_KM_BIN is not None,
        version=os.getenv("KM_VERSION", ""),
        param_schema=(
            {"key": "route", "type": "enum", "default": "auto",
             "choices": ["auto", "manual", "default", "default8", "default1",
                         "production_all", "production_all8", "production_all1",
                         "cb_plain16", "cb_plain8", "cb_plain1",
                         "cb_absorb16", "cb_absorb8", "cb_absorb1",
                         "cb_trigger16", "cb_trigger8", "cb_trigger1",
                         "cb_absorb_portfolio16", "elc", "elc_cert"],
             "label": "Route",
             "help": "km reasoning strategy (km classify --route). 'auto' picks a "
                     "route from the ontology profile; the cb_*/elc/production_all "
                     "variants select specific consequence-based engines and "
                     "refuse ontologies they could only approximate (e.g. with "
                     "nominals or rules): use 'auto' for those."},
        ),
    )

    def classify_ntriples(
        self, ntriples: str, version_id: str, params: dict | None = None
    ) -> ClassificationResult:
        import json, re, time, tempfile, subprocess, os, logging, shutil as _sh
        from collections import defaultdict
        from datetime import datetime, timezone
        import pyoxigraph

        route = (params or {}).get("route", "auto")
        OWL_THING = "http://www.w3.org/2002/07/owl#Thing"
        OWL_NOTHING = "http://www.w3.org/2002/07/owl#Nothing"
        t0 = time.monotonic()

        ofn, repairs, store = prepare_ofn_for_km(ntriples, version_id)

        tmp = tempfile.mkdtemp()
        in_ofn = os.path.join(tmp, "in.ofn")
        # --iris full: report every entity by its full IRI even if the input
        # ever abbreviates names with Prefix declarations (km #8).
        cmd = [os.getenv("KM_BIN", "km"), "classify", "--route", route,
               "--format", "functional", "--iris", "full"]
        lenient = False
        try:
            with open(in_ofn, "w") as fh:
                fh.write(ofn)
            proc = subprocess.run(cmd + [in_ofn], capture_output=True, text=True,
                                  timeout=600)
            # Strict first. If km rejects the input as not OWL 2 DL (exit 2,
            # with its hint to use --lenient), retry once with --lenient, which
            # ignores the non-DL parts with a warning and classifies the rest.
            # The result says so in `repairs` (and is marked incomplete when
            # logical axioms were ignored), so curators can see it.
            if proc.returncode == 2 and "--lenient" in proc.stderr:
                logging.getLogger("reasoner-service").info(
                    "km_lenient_retry version_id=%s reason=%s",
                    version_id, proc.stderr.strip().splitlines()[0][:300])
                lenient = True
                proc = subprocess.run(cmd + ["--lenient", in_ofn], capture_output=True,
                                      text=True, timeout=600)
        finally:
            _sh.rmtree(tmp, ignore_errors=True)

        # Exit 3 is km's honest decline: the input is outside the supported
        # fragment, or (km >= v1.6) a forced route would drop constructs and only
        # approximate the answer. Anything else non-zero is a real failure.
        if proc.returncode == 3:
            raise ValueError(f"km declined: {proc.stderr.strip()}")
        if proc.returncode != 0:
            raise RuntimeError(
                f"km classify failed (exit {proc.returncode}): {proc.stderr.strip()}")

        result = json.loads(proc.stdout)
        # The conversion lost definitions, so km's answer is sound but may miss links.
        complete = "km_lost_definitions" not in repairs
        if lenient:
            # km lists each lenient rewrite, e.g. "ignored 3 axiom(s) outside
            # OWL 2 DL: ...", "accepted 1 unknown datatype occurrence(s) as free".
            # An ignored axiom, rule or data assertion can hide entailments. Ignored
            # annotations and the other rewrites change no answer.
            rewrites = [str(w) for w in result.get("lenient") or []]
            repairs["km_lenient_rewrites"] = max(len(rewrites), 1)
            ignored = sum(int(m.group(1)) for w in rewrites
                          for m in [re.match(r"ignored (\d+) (?!annotation)", w)] if m)
            if ignored:
                repairs["km_lenient_ignored_axioms"] = ignored
                complete = False
            logging.getLogger("reasoner-service").warning(
                "km_lenient version_id=%s rewrites=%s", version_id, rewrites)

        # Asserted subClassOf / equivalentClass from the input (to exclude from
        # the inferred `superclasses` and to fill `direct_superclasses` — mirrors
        # konclude_backend / rustdl_backend).
        RDFS_SUB = pyoxigraph.NamedNode("http://www.w3.org/2000/01/rdf-schema#subClassOf")
        OWL_EQUIV = pyoxigraph.NamedNode("http://www.w3.org/2002/07/owl#equivalentClass")
        RDF_TYPE = pyoxigraph.NamedNode("http://www.w3.org/1999/02/22-rdf-syntax-ns#type")
        OWL_CLASS = pyoxigraph.NamedNode("http://www.w3.org/2002/07/owl#Class")
        asserted: set[tuple[str, str]] = set()
        direct_sup: dict[str, list[str]] = defaultdict(list)
        classes: set[str] = set()
        for q in store.quads_for_pattern(None, RDFS_SUB, None, None):
            if isinstance(q.subject, pyoxigraph.NamedNode) and isinstance(q.object, pyoxigraph.NamedNode):
                classes.add(q.subject.value); classes.add(q.object.value)
                if q.subject.value != q.object.value:
                    asserted.add((q.subject.value, q.object.value))
                    direct_sup[q.subject.value].append(q.object.value)
        for q in store.quads_for_pattern(None, OWL_EQUIV, None, None):
            if isinstance(q.subject, pyoxigraph.NamedNode) and isinstance(q.object, pyoxigraph.NamedNode):
                s, o = q.subject.value, q.object.value
                classes.add(s); classes.add(o)
                if s != o:
                    asserted.add((s, o)); asserted.add((o, s))
                    if o not in direct_sup[s]:
                        direct_sup[s].append(o)
        for q in store.quads_for_pattern(None, RDF_TYPE, OWL_CLASS, None):
            if isinstance(q.subject, pyoxigraph.NamedNode):
                classes.add(q.subject.value)

        # km's `subsumptions` is the full closure of named pairs. Keep the
        # inferred-only edges: drop self, owl:Thing/Nothing endpoints, and
        # asserted pairs. owl:Nothing supers go to `unsatisfiable`.
        superclasses: dict[str, list[str]] = defaultdict(list)
        unsatisfiable: list[str] = list(result.get("unsatisfiable", []))
        for pair in result.get("subsumptions", []):
            sub, sup = pair[0], pair[1]
            classes.add(sub); classes.add(sup)
            if sup == OWL_NOTHING and sub != OWL_NOTHING:
                if sub not in unsatisfiable:
                    unsatisfiable.append(sub)
                continue
            if sub == sup or sub == OWL_NOTHING or sup == OWL_THING:
                continue
            if (sub, sup) in asserted:
                continue
            superclasses[sub].append(sup)

        superclasses = {k: sorted(set(v)) for k, v in superclasses.items() if v}

        subclasses: dict[str, list[str]] = defaultdict(list)
        for c, sups in superclasses.items():
            for s in sups:
                subclasses[s].append(c)
        direct_subs: dict[str, list[str]] = defaultdict(list)
        for c, sups in direct_sup.items():
            for s in sups:
                direct_subs[s].append(c)

        # km's `dropped` counts clauses outside the fragment it handled: with
        # dropped > 0 the answer is sound but may miss entailments (km
        # classify --help: "N > 0: incomplete answer"). Say so in the result,
        # not only in the log, so callers that rely on completeness can see it.
        dropped = int(result.get("dropped", 0) or 0)
        if dropped:
            logging.getLogger("reasoner-service").warning(
                "km_dropped_axioms version_id=%s dropped=%d (result may be incomplete)",
                version_id, dropped)
            repairs["km_dropped_axioms"] = dropped
            complete = False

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
            repairs=repairs,
            complete=complete,
            inconsistent=result.get("consistent") is False,
        )

    def justify(self, ntriples, sub, sup, max_justifications, version_id=None):
        raise NotImplementedError("km has no justification facility (soundness certificates only)")
