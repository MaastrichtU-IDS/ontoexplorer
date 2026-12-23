# KM(--lenient) vs rustdl differential — catalogue oracle (FINAL, complete)

Scope: **all 2,164** catalogue versions classified by **both** reasoners on the
identical repaired asserted triples.
rustdl params: per_pair 200ms, global 180–300s. km: `--lenient`, route auto.
"Real divergence" = both reasoners returned **ok AND complete**, yet their named-class
superclass closures differ (so neither incompleteness nor a crash explains it).

## Headline numbers (final, all 2,164)
| | |
|---|---|
| Both classified ok | 1,999 |
| Both ok **and complete** | 1,916 |
| **Agree** (identical closure) | 1,724 — **90.0%** of both-complete |
| **Real divergences** | **225** (11.7% of both-complete) |
| Direction | 102 rustdl-only · 103 km-only · 20 both |
| rustdl memory-blowup crashes | 11 |
| km failed (error/crash/timeout) | 164 |

The extreme-large tail (>250k triples) added **zero** new real divergences, as
expected: on those, rustdl runs incomplete and km times out/errors, so neither
produces a complete classification to compare.

Roughly balanced direction: neither reasoner is uniformly the "bigger" one.

## rustdl findings, ranked (what to fix)

### 1. Soundness/consistency blow-ups — TOP priority
A handful of ontologies where one reasoner derives a **massive** set of
subsumptions the other (complete) reasoner rejects — the signature of an
**inconsistency detected by one side only** (inconsistent ⇒ everything subsumes
everything):
- **68,769 triples → 7,116,505 rustdl-only pairs, 0 km-only.** rustdl infers cross-namespace nonsense like `obo:IEV_0000522 ⊑ scai:PWDICT#ID3071`; km's closure is clean. rustdl is over-inferring near-universally — likely its trusted-consistency wedge called the ontology consistent when it is not.
- **24,304 t → 1,474,902 rustdl-only**, **31,870 t → 175,443**, **95,612 t → 160,211** — same shape.
- **Inverse (km blows up, rustdl sane):** 7,432 t → 258,882 **km-only** (thyroid_cancer_ontology). Here km derives the universal closure and rustdl stays bounded.

These are the most important: rustdl and km **disagree on consistency** for these ontologies. Each is a soundness-critical reproducer.

### 2. rustdl memory-blowup crashes — 11 ontologies (contained, recorded)
rustdl's in-process saturation requested more memory than the cap and aborted
(SIGABRT). Sizes: **882**, 1,708, 3,415, 4,887, 19,967, 33,390, 42,884, 43,986,
112,711, 266,664, 393,365 triples. The **882-triple** case (requested 16 GiB) is
a minimal reproducer of a rustdl memory explosion.

### 3. Metamodeling (rdfs:Resource / rdfs:Class) — systematic, lower severity
Of sampled rustdl-only pairs: 266 are `⊑ rdfs:Resource`, 54 `⊑ rdfs:Class`, 17
`⊑ BFO upper`. rustdl asserts these metamodeling supers; km's DL semantics don't.
A design decision, not necessarily a bug — but it accounts for a steady slice of
disagreements and should be made deliberate.

### 4. rustdl incompleteness (where km is complete and finds more)
Most of the 103 km-only (rustdl complete) cases outside the blow-ups are small —
km found real subsumptions rustdl missed. Since km is soundness-certified, these
point at **rustdl under-inference** on specific constructs. ~986 sampled pairs are
intra-ontology (not metamodeling) — defined-class / EL-closure gaps.

## km-side limitations surfaced (affect coverage, not rustdl)
- `km:ignored-annotations-warning` ×32 — `--lenient` prints a warning that
  `km_backend`'s output parser treats as "declined". Fixable in km_backend.
- `TimeoutExpired` ×29 (600 s) on large ontologies.
- `ParseError rdf-xml ValidityError` ×14 — residual #347-type conversion failures
  even after repairs.
- `SyntaxError: Parser error at line N` ×~20 — km's OFN parser chokes on specific
  lines (km parser bugs).
- child crash/OOM ×10, MemoryError ×1.

## Data location
Postgres `km_rustdl_diff` (one row/version): statuses, counts, completeness flags,
`rustdl_only_pairs`/`km_only_pairs`, 15-pair samples each side, repairs, timings.
