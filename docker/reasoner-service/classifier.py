"""Classification result contract shared by every reasoner backend.

The legacy pure-Python rdflib CR1–CR6 EL classifier that used to live here was
retired — the EL role is covered by rustdl (EL saturation) and km, and DL by
rustdl/konclude. Only the result dataclass remains as the common return type.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ClassificationResult:
    version_id: str
    classified_at: str
    class_count: int
    superclasses: dict[str, list[str]]          # all inferred (not asserted)
    subclasses: dict[str, list[str]]            # inverse of superclasses
    direct_superclasses: dict[str, list[str]]   # asserted only
    direct_subclasses: dict[str, list[str]]     # asserted only (inverted)
    unsatisfiable: list[str]
    proof_traces: dict[str, list[dict]]         # "sub|sup" -> steps
    duration_ms: float
    # Input repairs the backend applied to let horned-owl's strict reader parse
    # the ontology (work-arounds for non-conformant published content). Maps a
    # repair kind to a count, e.g. {"stripped_ontology_types": 2,
    # "injected_class_declarations": 13}. Empty when nothing was repaired.
    # Surfaced as version metadata so curators can see the ontology was patched.
    repairs: dict[str, Any] = field(default_factory=dict)
    # Whether the classification is complete. rustdl's EL-saturation path sets this
    # False when a per-pair/global timeout left the closure partial; the caller uses
    # it to reject a silently-incomplete hierarchy. Defaults True so other backends
    # (konclude/km) and older cached results are treated as complete.
    complete: bool = True
    # The ontology has no model, so everything is entailed. Not the same as having
    # unsatisfiable classes, which a consistent ontology can have too.
    inconsistent: bool = False
    # The reasoner gave up on the consistency check, so `inconsistent=False` means
    # "not found inconsistent", not "consistent". rustdl reports this separately from
    # `complete`, which can still be True.
    consistency_undetermined: bool = False
