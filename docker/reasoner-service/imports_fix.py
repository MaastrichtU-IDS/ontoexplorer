"""Strip owl:imports marker triples from an N-Triples graph.

Every backend reasons over the single stored graph, which already holds the
import closure materialised at ingest; none of them resolves imports at reason
time. The inert ``owl:imports`` marker triples that remain are therefore
harmless to drop and actively unwanted:

  * ROBOT (OWL-API) would otherwise re-fetch each import IRI over the network,
    which hangs (no socket timeout) or conflicts (an import IRI resolving to
    content with a different ontology id). See robot_backend.

  * km refuses to classify while any ``owl:imports`` is present, declining
    (exit 3) with "cannot validate or reason over unresolved owl:imports;
    provide a self-contained ontology with its complete import closure" — even
    though the closure is already in the graph. See km_backend.

Stripping the markers leaves every backend classifying exactly the same single
graph the rest of the platform uses, so it is lossless for classification and
consistency.
"""
from __future__ import annotations

_OWL_IMPORTS = "<http://www.w3.org/2002/07/owl#imports>"


def strip_imports(ntriples: str) -> tuple[str, int]:
    """Drop owl:imports marker triples from N-Triples (line-based, one triple
    per line, predicate is the middle term). Returns (filtered_nt, removed)."""
    kept: list[str] = []
    removed = 0
    # Not splitlines(): that also splits at U+0085, U+2028 and other characters that
    # may occur inside a literal, which cuts the triple in two.
    for line in ntriples.removesuffix("\n").split("\n"):
        # predicate position: `<subject> <predicate> <object> .` — match the
        # imports IRI only as the predicate (space-delimited), never as object.
        parts = line.split(" ", 2)
        if len(parts) >= 2 and parts[1] == _OWL_IMPORTS:
            removed += 1
            continue
        kept.append(line)
    return ("\n".join(kept) + "\n", removed)
