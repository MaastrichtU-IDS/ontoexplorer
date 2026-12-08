"""Standalone, isolated classification worker.

Runs exactly one classification in its own OS process and writes the result
(or an error) to the shared Redis cache, then exits. The reasoner-service
launches this via subprocess so that a backend that segfaults, aborts, or
exhausts memory (e.g. rustdl on certain large ontologies) can only take down
this short-lived child — the parent detects the non-zero exit / timeout and
records a clean failure instead of crashing the whole service and looping.

Usage: python classify_worker.py <ntriples_path> <version_id> <reasoner> <saturation_only>
Exit codes: 0 = classified and stored; non-zero / killed by signal = failure
(the parent turns that into a stored classification error).
"""
from __future__ import annotations

import logging
import os
import sys
import threading


def _configure_native_stacks() -> int:
    """Return the stack size (bytes) to give the classification thread, and bump
    RUST_MIN_STACK to match.

    pyhornedowl / pywhelk / rustdl are Rust (PyO3). Deep recursion in RDF/XML
    parsing and EL-saturation over large class hierarchies (e.g. GO, ~50k
    classes) overflows the default ~2-8 MB stack and the process dies with
    SIGSEGV — observed live: whelk crashed on GO at ~2.2 GiB (well under the
    48 GiB limit), i.e. a stack overflow, not an OOM. RUST_MIN_STACK sizes
    Rust-spawned threads (rayon/std::thread) and must be set before those libs
    load; the calling thread is handled by running classification on a
    threading.Thread created with this stack size (see main())."""
    stack_mb = int(os.getenv("REASONER_CLASSIFY_STACK_MB", "512"))
    stack_bytes = stack_mb * 1024 * 1024
    os.environ.setdefault("RUST_MIN_STACK", str(stack_bytes))
    return stack_bytes


# cgroup memory-limit files, checked in order (v2 first, then v1).
_CGROUP_MEM_PATHS = (
    "/sys/fs/cgroup/memory.max",                    # cgroup v2
    "/sys/fs/cgroup/memory/memory.limit_in_bytes",  # cgroup v1
)


def _cgroup_mem_limit_bytes(paths: tuple[str, ...] = _CGROUP_MEM_PATHS) -> int | None:
    """The container's memory limit in bytes from the cgroup, or None if it is
    unlimited or unreadable. Supports cgroup v2 (memory.max, which is the literal
    'max' when unlimited) and cgroup v1 (memory.limit_in_bytes, whose 'unlimited'
    is a huge near-INT64 sentinel)."""
    for path in paths:
        try:
            with open(path, encoding="ascii") as fh:
                raw = fh.read().strip()
        except OSError:
            continue
        if raw == "max":
            return None
        try:
            val = int(raw)
        except ValueError:
            continue
        # <=0 is nonsense; the v1 "unlimited" sentinel sits just under 2**63.
        if val <= 0 or val >= (1 << 62):
            return None
        return val
    return None


def _resolve_mem_cap_mb() -> int | None:
    """Resolve the RLIMIT_AS cap (in MB) for this classify child, or None for no
    cap.

      REASONER_CLASSIFY_MEM_MB > 0  -> that explicit cap.
      REASONER_CLASSIFY_MEM_MB < 0  -> disabled (no cap).
      unset / 0 (default)           -> auto: the cgroup memory limit minus
                                       REASONER_CLASSIFY_MEM_HEADROOM_MB.

    The auto default exists because the container cgroup runs with
    memory.oom.group=1: when the cgroup hits its limit the kernel kills EVERY
    process in it (the uvicorn service included), ignoring oom_score_adj, which
    crash-loops the shared reasoner-service and defeats the rustdl->km fallback.
    Capping THIS child's address space below the cgroup limit makes a runaway
    backend (e.g. rustdl on a large ontology) fail the child alone with a clean
    MemoryError well before the cgroup OOM-killer fires, so the service stays up
    and the fallback lands on a healthy reasoner."""
    explicit = int(os.getenv("REASONER_CLASSIFY_MEM_MB", "0"))
    if explicit > 0:
        return explicit
    if explicit < 0:
        return None
    limit = _cgroup_mem_limit_bytes()
    if limit is None:
        return None
    headroom_mb = int(os.getenv("REASONER_CLASSIFY_MEM_HEADROOM_MB", "4096"))
    floor_mb = int(os.getenv("REASONER_CLASSIFY_MEM_FLOOR_MB", "2048"))
    cap_mb = limit // (1024 * 1024) - headroom_mb
    if cap_mb < floor_mb:
        return None
    return cap_mb


def _apply_memory_cap() -> None:
    """Cap address space so an OOM fails this child cleanly instead of letting the
    container cgroup OOM-killer take out the whole service (see
    _resolve_mem_cap_mb for why and how the cap is chosen)."""
    cap_mb = _resolve_mem_cap_mb()
    if cap_mb is None:
        return
    try:
        import resource
        soft = cap_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (soft, soft))
        logging.getLogger("reasoner-service").info(
            "classify_worker: RLIMIT_AS capped at %d MB", cap_mb)
    except Exception:
        logging.getLogger("reasoner-service").warning(
            "classify_worker: failed to set memory cap", exc_info=True)


def main() -> int:
    if len(sys.argv) != 5:
        print(f"usage: {sys.argv[0]} <ntriples_path> <version_id> <reasoner> <params_json>",
              file=sys.stderr)
        return 2
    import json
    ntriples_path, version_id, reasoner, params_json = sys.argv[1:5]
    try:
        params = json.loads(params_json) if params_json else {}
    except json.JSONDecodeError:
        params = {}

    stack_bytes = _configure_native_stacks()
    _apply_memory_cap()

    with open(ntriples_path, encoding="utf-8") as fh:
        ntriples = fh.read()

    # Run the (Rust, recursion-heavy) classification on a thread with a large
    # stack so deep hierarchies don't SIGSEGV the calling thread. Result/exception
    # are handed back via `holder`; a native stack overflow is prevented by the
    # bigger stack rather than caught (segfaults aren't catchable).
    holder: dict = {}

    def _work() -> None:
        try:
            from cache import store_classification, store_input_axioms
            from registry import get_backend
            backend = get_backend(reasoner)
            result = backend.classify_ntriples(ntriples, version_id, params)
            # Mirror main.py's ordering: input axioms BEFORE the classification
            # result, so a follow-up /justification never races the input write.
            store_input_axioms(version_id, ntriples, reasoner)
            store_classification(result, reasoner)
            holder["ok"] = True
        except BaseException as exc:  # noqa: BLE001 - propagate to the main thread
            holder["exc"] = exc

    try:
        threading.stack_size(stack_bytes)
    except (ValueError, RuntimeError):
        logging.getLogger("reasoner-service").warning(
            "classify_worker: could not set thread stack size to %d bytes; "
            "relying on RUST_MIN_STACK only", stack_bytes)
    t = threading.Thread(target=_work, name="classify")
    t.start()
    t.join()

    if holder.get("ok"):
        return 0
    exc = holder.get("exc")
    if exc is not None:
        raise exc
    return 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())
