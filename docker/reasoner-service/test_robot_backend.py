"""ROBOT lenient-parse fallback backend.

ROBOT is a FALLBACK: it loads non-conformant RDF via the OWL API (dropping
unparseable triples), emits clean OWL, and delegates classification to rustdl/km.
These tests cover the pure logic that needs no JVM — owl:imports stripping,
registration, capabilities, and justify refusal. The full convert+delegate path
needs java + robot.jar + rustdl in the image and is exercised there, not in CI.
"""
import sys, os
sys.path.insert(0, os.path.dirname(__file__))

import pytest
import registry
import robot_backend
from robot_backend import _strip_imports, RobotBackend


IMPORTS_P = "<http://www.w3.org/2002/07/owl#imports>"


def test_strip_imports_removes_only_import_markers():
    nt = (
        f"<http://ex/O> {IMPORTS_P} <http://ex/dep1> .\n"
        f"<http://ex/O> {IMPORTS_P} <http://ex/dep2> .\n"
        "<http://ex/A> <http://www.w3.org/2000/01/rdf-schema#subClassOf> <http://ex/B> .\n"
    )
    out, removed = _strip_imports(nt)
    assert removed == 2
    assert IMPORTS_P not in out
    assert "subClassOf" in out  # logical content preserved


def test_strip_imports_keeps_imports_iri_in_object_position():
    # The owl:imports IRI appearing as an OBJECT (not predicate) is not a marker
    # and must be kept — e.g. an annotation whose value is that IRI.
    line = (f"<http://ex/A> <http://ex/note> {IMPORTS_P} .\n")
    out, removed = _strip_imports(line)
    assert removed == 0
    assert IMPORTS_P in out


def test_strip_imports_empty():
    out, removed = _strip_imports("")
    assert removed == 0
    assert out == "\n"


def test_robot_registered_with_classify_capability():
    caps = {r.name: r.capabilities for r in registry.list_reasoners()}
    assert "classify" in caps["robot"]
    assert "consistency" in caps["robot"]
    assert "justify" not in caps["robot"]  # it does not reason; it repairs the parse


def test_robot_justify_not_implemented():
    with pytest.raises(NotImplementedError):
        RobotBackend().justify("", "s", "o", 1)


def test_robot_classify_raises_when_unavailable(monkeypatch):
    # With no java/robot.jar, classify must fail fast and clearly (not hang).
    monkeypatch.setattr(robot_backend, "_robot_available", lambda: False)
    with pytest.raises(RuntimeError, match="robot backend unavailable"):
        RobotBackend().classify_ntriples("", "v1")


def test_robot_inner_reasoner_param_schema():
    # The only tunable is the inner reasoner (rustdl default, km optional).
    spec = {s["key"]: s for s in RobotBackend.info.param_schema}
    assert spec["inner_reasoner"]["default"] == "rustdl"
    assert set(spec["inner_reasoner"]["choices"]) == {"rustdl", "km"}
