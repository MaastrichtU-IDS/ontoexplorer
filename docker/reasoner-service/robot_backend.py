"""ROBOT (OWL API) lenient-parse backend — last-resort recovery for ontologies
the strict Rust readers (horned-owl via rustdl/km) reject on parse/validity
grounds (e.g. "Unexpected property kind in restriction", invalid annotations,
property punning the repair chain can't reconcile).

ROBOT's OWL API loads non-conformant RDF leniently — it DROPS the handful of
unparseable triples (with a warning) instead of aborting the whole file — and
emits clean OWL functional syntax that horned-owl CAN parse. We then DELEGATE
classification to the rustdl backend on the cleaned ontology, so DL completeness
is preserved: ROBOT is only the parser, not the reasoner. (ELK would silently
under-classify — the ontologies that reach this path are overwhelmingly not in
the OWL 2 EL profile, since they failed the DL reasoner in the first place.)

This is a FALLBACK, never a front-end. It does strictly more work than the
native path and is lossy (drops triples), so it fires only once the native
readers have already failed on a parse/validity error — the same tier as the
backends' existing parse-repairs (disjoint_fix, property_pun_fix, …), just the
heaviest, tried last.

owl:imports are STRIPPED before ROBOT runs. The stored graph already holds the
ingest-materialised import closure, and the existing reasoners never resolve
imports; ROBOT is the only tool that would otherwise re-fetch them over the
network — which hangs indefinitely (OWL API sets no socket timeout) or conflicts
(an import IRI resolving to content with a different ontology id). Stripping the
inert marker triples keeps ROBOT classifying exactly the same single graph the
rest of the platform uses. Short JVM network timeouts and a hard subprocess
timeout are belt-and-suspenders so ROBOT can never wedge a worker.
"""
from __future__ import annotations

import os
import shutil
from registry import ReasonerInfo
from classifier import ClassificationResult

_OWL_IMPORTS = "<http://www.w3.org/2002/07/owl#imports>"
_ROBOT_JAR = os.getenv("ROBOT_JAR", "/opt/robot/robot.jar")
_JAVA_BIN = shutil.which("java")


def _robot_available() -> bool:
    return _JAVA_BIN is not None and os.path.isfile(_ROBOT_JAR)


def _strip_imports(ntriples: str) -> tuple[str, int]:
    """Drop owl:imports marker triples from N-Triples (line-based, one triple
    per line, predicate is the middle term). Returns (filtered_nt, removed)."""
    kept: list[str] = []
    removed = 0
    for line in ntriples.splitlines():
        # predicate position: `<subject> <predicate> <object> .` — match the
        # imports IRI only as the predicate (space-delimited), never as object.
        parts = line.split(" ", 2)
        if len(parts) >= 2 and parts[1] == _OWL_IMPORTS:
            removed += 1
            continue
        kept.append(line)
    return ("\n".join(kept) + "\n", removed)


