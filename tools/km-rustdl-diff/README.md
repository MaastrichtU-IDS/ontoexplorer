# KM vs rustdl differential oracle

A cross-reasoner differential that runs **both** reasoners used by the
reasoner-service — `rustdl` (primary, in-process native) and `km`
(kobayashi-marust, soundness-certified, external binary, run `--lenient`) —
over every version in the OntoExplorer catalogue, on the **identical repaired
triples**, and records where their classifications differ. A divergence is a
starting point for investigation, not proof of a bug in either reasoner.

First full run: 2,164 versions. On the 1,916 that both classified completely, the
reasoners agree on 95.3%, after correcting for the two problems below. Findings in [`REPORT.md`](REPORT.md); tracked upstream
at MaastrichtU-IDS/rustdl#775.

## What it compares

For each catalogue version it fetches the asserted triples from
`oxigraph-content`, applies the **5 rustdl repair shims** once
(`ontology_type_fix`, `equiv_class_fix`, `property_pun_fix`,
`reserved_predicate_fix`, `restriction_property_fix`) so both reasoners see
byte-identical input, runs each reasoner, and diffs the transitive named-class
superclass closure (inferred + asserted, excluding `owl:Thing`).

A **raw divergence** = both reasoners returned `ok` AND `complete`, yet the
closures differ (so neither incompleteness nor a crash explains it).

**Known problems with the raw counts** (see `REPORT.md`):

- Unsatisfiable classes are not compared separately. rustdl's result lists every
  superclass of such a class and km's does not, so identical answers can differ by
  millions of pairs.
- `rustdl_backend` drops inferred links between equivalent classes, which then
  show up as km-only pairs.

## Architecture

`km_rustdl_diff.py` is a stateless stdout worker. Per version it forks **4
sequential capped child processes** — fetch, repair, rustdl, km — handing the
N-Triples between them **on disk**, so the long-lived parent never holds a big
ontology and each reasoner's memory is reclaimed before the next starts. This
is essential: rustdl is an in-process native lib and a pathological ontology
makes it request 8–16 GiB and `abort()` (SIGABRT) — isolating it in a child
turns a shard-fatal crash into a recorded `child_crash`. `RLIMIT_AS` is
per-process, and the km child spawns the km binary as a subprocess, so the km
cap must be < pod_limit / 2. Caps are env-tunable (`RUSTDL_CAP_GB`,
`KM_CAP_GB`, `AUX_CAP_GB`, `CHILD_WALL`, `RUSTDL_GLOBAL_MS`,
`PER_ITEM_TIMEOUT`).

It emits one `RESULT {json}` line per version. The pods are disposable; the
**Postgres table `km_rustdl_diff` is the durable store** (one row/version:
statuses, counts, completeness flags, `rustdl_only_pairs`/`km_only_pairs`,
15-pair samples each side, repairs, timings). Upserts are idempotent, so a
died shard is relaunched on the versions not yet in the table — resume = skip
done.

## Files

| file | role |
|------|------|
| `km_rustdl_diff.py` | the worker (fork-isolated fetch/repair/rustdl/km per version) |
| `km-lenient` | `KM_BIN` wrapper that adds `--lenient` |
| `job-shard.tmpl` | 6Gi/4cpu shard Job template (small/medium versions) |
| `job-big.tmpl` | 12Gi Job template with per-child caps (large tail) |
| `harvest.py` | stdin RESULT lines -> upsert SQL for `km_rustdl_diff` |
| `harvest-all.sh` | auto-discover shard Jobs, harvest all logs, print summary |
| `repair.py` | export one version's **repaired RDF/XML** (exactly what rustdl core parsed) for a standalone reproducer |
| `REPORT.md` | ranked findings from the first full run |

## Running (namespace `ontoexplorer-dev`)

1. Build the remaining-versions list (`select id from versions where id not in
   (select version_id from km_rustdl_diff)`), split into shards, load each as a
   configmap `kmdiff-<shard>`.
2. Launch Jobs from `job-shard.tmpl` / `job-big.tmpl` (label `app=kmdiff-shard`).
   Pods run the reasoner-service image (bundles km); they only need network to
   `oxigraph-content:7878`.
3. `sh harvest-all.sh` each tick — it discovers Jobs, greps `RESULT`, upserts,
   and prints total / both-ok / agree / real-divergent / km-timeout.
4. Relaunch any died shard on the versions still missing from the table.

## Extracting a reproducer

`repair.py <graph-iri>` (run in a reasoner-service pod — it has pyoxigraph and
the fix modules) fetches a version's triples, applies the 5 shims, and writes
the repaired RDF/XML to stdout. Graph IRI is
`urn:ontology:<ontology_id>:<version_id>`. The output reproduces directly:

```python
rustdl.classify_bytes(data, format="rdf-xml",
                      per_pair_timeout_ms=200, global_timeout_ms=300000)
```
