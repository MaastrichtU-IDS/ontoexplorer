# Files for MaastrichtU-IDS/rustdl#775

Inputs and results for the 18 versions still in question after the corrected report.

- `versions.tsv`: ontology name, ontology ID and version ID.
- `inputs/*.rdf.gz`: repaired RDF/XML from `../repair.py`, exported 2026-12-25. The triples match
  the inputs of the 2026-12-24 rerun (compared for all but the two `enanomapper` files; blank-node
  triples by count only).
- `inputs/*.owx.gz`: for the 6 versions with `owl:AllDisjointClasses`, our service sends rustdl this
  OWL/XML instead of the RDF/XML. Rebuilt from the RDF/XML with the service's `disjoint_fix`.
- `results/<file>.<format>.<rustdl version>.json`: every flag on the `Classification` object
  (class lists omitted). Settings: `per_pair_timeout_ms=200`, `global_timeout_ms=180000`.
- `missed_links.tsv`: the 408 links that km 2.1.1 and Konclude 0.7.0 derive and rustdl 0.8.1 did
  not, with the outcome for each version and format. In an inconsistent result every link counts as found.
- `minimal/`: small reproducers.
