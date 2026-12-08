"""Tests for classify_worker's self-sizing memory cap.

The classify child caps its own address space (RLIMIT_AS) below the container
cgroup limit so a runaway backend (rustdl on a large ontology) fails THIS child
with a clean MemoryError instead of tripping the cgroup OOM-killer, which — with
memory.oom.group=1 — would kill the whole reasoner-service and break the
rustdl->km fallback.
"""
import sys
import os

sys.path.insert(0, os.path.dirname(__file__))

import classify_worker as cw


# --- _cgroup_mem_limit_bytes ------------------------------------------------

def _write(tmp_path, name, content):
    p = tmp_path / name
    p.write_text(content)
    return str(p)


def test_cgroup_v2_numeric(tmp_path):
    path = _write(tmp_path, "memory.max", "51539607552\n")
    assert cw._cgroup_mem_limit_bytes((path,)) == 51539607552


def test_cgroup_v2_max_is_unlimited(tmp_path):
    path = _write(tmp_path, "memory.max", "max\n")
    assert cw._cgroup_mem_limit_bytes((path,)) is None


def test_cgroup_v1_sentinel_is_unlimited(tmp_path):
    # cgroup v1 "unlimited" is a huge near-INT64 value.
    path = _write(tmp_path, "limit_in_bytes", "9223372036854771712\n")
    assert cw._cgroup_mem_limit_bytes((path,)) is None


def test_cgroup_missing_and_order(tmp_path):
    present = _write(tmp_path, "memory.max", "8589934592\n")
    # First path missing -> falls through to the present one.
    assert cw._cgroup_mem_limit_bytes(("/no/such/file", present)) == 8589934592


def test_cgroup_all_missing():
    assert cw._cgroup_mem_limit_bytes(("/no/such/file",)) is None


def test_cgroup_garbage_value(tmp_path):
    path = _write(tmp_path, "memory.max", "not-a-number\n")
    assert cw._cgroup_mem_limit_bytes((path,)) is None


# --- _resolve_mem_cap_mb ----------------------------------------------------

def test_resolve_explicit_positive(monkeypatch):
    monkeypatch.setenv("REASONER_CLASSIFY_MEM_MB", "12000")
    # Explicit wins even if a cgroup limit exists.
    monkeypatch.setattr(cw, "_cgroup_mem_limit_bytes", lambda: 48 << 30)
    assert cw._resolve_mem_cap_mb() == 12000


def test_resolve_explicit_negative_disables(monkeypatch):
    monkeypatch.setenv("REASONER_CLASSIFY_MEM_MB", "-1")
    monkeypatch.setattr(cw, "_cgroup_mem_limit_bytes", lambda: 48 << 30)
    assert cw._resolve_mem_cap_mb() is None


def test_resolve_auto_subtracts_headroom(monkeypatch):
    monkeypatch.delenv("REASONER_CLASSIFY_MEM_MB", raising=False)
    monkeypatch.delenv("REASONER_CLASSIFY_MEM_HEADROOM_MB", raising=False)
    monkeypatch.setattr(cw, "_cgroup_mem_limit_bytes", lambda: 48 * 1024 * 1024 * 1024)
    # 48 GiB -> 49152 MB, default headroom 4096 -> 45056.
    assert cw._resolve_mem_cap_mb() == 49152 - 4096


def test_resolve_auto_custom_headroom(monkeypatch):
    monkeypatch.delenv("REASONER_CLASSIFY_MEM_MB", raising=False)
    monkeypatch.setenv("REASONER_CLASSIFY_MEM_HEADROOM_MB", "8192")
    monkeypatch.setattr(cw, "_cgroup_mem_limit_bytes", lambda: 48 * 1024 * 1024 * 1024)
    assert cw._resolve_mem_cap_mb() == 49152 - 8192


def test_resolve_auto_none_when_cgroup_unlimited(monkeypatch):
    monkeypatch.delenv("REASONER_CLASSIFY_MEM_MB", raising=False)
    monkeypatch.setattr(cw, "_cgroup_mem_limit_bytes", lambda: None)
    assert cw._resolve_mem_cap_mb() is None


def test_resolve_auto_none_when_below_floor(monkeypatch):
    monkeypatch.delenv("REASONER_CLASSIFY_MEM_MB", raising=False)
    monkeypatch.setenv("REASONER_CLASSIFY_MEM_HEADROOM_MB", "4096")
    monkeypatch.setenv("REASONER_CLASSIFY_MEM_FLOOR_MB", "2048")
    # 5 GiB limit - 4096 headroom = 1024 MB, below the 2048 floor -> no cap.
    monkeypatch.setattr(cw, "_cgroup_mem_limit_bytes", lambda: 5 * 1024 * 1024 * 1024)
    assert cw._resolve_mem_cap_mb() is None


# --- _apply_memory_cap ------------------------------------------------------

def test_apply_sets_rlimit(monkeypatch):
    captured = {}

    import resource

    def _fake_setrlimit(which, limits):
        captured["which"] = which
        captured["limits"] = limits

    monkeypatch.setattr(resource, "setrlimit", _fake_setrlimit)
    monkeypatch.setattr(cw, "_resolve_mem_cap_mb", lambda: 45056)
    cw._apply_memory_cap()
    assert captured["which"] == resource.RLIMIT_AS
    soft, hard = captured["limits"]
    assert soft == hard == 45056 * 1024 * 1024


def test_apply_noop_when_no_cap(monkeypatch):
    import resource

    def _boom(*a, **k):
        raise AssertionError("setrlimit must not be called when cap is None")

    monkeypatch.setattr(resource, "setrlimit", _boom)
    monkeypatch.setattr(cw, "_resolve_mem_cap_mb", lambda: None)
    cw._apply_memory_cap()  # must not raise


def test_apply_best_effort_on_failure(monkeypatch):
    import resource

    def _raise(*a, **k):
        raise ValueError("cannot set")

    monkeypatch.setattr(resource, "setrlimit", _raise)
    monkeypatch.setattr(cw, "_resolve_mem_cap_mb", lambda: 45056)
    # Swallows the error (logged), does not propagate.
    cw._apply_memory_cap()