class RobotBackend:
    info = ReasonerInfo(
        name="robot",
        profile="DL (SROIQ) via OWL-API lenient parse",
        capabilities=frozenset({"classify", "consistency"}),
        available=_robot_available(),
        version=os.getenv("ROBOT_VERSION", ""),
        param_schema=(
            {"key": "inner_reasoner", "type": "enum", "default": "rustdl",
             "choices": ["rustdl", "km"],
             "label": "Inner reasoner",
             "help": "Reasoner that classifies the ontology ROBOT cleaned. ROBOT "
                     "only repairs the parse (lenient OWL-API load, dropping "
                     "unparseable triples); the DL classification runs here."},
        ),
    )

    def classify_ntriples(
        self, ntriples: str, version_id: str, params: dict | None = None
    ) -> ClassificationResult:
        import logging
        import os as _os
        import re
        import subprocess
        import tempfile
        import shutil as _sh

        log = logging.getLogger("reasoner-service")
        params = dict(params or {})
        inner = params.pop("inner_reasoner", "rustdl")
        if inner not in ("rustdl", "km"):
            inner = "rustdl"

        if not _robot_available():
            raise RuntimeError(
                "robot backend unavailable (java or robot.jar missing)")

        heap = _os.getenv("ROBOT_XMX", "4g")
        timeout_s = int(_os.getenv("ROBOT_TIMEOUT_S", "600"))
        net_timeout_ms = _os.getenv("ROBOT_NET_TIMEOUT_MS", "5000")

        clean_nt, removed_imports = _strip_imports(ntriples)

        tmp = tempfile.mkdtemp()
        in_nt = _os.path.join(tmp, "in.nt")
        out_ofn = _os.path.join(tmp, "out.ofn")
        try:
            with open(in_nt, "w", encoding="utf-8") as fh:
                fh.write(clean_nt)
            cmd = [
                _JAVA_BIN, f"-Xmx{heap}",
                f"-Dsun.net.client.defaultConnectTimeout={net_timeout_ms}",
                f"-Dsun.net.client.defaultReadTimeout={net_timeout_ms}",
                "-jar", _ROBOT_JAR, "convert",
                "--input", in_nt, "--output", out_ofn,
            ]
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=timeout_s)
            except subprocess.TimeoutExpired:
                raise RuntimeError(
                    f"robot convert timed out after {timeout_s}s "
                    f"(version_id={version_id})")
            if proc.returncode != 0 or not _os.path.isfile(out_ofn):
                # ROBOT's own diagnostics land on stdout/stderr; surface a short tail.
                tail = (proc.stderr or proc.stdout or "").strip().splitlines()
                msg = " | ".join(tail[-3:]) if tail else "no output"
                raise RuntimeError(
                    f"robot convert failed (exit {proc.returncode}): {msg}")
            with open(out_ofn, encoding="utf-8") as fh:
                ofn = fh.read()
            # ROBOT reports dropped triples as:
            #   "Input ontology contains N triple(s) that could not be parsed:"
            m = re.search(
                r"contains (\d+) triple\(s\) that could not be parsed",
                (proc.stderr or "") + (proc.stdout or ""))
            dropped = int(m.group(1)) if m else 0
        finally:
            _sh.rmtree(tmp, ignore_errors=True)

        # ROBOT's clean OWL -> horned-owl (OFN reader accepts it where its RDF
        # reader rejected the original) -> clean N-Triples -> delegate to the
        # inner reasoner, which reuses its full result-building (closure, direct
        # subsumers, repairs). Proven: taxref (an original horned-owl RDF crash)
        # classifies complete=True through this path.
        import io
        import pyoxigraph
        import pyhornedowl
        onto = pyhornedowl.open_ontology_from_string(ofn, serialization="ofn")
        rdfxml = onto.save_to_string(serialization="rdf")
        store = pyoxigraph.Store()
        store.bulk_load(io.BytesIO(rdfxml.encode("utf-8")),
                        format=pyoxigraph.RdfFormat.RDF_XML)
        clean_delegate_nt = pyoxigraph.serialize(
            (q.triple for q in store.quads_for_pattern(None, None, None, None)),
            format=pyoxigraph.RdfFormat.N_TRIPLES,
        ).decode("utf-8")

        from registry import get_backend
        backend = get_backend(inner)
        log.info(
            "robot_lenient_parse version_id=%s inner=%s dropped_triples=%d "
            "stripped_imports=%d", version_id, inner, dropped, removed_imports)
        result = backend.classify_ntriples(clean_delegate_nt, version_id, params)

        # Record what ROBOT did as version metadata (surfaced to curators), on top
        # of any repairs the inner reasoner recorded.
        result.repairs = {
            **(result.repairs or {}),
            "robot_lenient_parse": 1,
            "robot_dropped_triples": dropped,
            "robot_stripped_imports": removed_imports,
            "robot_inner_reasoner": inner,
        }
        return result

    def justify(self, ntriples, sub, sup, max_justifications, version_id=None):
        raise NotImplementedError(
            "robot is a lenient-parse fallback; justify via the classifying "
            "reasoner (rustdl) on the recovered ontology")
