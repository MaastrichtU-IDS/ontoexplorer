"""km first, rustdl as fallback: which run answers, and where its result is read from."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pyoxigraph
import pytest

from ontoexplorer.clients.reasoning import ReasoningFailed, classified_by
from ontoexplorer.modules.jobs import tasks

CRASH = ReasoningFailed("Classification failed: classifier process exited 1")
TIMEOUT = ReasoningFailed("Classification failed: classification timed out after 3300s")


def _done(name, complete=True, **extra):
    return {"by": name, "complete": complete, **extra}


async def _run(answers, reasoner="km", params=None):
    """Classify with canned ``answers`` = {reasoner or "el": result or exception}."""
    calls = []

    async def classify(p, r):
        key = "el" if p.get("saturation_only") else r
        calls.append(key)
        answer = answers[key]
        if isinstance(answer, Exception):
            raise answer
        return answer

    try:
        result, markers = await tasks._classify_with_fallbacks(
            classify, reasoner=reasoner, params=params or {}, version_id="v1")
    except (TimeoutError, ReasoningFailed) as exc:
        return calls, exc, None
    return calls, result["by"], markers


@pytest.mark.parametrize("answers, calls, by, markers", [
    # A complete km answer is final.
    ({"km": _done("km")}, ["km"], "km", {}),
    # An older service does not say whether the answer is complete.
    ({"km": {"by": "km"}}, ["km"], "km", {}),
    # km ignored axioms, crashed or timed out: rustdl answers.
    ({"km": _done("km", False), "rustdl": _done("rustdl")},
     ["km", "rustdl"], "rustdl", {"rustdl_fallback": 1}),
    ({"km": CRASH, "rustdl": _done("rustdl")},
     ["km", "rustdl"], "rustdl", {"rustdl_fallback": 1}),
    ({"km": TimeoutError("did not complete within 3600s"), "rustdl": _done("rustdl")},
     ["km", "rustdl"], "rustdl", {"rustdl_fallback": 1}),
    # Neither is complete: rustdl's answer (flagged partial by the caller).
    ({"km": _done("km", False), "rustdl": _done("rustdl", False)},
     ["km", "rustdl"], "rustdl", {"rustdl_fallback": 1}),
    # rustdl times out as well: its EL saturation, not km again.
    ({"km": TIMEOUT, "rustdl": TIMEOUT, "el": _done("el")},
     ["km", "rustdl", "el"], "el", {"el_saturation": 1, "rustdl_fallback": 1}),
    # Both fail to read it: ROBOT's lenient parse, without a second km run.
    ({"km": CRASH, "rustdl": CRASH, "robot": _done("robot")},
     ["km", "rustdl", "robot"], "robot", {"robot_fallback": 1, "rustdl_fallback": 1}),
    # Everything after an incomplete km answer fails: that answer is all there is.
    ({"km": _done("km", False), "rustdl": TIMEOUT, "el": _done("el", False)},
     ["km", "rustdl", "el"], "km", {}),
])
async def test_km_first(answers, calls, by, markers):
    assert await _run(answers) == (calls, by, markers)


async def test_everything_failed_reports_rustdls_error():
    calls, exc, _ = await _run({"km": TIMEOUT, "rustdl": CRASH})
    assert calls == ["km", "rustdl"]  # km timed out: a scale problem ROBOT cannot fix
    assert exc is CRASH


async def test_a_forced_km_route_has_no_fallback():
    calls, exc, _ = await _run({"km": CRASH}, params={"route": "elc"})
    assert (calls, exc) == (["km"], CRASH)


async def test_km_params_are_not_passed_to_rustdl():
    seen = []

    async def classify(p, r):
        seen.append((r, p))
        if r == "km":
            raise CRASH
        return _done(r)

    await tasks._classify_with_fallbacks(
        classify, reasoner="km", params={"route": "auto"}, version_id="v1")
    assert seen == [("km", {"route": "auto"}), ("rustdl", {})]


@pytest.mark.parametrize("answers, calls, by, markers", [
    ({"rustdl": _done("rustdl", False)}, ["rustdl"], "rustdl", {}),
    ({"rustdl": TIMEOUT, "el": _done("el")}, ["rustdl", "el"], "el", {"el_saturation": 1}),
    ({"rustdl": CRASH, "km": _done("km")}, ["rustdl", "km"], "km", {"km_fallback": 1}),
    ({"rustdl": CRASH, "km": CRASH, "robot": _done("robot")},
     ["rustdl", "km", "robot"], "robot", {"robot_fallback": 1}),
])
async def test_rustdl_versions_keep_their_fallbacks(answers, calls, by, markers):
    assert await _run(answers, reasoner="rustdl") == (calls, by, markers)


@pytest.mark.parametrize("answers", [
    {"rustdl": TIMEOUT, "el": _done("el", False)},
    {"rustdl": CRASH, "km": _done("km", False)},
    {"rustdl": CRASH, "km": CRASH, "robot": _done("robot", False)},
])
async def test_an_incomplete_fallback_still_fails(answers):
    _calls, exc, _ = await _run(answers, reasoner="rustdl")
    assert "did not complete" in str(exc)


@pytest.mark.parametrize("reasoner, repairs, expected", [
    ("km", None, "km"),
    ("km", {"injected_km_declarations": 3}, "km"),
    ("km", {"rustdl_fallback": 1}, "rustdl"),
    ("km", {"rustdl_fallback": 1, "el_saturation": 1}, "rustdl"),
    ("km", {"rustdl_fallback": 1, "robot_fallback": 1}, "robot"),
    ("rustdl", {"km_fallback": 1}, "km"),
    ("rustdl", {"partial": 1}, "rustdl"),
])
def test_results_are_read_from_the_reasoner_that_answered(reasoner, repairs, expected):
    assert classified_by(SimpleNamespace(reasoner=reasoner, reason_repairs=repairs)) == expected


async def test_fallback_is_recorded_on_the_version(db_session):
    """The whole task: km's answer is incomplete, rustdl's links and markers are stored."""
    from ontoexplorer.models.db import Ontology, OntologyVersion

    ontology = Ontology(iri="http://example.org/km-first.owl")
    db_session.add(ontology)
    await db_session.flush()
    version = OntologyVersion(ontology_id=ontology.id, minio_key="k", sha256="kmfirst",
                              format="turtle", status="ready", reasoner="km")
    db_session.add(version)
    await db_session.commit()

    async def get(self, url, *args, **kwargs):
        by_km = url.endswith("reasoner=km")
        body = {"complete": not by_km, "class_count": 2, "superclasses": {"http://x/A": ["http://x/B"]},
                "repairs": {"km_lost_definitions": 1} if by_km else {"injected_class_declarations": 2}}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)

    with patch("ontoexplorer.clients.reasoning.classify_v2", new=AsyncMock()), \
         patch("ontoexplorer.clients.oxigraph.get_store", return_value=pyoxigraph.Store()), \
         patch("httpx.AsyncClient.get", new=get):
        result = await tasks._run_reasoning(db_session, version.id)
    await db_session.refresh(version)
    assert result["inferred_count"] == 1
    assert version.reason_repairs == {"injected_class_declarations": 2, "rustdl_fallback": 1}
    assert version.reasoner == "km"  # the request stays, so a rerun tries km again
    assert classified_by(version) == "rustdl"


@pytest.mark.parametrize("given, expected", [(None, "km"), ("rustdl", "rustdl")])
def test_ingest_without_a_reasoner_uses_the_default(monkeypatch, given, expected):
    """Auto-sync, inbound and discovery ingests pass no reasoner."""
    from ontoexplorer.config import get_settings
    monkeypatch.setattr(get_settings(), "default_reasoner", "km")
    tracked = AsyncMock(return_value=SimpleNamespace(
        ontology_id="o1", version_id="v1", sha256="", format=SimpleNamespace(value="turtle"),
        triple_count=1, is_duplicate=False, warnings=[]))
    with patch.object(tasks, "_ingest_tracked", new=tracked):
        kwargs = {"reasoner": given} if given else {}
        tasks.ingest_ontology.run(url="http://example.org/o.owl", **kwargs)
    assert tracked.await_args.args[0].reasoner == expected
