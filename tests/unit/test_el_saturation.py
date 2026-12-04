"""rustdl EL fast-path: _version_is_el_profile drives saturation_only.

When a version is in the OWL 2 EL profile, the reasoning task asks rustdl to
classify via EL saturation only (fast, complete for EL) instead of the SROIQ
tableau that blows up on large EL ontologies like GO.
"""
import json

from ontoexplorer.modules.jobs import tasks


class _FakeRedis:
    def __init__(self, mapping):
        self._m = mapping

    def get(self, key):
        return self._m.get(key)


def _patch_redis(monkeypatch, mapping):
    from ontoexplorer.modules.search import indexer
    monkeypatch.setattr(indexer, "_get_redis", lambda: _FakeRedis(mapping))


def _key(vid):
    from ontoexplorer.modules.owl_profile.cache import owl_profile_cache_key
    return owl_profile_cache_key(vid)


def test_el_profile_true(monkeypatch):
    _patch_redis(monkeypatch, {_key("v1"): json.dumps({"el": {"in_profile": True}, "dl": {"in_profile": True}})})
    assert tasks._version_is_el_profile("v1") is True


def test_el_profile_false(monkeypatch):
    _patch_redis(monkeypatch, {_key("v1"): json.dumps({"el": {"in_profile": False}, "dl": {"in_profile": True}})})
    assert tasks._version_is_el_profile("v1") is False


def test_el_profile_missing_report(monkeypatch):
    # No cached profile → safe default: not EL (full DL path).
    _patch_redis(monkeypatch, {})
    assert tasks._version_is_el_profile("v1") is False


def test_el_profile_malformed(monkeypatch):
    _patch_redis(monkeypatch, {_key("v1"): b"not json"})
    assert tasks._version_is_el_profile("v1") is False


# ── _is_timeout_failure: which reasoner-service failures trigger the EL fallback ──
#
# The EL-saturation fallback must fire on a TIMEOUT reported by either surface
# (client-poll give-up -> TimeoutError; reasoner-service inner 3300s deadline ->
# ReasoningFailed 'Classification failed: classification timed out …') but NOT on
# a parse/backend crash (also ReasoningFailed) — EL shares the parser and would
# just fail again. _is_timeout_failure is the message-level discriminator for the
# ReasoningFailed case (TimeoutError is matched by type, not this helper).


def test_timeout_failure_service_internal_deadline():
    # The exact message creno failed with (reasoner-service inner 3300s deadline).
    exc = Exception("Classification failed: classification timed out after 3300s")
    assert tasks._is_timeout_failure(exc) is True


def test_timeout_failure_client_giveup_message():
    exc = Exception("ELK classification for abc did not complete within 3600s")
    assert tasks._is_timeout_failure(exc) is True


def test_timeout_failure_case_insensitive():
    exc = Exception("Classification failed: Request TIMEOUT")
    assert tasks._is_timeout_failure(exc) is True


def test_crash_is_not_timeout_failure():
    # The exact message mexperf failed with — a genuine classifier crash.
    exc = Exception("Classification failed: classifier process exited 1")
    assert tasks._is_timeout_failure(exc) is False


def test_parse_error_is_not_timeout_failure():
    for msg in (
        "Classification failed: invalid annotation found",
        "Classification failed: types of two properties clash (punning)",
        "Classification failed: unsupported restriction",
    ):
        assert tasks._is_timeout_failure(Exception(msg)) is False


# ── _rustdl_fallback: route a failed rustdl run to EL (timeout) or km (crash) ──
#
# A timeout recovers in rustdl EL saturation (shares the parser); a genuine crash —
# usually rustdl's horned-owl RDF/XML reader, the dominant failure mode — recovers
# with km, whose independent RDF/XML reader is faithful. Non-rustdl reasoners and
# fallback re-runs never retry.

from ontoexplorer.clients.reasoning import ReasoningFailed


def test_fallback_service_timeout_goes_to_el():
    exc = ReasoningFailed("Classification failed: classification timed out after 3300s")
    assert tasks._rustdl_fallback(exc, reasoner="rustdl", saturation_only=False) == "el"


def test_fallback_timeouterror_goes_to_el():
    exc = TimeoutError("ELK classification for abc did not complete within 3600s")
    assert tasks._rustdl_fallback(exc, reasoner="rustdl", saturation_only=False) == "el"


def test_fallback_crash_goes_to_km():
    exc = ReasoningFailed("Classification failed: classifier process exited 1 (crash/OOM/abort)")
    assert tasks._rustdl_fallback(exc, reasoner="rustdl", saturation_only=False) == "km"


def test_fallback_parse_error_goes_to_km():
    exc = ReasoningFailed("Classification failed: invalid annotation found")
    assert tasks._rustdl_fallback(exc, reasoner="rustdl", saturation_only=False) == "km"


def test_fallback_non_rustdl_reasoner_raises():
    exc = ReasoningFailed("Classification failed: classifier process exited 1")
    assert tasks._rustdl_fallback(exc, reasoner="km", saturation_only=False) == "raise"


def test_fallback_already_in_saturation_raises():
    # A crash while already in EL saturation must not loop back into another retry.
    exc = ReasoningFailed("Classification failed: classifier process exited 1")
    assert tasks._rustdl_fallback(exc, reasoner="rustdl", saturation_only=True) == "raise"


# ── _km_fallback_next: after km ALSO fails, route to ROBOT (parse) or give up ──
#
# rustdl crashed on parse -> km retried and ALSO failed. If km failed on a
# parse/validity error, the ontology is non-conformant for BOTH Rust readers;
# ROBOT's OWL-API loads it leniently and hands clean OWL back to rustdl. If km
# TIMED OUT, it's a scale problem no parser fixes -> give up.


def test_km_fallback_parse_error_goes_to_robot():
    exc = ReasoningFailed("km classify failed (exit 1): invalid annotation found")
    assert tasks._km_fallback_next(exc) == "robot"


def test_km_fallback_validity_error_goes_to_robot():
    exc = ReasoningFailed("Classification failed: Unexpected property kind in restriction")
    assert tasks._km_fallback_next(exc) == "robot"


def test_km_fallback_crash_goes_to_robot():
    exc = ReasoningFailed("Classification failed: classifier process exited 1 (crash/OOM/abort)")
    assert tasks._km_fallback_next(exc) == "robot"


def test_km_fallback_service_timeout_raises():
    # A timeout is a scale problem; ROBOT recovers parses, not scale -> give up.
    exc = ReasoningFailed("Classification failed: classification timed out after 3300s")
    assert tasks._km_fallback_next(exc) == "raise"


def test_km_fallback_timeouterror_raises():
    exc = TimeoutError("ELK classification for abc did not complete within 3600s")
    assert tasks._km_fallback_next(exc) == "raise"
