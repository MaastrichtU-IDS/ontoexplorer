# KM (`--lenient`) vs rustdl over the full catalogue

> **Corrected 24 December 2026.** The first version of this report (20 December)
> blamed rustdl for large "consistency blow-ups" and gave an agreement rate of
> 90.0%. Both were wrong. The blow-ups came from how the two results were
> compared, and most of the remaining differences came from OntoExplorer's
> wrapper around rustdl. See [What changed](#what-changed).
>
> **Updated 25 December 2026.** Three ontologies counted under "links that rustdl
> misses" are inconsistent, and rustdl is right about them. That leaves 246 missed
> links in 7 versions, not 408 in 10. The 18 versions still in question were rerun
> with rustdl 0.8.2, which gave the same answers as 0.8.1.

## Scope

All 2,164 catalogue versions were classified by both reasoners on the same
repaired asserted triples (19 to 20 December 2026), using rustdl 0.4.44 and km
2.1.0. The comparison covers named-class superclass links, inferred and asserted,
excluding `owl:Thing`. It uses the versions where both reasoners returned a result
marked complete.

The 225 versions that differed were then rerun with the original reasoner versions
and with rustdl 0.8.1 and km 2.1.1. Konclude 0.7.0 served as a third reasoner.

## Headline numbers (rustdl 0.4.44, km 2.1.0)

| | Versions | Share |
|---|---|---|
| Both returned a result | 1,999 | |
| Both results complete | 1,916 | 100% |
| **Reasoners agree** | **1,825** | **95.3%** |
| of which reported identically | 1,690 | |
| of which unsatisfiable classes only listed differently | 39 | |
| of which links dropped by OntoExplorer's rustdl wrapper | 96 | |
| **Reasoners disagree** | **88** | **4.6%** |
| Not determined (km did not return a result when rerun) | 3 | 0.2% |

| The 88 disagreements | Versions |
|---|---|
| Different unsatisfiable classes, or a different verdict on consistency | 15 |
| rustdl misses links | 13 |
| km misses links only | 60 |

Three of the 13 versions where rustdl misses links also have links that km misses.
Another three of the 13 (`hasco`, `hhear_properties`, `sco-2`) are inconsistent, which
neither km nor Konclude found (finding 3). They still count as disagreements.

## Findings

### 1. The reported blow-ups were not errors

An unsatisfiable class is a subclass of every class. rustdl's result listed all of
those links, while km's listed the class once, as unsatisfiable. Counting links
therefore made identical answers look very different:

| Ontology | Links only in rustdl's result | Unsatisfiable classes: rustdl, km, Konclude |
|---|---|---|
| `pts` | 7,116,505 | 1,350, 1,350, 1,350 |
| `ncro` | 1,474,902 | 2,484, 2,484, 2,484 |
| `fobi` | 175,443 | 148, 148, 148 |
| `ontolurgences` | 160,211 | 16, 16, 16 |

In `ontolurgences`, 16 further links were dropped by the wrapper (finding 2).
Leaving out classes that either reasoner finds unsatisfiable reduces the links found
only by rustdl from 9,449,065 to 1,220 in the 222 versions that could be compared.

### 2. OntoExplorer's rustdl wrapper drops equivalent classes

`rustdl_backend.py` builds superclasses from `direct_subsumers`, which does not
include classes equivalent to the one asked about. If A, B and C are equivalent,
the links between them are lost unless they were asserted.

rustdl 0.8.1 itself returns 280,801 of the 281,209 links (99.9%) that appeared to be
missing from its results. **This affects the inferred links that OntoExplorer
stores**, and was still present in release 0.4.257.

### 3. Links that rustdl misses

rustdl 0.8.1 and 0.8.2 miss 246 links in 7 versions, all derived by both km and
Konclude:

| Versions | Links |
|---|---|
| `uo`, `teo`, `enanomapper` (2 versions) | 54 each, the same 54 pairs |
| `untitled-ontology-26` | 28 |
| `mfmo`, `deliverycontext` | 1 each |

The same 54 pairs also appeared to be missing from `hasco`, `hhear_properties` and
`sco-2`, which brought the earlier total to 408 in 10 versions. Those three are
inconsistent, so every link follows and these are not separate misses. `sh:namespace`
has range `xsd:anyURI`, but one of its values is a plain string. rustdl finds this
when it reads the RDF/XML. OntoExplorer sends it OWL/XML for these ontologies, because
they use `owl:AllDisjointClasses`. From that, rustdl gives up on the consistency check
and says so (`consistency_undetermined`), but the wrapper ignored the flag. Both km and
Konclude reported all three as consistent.

The original version, 0.4.44, missed 34,686 links in 14 versions, still counting the
three inconsistent ones. Of these, 30,282 were in `thyroid_cancer_ontology` and 3,969
in `roo`; 0.8.1 finds both sets. The
other 228,600 links that seemed to be missing from `thyroid_cancer_ontology` were
dropped by the wrapper. The first report called this case a km blow-up, but
Konclude derives every link that km found.

### 4. Different verdicts on unsatisfiable classes and consistency

Fifteen versions differed with the original reasoner versions:

- **rustdl missed something that Konclude confirms (10):** `npo`, `gprov`,
  `sulo-pizza`, `media`, `ns-8`, `ebo-environmental-biorafinery-ontology`, `ssso`,
  `roo`, `ocre`, `nyon`. rustdl 0.8.1 resolves the last three. In the first five,
  km and Konclude find the ontology inconsistent and rustdl 0.8.1 and 0.8.2 do not.
  In `ssso` the missed class is declared disjoint with itself. `ns-8` has such a class
  too, which is probably the cause there. rustdl ignores that axiom.
- **km missed something that Konclude confirms (4):** `owl-4`, `hht`, `algorithms`
  and `0-1-10`. km 2.1.1 still misses all four. For `0-1-10`, rustdl has moved the
  wrong way: 0.4.44 found the ontology inconsistent, as Konclude does, but 0.8.1 and
  0.8.2 do not. According to 0.4.44, the conflict is a boolean value for a subproperty
  of `rdfs:comment`, which the ontology restricts to strings. The ontology declares
  `rdfs:comment` as a data property, which OWL 2 DL does not allow, so this may be a
  deliberate change in rustdl.
- **Only km (1):** `chemrof` has one class that km finds unsatisfiable. Konclude does
  not, but rustdl 0.8.1 now does.

rustdl 0.8.1 also finds `sri` and `adicap` inconsistent, while km and Konclude do
not. Reducing each to a minimal set of axioms shows that rustdl is right. `sri` uses
`level` as both a dimension and a measure, which the RDF Data Cube vocabulary
declares disjoint. `adicap` has a string value where SHACL requires `xsd:anyURI`.

### 5. Links that km misses

With the current versions, km misses 1,145 links in 62 versions, of which Konclude
derives 1,028. Most (907) have an RDF, RDFS or OWL built-in class such as
`rdfs:Resource` as the superclass. The first report described these as a rustdl
design choice, but Konclude derives most of them too.

### 6. rustdl crashes under a memory cap

Eleven versions crashed with rustdl 0.4.44. The rustdl maintainers traced the
882-triple case (`pghdprovo`) to setting up the thread pool under an address-space
limit, not to memory use during reasoning. In a rerun with a 7 GiB limit, rustdl
0.8.1 completed 8 of the 11. Two (`urn-uuid-0401a746-814a...` with 4,887 triples, and
`sto-2`) did not crash but had not finished after 95 seconds. `obo-omit` (393,365
triples) still aborted.

## km failures

km failed on 164 versions in the first run. These were not rechecked:

- 32 where `km_backend` read a warning about ignored annotations as a refusal
- 29 timeouts at 600 seconds, on large ontologies
- 14 RDF/XML validity errors that remained after the repairs
- about 20 syntax errors from km's functional-syntax parser
- 10 crashes or out-of-memory failures, and 1 memory error

## How to read these results

- **Konclude and km are not fully independent.** OntoExplorer converts the input
  for both in the same way, and that conversion can lose axioms, as `sri` and
  `adicap` suggest. Both also miss the inconsistency in `hasco`, `hhear_properties`
  and `sco-2`. A link that one of them derives is good evidence. A link that it
  does not derive is not evidence against it.
- **Agreement was not fully rechecked.** Of the 1,691 versions that first appeared
  to agree, 1,679 were rerun with the original versions, which revealed one hidden
  disagreement (`ns-8`). Two of them came back incomplete. The 12 versions with more
  than 300,000 triples were not rerun. All 14 are counted as agreeing.
- **Current versions were only run on the 225 differing versions and `ns-8`**, so
  there is no catalogue-wide agreement rate for rustdl 0.8.1 and km 2.1.1.

## What changed

| First report | Correction |
|---|---|
| 90.0% agreement (1,724 of 1,916) | The 1,724 included 33 incomplete results. By that method the rate was 88.3% (1,691). Comparing the reasoners' actual answers gives 95.3%. |
| 225 real divergences | 88 |
| rustdl over-infers in `pts` and similar ontologies | Both reasoners agree |
| km blows up on `thyroid_cancer_ontology` | km is right; most links were lost in the wrapper |
| 11 rustdl memory blow-ups | At least the smallest was a thread-pool failure; 8 of 11 now complete |
| Built-in superclasses are a rustdl design choice | Konclude derives most of them too |

| Second version (24 December) | Correction |
|---|---|
| rustdl 0.8.1 misses 408 links in 10 versions | 246 links in 7 versions; the other three are inconsistent |

## Data

The Postgres table `km_rustdl_diff` holds the first run, one row per version. Its
`km_only_pairs` and `rustdl_only_pairs` columns include both effects described in
findings 1 and 2, so they should not be read as reasoner errors.

The inputs and results for the 18 versions rerun with rustdl 0.8.2 are on the branch
`km-rustdl-issue-775-files`, in `tools/km-rustdl-diff/issue-775`.
