"""rustdl backend (owl-dl-py PyO3 binding). Classify + native justify."""
from __future__ import annotations

import importlib.util
from registry import ReasonerInfo
from classifier import ClassificationResult


def _rustdl_version() -> str:
    try:
        import importlib.metadata as _md
        return _md.version("rustdl")
    except Exception:
        return ""


class RustdlBackend:
    info = ReasonerInfo(
        name="rustdl", profile="DL (SROIQ)",
        capabilities=frozenset({"classify", "consistency", "justify"}),
        available=importlib.util.find_spec("rustdl") is not None,
        version=_rustdl_version(),
        param_schema=(
            {"key": "saturation_only", "type": "bool", "default": False,
             "label": "EL saturation only",
             "help": "Skip the SROIQ tableau and classify via EL closure only. Can miss "
                     "unsatisfiable classes and other non-EL consequences, even on "
                     "ontologies in the EL profile. Used automatically only after a "
                     "timeout."},
            {"key": "per_pair_timeout_ms", "type": "int", "default": 200, "min": 0,
             "label": "Per-pair timeout (ms)",
             "help": "Max time per pairwise subsumption test in tableau mode. 0 = unbounded."},
            {"key": "global_timeout_ms", "type": "int", "default": 60000, "min": 0,
             "label": "Global timeout (ms)",
             "help": "Max total wall time in tableau mode; a run exceeding it returns "
                     "incomplete. 0 = unbounded."},
        ),
    )

    def classify_ntriples(
        self, ntriples: str, version_id: str, params: dict | None = None
    ) -> ClassificationResult:
        import io, time, os, logging
        from collections import defaultdict
        from datetime import datetime, timezone
        import pyoxigraph
        import rustdl

        params = params or {}
        saturation_only = bool(params.get("saturation_only", False))
        per_pair_timeout_ms = int(params.get(
            "per_pair_timeout_ms", os.getenv("RUSTDL_PER_PAIR_TIMEOUT_MS", "200")))
        global_timeout_ms = int(params.get(
            "global_timeout_ms", os.getenv("RUSTDL_GLOBAL_DEADLINE_MS", "60000")))

        OWL_THING = "http://www.w3.org/2002/07/owl#Thing"
        OWL_NOTHING = "http://www.w3.org/2002/07/owl#Nothing"
        t0 = time.monotonic()

        # NT -> RDF/XML (same conversion whelk_classifier uses).
        store = pyoxigraph.Store()
        store.bulk_load(io.BytesIO(ntriples.encode("utf-8")),
                        format=pyoxigraph.RdfFormat.N_TRIPLES)

        # Input repairs for horned-owl's strict RDF reader, applied before the
        # RDF/XML serialize so both the plain and disjoint_fix OWX paths see the
        # repaired graph. Each repair works around non-conformant published content
        # that would otherwise ABORT the parse; the counts are recorded on
        # `repairs` and surfaced as version metadata so curators can see the
        # ontology was patched to reason.
        repairs: dict = {}
        log = logging.getLogger("reasoner-service")

        # (1) extra rdf:type on the ontology node (voaf:Vocabulary / adms /
        # dcat …) — "Invalid annotation found". See ontology_type_fix.
        import ontology_type_fix
        _stripped = ontology_type_fix.strip_extra_ontology_types(store)
        if _stripped:
            repairs["stripped_ontology_types"] = _stripped
            log.info("rustdl_stripped_ontology_types version_id=%s removed=%s",
                     version_id, _stripped)

        # (2) owl:equivalentClass operand that is a used-but-undeclared class —
        # "Unknown entity in equivalent class statement". See equiv_class_fix.
        import equiv_class_fix
        _injected = equiv_class_fix.inject_equivalent_class_declarations(store)
        if _injected:
            repairs["injected_class_declarations"] = len(_injected)
            log.info("rustdl_injected_class_declarations version_id=%s count=%s",
                     version_id, len(_injected))

        # (3) owl:equivalentProperty / rdfs:subPropertyOf linking properties of
        # mismatched kind (object/data/annotation, or a bare rdf:Property) —
        # "Types of two properties do not match". See property_pun_fix.
        import property_pun_fix
        _dropped = property_pun_fix.drop_mismatched_property_axioms(store)
        if _dropped:
            repairs["dropped_property_axioms"] = _dropped
            log.info("rustdl_dropped_property_axioms version_id=%s count=%s",
                     version_id, _dropped)

        # (4) a triple whose PREDICATE is an RDF/XML reserved syntax term
        # (rdf:about, rdf:resource, …) — leaked RDF/XML syntax that the serialize
        # below cannot represent ("reserved syntax term is not allowed as a
        # predicate"), which aborts classification before reasoning. Carries no
        # OWL meaning, so dropping is lossless. See reserved_predicate_fix.
        import reserved_predicate_fix
        _dropped_reserved = reserved_predicate_fix.drop_reserved_syntax_predicate_triples(store)
        if _dropped_reserved:
            repairs["dropped_reserved_syntax_predicates"] = _dropped_reserved
            log.info("rustdl_dropped_reserved_syntax_predicates version_id=%s count=%s",
                     version_id, _dropped_reserved)

        # (5) a restriction whose onProperty is a kind horned-owl can't use in a
        # restriction (annotation / bare rdf:Property / undeclared) — "Unexpected
        # property kind in restriction" aborts the parse. Reconcile the property's
        # kind to what the restriction's filler requires. See restriction_property_fix.
        import restriction_property_fix
        _retyped = restriction_property_fix.reconcile_restriction_property_kinds(store)
        if _retyped:
            repairs["reconciled_restriction_properties"] = _retyped
            log.info("rustdl_reconciled_restriction_properties version_id=%s count=%s",
                     version_id, _retyped)

        rdfxml = pyoxigraph.serialize(
            (q.triple for q in store.quads_for_pattern(None, None, None, None)),
            format=pyoxigraph.RdfFormat.RDF_XML,
        )

        # saturation_only skips the SROIQ tableau and classifies via EL closure only.
        # Set by a reasoner profile, or by the API as the fallback after a timeout. The
        # per-pair/global bounds are irrelevant in that mode.
        if saturation_only:
            logging.getLogger("reasoner-service").info(
                "rustdl_saturation_only version_id=%s", version_id)

        def _classify(data, fmt):
            return rustdl.classify_bytes(
                data, format=fmt,
                per_pair_timeout_ms=per_pair_timeout_ms,
                global_timeout_ms=global_timeout_ms,
                saturation_only=saturation_only,
            )

        # horned-owl's RDF/XML reader drops owl:AllDisjointClasses, and rustdl's
        # rdf-xml path drops even pairwise disjointWith injected as a work-around,
        # so an ontology stating disjointness via AllDisjointClasses loses it and
        # under-classifies (e.g. cardinality-covering defined classes). When such
        # axioms are present, reinstate them via OWL functional syntax — which
        # rustdl parses faithfully — falling back to the plain RDF/XML path if the
        # OFN build fails (never worse than before). See disjoint_fix.
        import disjoint_fix
        cls = None
        if disjoint_fix.has_all_disjoint_classes(store):
            try:
                # OWL/XML (not OFN): py-horned-owl's OFN serializer panics on some
                # multi-byte UTF-8. Catch BaseException — a pyo3 PanicException is
                # NOT an `Exception` subclass, so a serializer panic here would
                # otherwise kill the whole classify subprocess instead of falling
                # back. On any failure we drop to the plain RDF/XML path, which
                # classifies without the disjointness rather than crashing.
                owx = disjoint_fix.owl_xml_with_disjointness_from_rdf(rdfxml, store)
                cls = _classify(owx.encode("utf-8"), "owx")
            except BaseException:  # noqa: BLE001 — includes pyo3 PanicException
                logging.getLogger("reasoner-service").warning(
                    "rustdl_disjoint_owx_fallback version_id=%s", version_id,
                    exc_info=True)
                cls = None
        if cls is None:
            cls = _classify(rdfxml, "rdf-xml")

        # Asserted subClassOf pairs (to exclude from the inferred `superclasses`).
        RDFS_SUB = pyoxigraph.NamedNode("http://www.w3.org/2000/01/rdf-schema#subClassOf")
        OWL_EQUIV = pyoxigraph.NamedNode("http://www.w3.org/2002/07/owl#equivalentClass")
        asserted: set[tuple[str, str]] = set()
        direct_sup: dict[str, list[str]] = defaultdict(list)
        for q in store.quads_for_pattern(None, RDFS_SUB, None, None):
            if isinstance(q.subject, pyoxigraph.NamedNode) and isinstance(q.object, pyoxigraph.NamedNode):
                if q.subject.value != q.object.value:
                    asserted.add((q.subject.value, q.object.value))
                    direct_sup[q.subject.value].append(q.object.value)

        # Asserted owl:equivalentClass pairs are also asserted subsumption in
        # both directions — exclude them from `superclasses` and surface the
        # partner in `direct_superclasses` (mirrors whelk_classifier._project_finalize).
        for q in store.quads_for_pattern(None, OWL_EQUIV, None, None):
            if isinstance(q.subject, pyoxigraph.NamedNode) and isinstance(q.object, pyoxigraph.NamedNode):
                s, o = q.subject.value, q.object.value
                if s != o:
                    asserted.add((s, o))
                    asserted.add((o, s))
                    if o not in direct_sup[s]:
                        direct_sup[s].append(o)

        classes = [c for c in cls.classes if c not in (OWL_THING, OWL_NOTHING)]

        # Build the inferred transitive `superclasses` closure.
        #
        # We must NOT call cls.superclasses_of(c) per class: that recomputes a
        # traversal each call (~48 ms/call measured on GO), so ~52k classes take
        # ~40 min and several GB — the reason GO appeared to "hang". Instead read
        # the precomputed DIRECT inferred subsumers (cls.direct_subsumers(c) is
        # ~0.003 ms/call) once, then compute the transitive closure ourselves in
        # a single near-linear pass. Verified on GO to reproduce superclasses_of
        # exactly (0 mismatches over a 1.4k-class sample) in ~0.5s total.
        #
        # An unsatisfiable class is below every class, which says nothing about it and
        # can add millions of links. Give it only what follows from its asserted
        # parents; `unsatisfiable` reports the rest.
        unsatisfiable = set(cls.unsatisfiable)
        direct_inf: dict[str, list[str]] = {
            c: [s for s in (direct_sup.get(c, ()) if c in unsatisfiable
                            else cls.direct_subsumers(c))
                if s not in (c, OWL_THING, OWL_NOTHING)]
            for c in classes
        }
        _closure: dict[str, set[str]] = {}
        _state: dict[str, int] = {}  # 0/absent = unvisited, 1 = on-stack, 2 = done

        def _ancestors(start: str) -> set[str]:
            # Iterative DFS post-order so deep GO hierarchies can't blow the
            # Python recursion limit; memoized so each node is expanded once.
            stack = [(start, iter(direct_inf.get(start, ())))]
            _state[start] = 1
            while stack:
                node, it = stack[-1]
                advanced = False
                for parent in it:
                    if _state.get(parent, 0) == 0:
                        _state[parent] = 1
                        stack.append((parent, iter(direct_inf.get(parent, ()))))
                        advanced = True
                        break
                if advanced:
                    continue
                stack.pop()
                acc: set[str] = set()
                for parent in direct_inf.get(node, ()):  # noqa: PLR1704
                    acc.add(parent)
                    acc |= _closure.get(parent, set())
                _closure[node] = acc
                _state[node] = 2
            return _closure[start]

        # direct_subsumers(c) leaves out the classes equivalent to c, so add them.
        # Not for unsatisfiable classes, which are all equivalent to each other.

        superclasses: dict[str, list[str]] = {}
        for c in classes:
            if _state.get(c, 0) != 2:
                _ancestors(c)
            ancestors = _closure[c]
            if c not in unsatisfiable:
                ancestors = ancestors.union(cls.equivalent_classes(c))
            inferred = [s for s in ancestors if s != c and s != OWL_THING and (c, s) not in asserted]
            if inferred:
                superclasses[c] = inferred

        subclasses: dict[str, list[str]] = defaultdict(list)
        for c, sups in superclasses.items():
            for s in sups:
                subclasses[s].append(c)

        direct_subs: dict[str, list[str]] = defaultdict(list)
        for c, sups in direct_sup.items():
            for s in sups:
                direct_subs[s].append(c)

        if not cls.complete:
            logging.getLogger("reasoner-service").warning(
                "rustdl_incomplete version_id=%s timed_out_pairs=%s",
                version_id, cls.timed_out_pairs)
        consistency_undetermined = bool(cls.consistency_undetermined)
        if consistency_undetermined:
            logging.getLogger("reasoner-service").warning(
                "rustdl_consistency_undetermined version_id=%s", version_id)

        return ClassificationResult(
            version_id=version_id,
            classified_at=datetime.now(timezone.utc).isoformat(),
            class_count=len(classes),
            superclasses=dict(superclasses),
            subclasses=dict(subclasses),
            direct_superclasses={k: sorted(v) for k, v in direct_sup.items()},
            direct_subclasses=dict(direct_subs),
            unsatisfiable=list(cls.unsatisfiable),
            proof_traces={},
            duration_ms=round((time.monotonic() - t0) * 1000, 1),
            repairs=repairs,
            complete=bool(cls.complete),
            inconsistent=bool(cls.inconsistent),
            consistency_undetermined=consistency_undetermined,
        )

    def justify(self, ntriples: str, sub: str, sup: str,
                max_justifications: int, version_id: str | None = None
                ) -> tuple[list[list[str]], str]:
        import logging
        import os
        import tempfile
        import rustdl

        OWL_NOTHING = "http://www.w3.org/2002/07/owl#Nothing"
        query = ["unsat", sub] if sup == OWL_NOTHING else ["subclass", sub, sup]

        def _run(path: str) -> list[list[str]]:
            if max_justifications == 1:
                one = rustdl.justify(path, query)
                return [one] if one else []
            return rustdl.justify_all(path, query, max_justifications)

        # rustdl.justify re-parses + re-classifies on every call (no reuse API).
        # Feeding it the OWL-functional (.ofn) serialization instead of RDF/XML
        # is materially faster (smaller source, faster parser) — measured ~45s ->
        # ~32s of internal time on GO — and we cache the .ofn per version so the
        # ~14s pyhornedowl build is paid once, not per justify. On any failure of
        # the .ofn path we fall back to the original RDF/XML materialisation, so
        # correctness never depends on the round-trip succeeding.
        ofn = self._version_ofn(ntriples, version_id)
        if ofn is not None:
            fd, path = tempfile.mkstemp(suffix=".ofn")
            try:
                with os.fdopen(fd, "w") as fh:
                    fh.write(ofn)
                return _run(path), "manchester"
            except Exception:
                logging.getLogger("reasoner-service").warning(
                    "rustdl_justify_ofn_fallback version_id=%s", version_id,
                    exc_info=True)
            finally:
                os.unlink(path)

        # Fallback: materialise the NT as RDF/XML (.rdf) and justify from that.
        path = self._materialise_rdfxml(ntriples)
        try:
            return _run(path), "manchester"
        finally:
            os.unlink(path)

    @staticmethod
    def _materialise_rdfxml(ntriples: str) -> str:
        """NT -> RDF/XML on disk; returns the temp file path (caller unlinks)."""
        import io, os, tempfile
        import pyoxigraph
        store = pyoxigraph.Store()
        store.bulk_load(io.BytesIO(ntriples.encode("utf-8")),
                        format=pyoxigraph.RdfFormat.N_TRIPLES)
        import reserved_predicate_fix
        reserved_predicate_fix.drop_reserved_syntax_predicate_triples(store)
        rdfxml = pyoxigraph.serialize(
            (q.triple for q in store.quads_for_pattern(None, None, None, None)),
            format=pyoxigraph.RdfFormat.RDF_XML,
        )
        fd, path = tempfile.mkstemp(suffix=".rdf")
        with os.fdopen(fd, "wb") as fh:
            fh.write(rdfxml)
        return path

    @staticmethod
    def _version_ofn(ntriples: str, version_id: str | None) -> str | None:
        """The version's OWL-functional serialization, cached in Redis. Built
        lazily (NT -> RDF/XML -> pyhornedowl -> .ofn) on first use, then reused.
        Returns None if it cannot be built or pyhornedowl is unavailable."""
        import logging
        log = logging.getLogger("reasoner-service")
        try:
            from cache import load_ontology_ofn, store_ontology_ofn
        except Exception:
            return None
        if version_id:
            try:
                cached = load_ontology_ofn(version_id)
                if cached is not None:
                    return cached
            except Exception:
                log.warning("rustdl_ofn_cache_read_failed version_id=%s",
                            version_id, exc_info=True)
        try:
            import io
            import pyoxigraph
            import pyhornedowl
            store = pyoxigraph.Store()
            store.bulk_load(io.BytesIO(ntriples.encode("utf-8")),
                            format=pyoxigraph.RdfFormat.N_TRIPLES)
            import reserved_predicate_fix
            reserved_predicate_fix.drop_reserved_syntax_predicate_triples(store)
            rdfxml = pyoxigraph.serialize(
                (q.triple for q in store.quads_for_pattern(None, None, None, None)),
                format=pyoxigraph.RdfFormat.RDF_XML,
            )
            onto = pyhornedowl.open_ontology_from_string(
                bytes(rdfxml).decode("utf-8", "replace"), "rdf")
            ofn = onto.save_to_string("ofn")
        except Exception:
            log.warning("rustdl_ofn_build_failed version_id=%s", version_id,
                        exc_info=True)
            return None
        if version_id:
            try:
                store_ontology_ofn(version_id, ofn)
            except Exception:
                log.warning("rustdl_ofn_cache_write_failed version_id=%s",
                            version_id, exc_info=True)
        return ofn
