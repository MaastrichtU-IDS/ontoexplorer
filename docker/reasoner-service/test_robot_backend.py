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
from robot_backend import RobotBackend


# owl:imports stripping moved to imports_fix (shared with km_backend); its tests
# live in test_imports_fix.py.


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
