#!/usr/bin/env python3
"""KM(--lenient) vs rustdl differential over catalogue versions.

Runs both reasoners in-process on the SAME asserted triples (fetched from
oxigraph-content), compares the full named-class superclass closure
(inferred + asserted, excluding owl:Thing), and emits one RESULT json line
per version to stdout. Memory-capped so a runaway classify fails this
process rather than OOM-killing the pod.
"""
import os, sys, json, time, signal, resource, pickle, tempfile, shutil
import multiprocessing as mp
import urllib.request, urllib.parse, urllib.error

sys.path.insert(0, "/app")  # reasoner-service modules live here in the image

OXI = os.environ.get("OXIGRAPH", "http://oxigraph-content:7878").rstrip("/")
THING = "http://www.w3.org/2002/07/owl#Thing"
PER_ITEM_TIMEOUT = int(os.environ.get("PER_ITEM_TIMEOUT", "600"))
RUSTDL_GLOBAL_MS = int(os.environ.get("RUSTDL_GLOBAL_MS", "300000"))
# Whole-child wall timeout (covers repair + rustdl + km); must exceed 2*PER_ITEM_TIMEOUT.
CHILD_WALL = int(os.environ.get("CHILD_WALL", "1400"))
# Per-CHILD address-space caps. Each stage runs in its own capped child so a
# native abort/OOM is contained (recorded as a crash) instead of the cgroup
# OOM-group killing the whole pod. km spawns the km BINARY as a subprocess, so
# the km child holds TWO processes (km-python + km-binary) that each inherit the
# cap; its cap must therefore be < pod_limit/2. rustdl is a single process and
# gets a larger cap. The parent never sets RLIMIT_AS. All sums stay < pod limit.
RUSTDL_CAP_GB = int(os.environ.get("RUSTDL_CAP_GB", "7"))
KM_CAP_GB = int(os.environ.get("KM_CAP_GB", "4"))
AUX_CAP_GB = int(os.environ.get("AUX_CAP_GB", "6"))  # fetch + repair (single process)

import io  # noqa: E402
import pyoxigraph  # noqa: E402
from rustdl_backend import RustdlBackend   # noqa: E402
from km_backend import KmBackend           # noqa: E402


def repair_nt(nt: str):
    """Apply rustdl_backend's store-level repair shims ONCE so BOTH reasoners see
    the identical valid-OWL input (km_backend otherwise skips these and fails on
    #347-pattern non-conformant RDF that rustdl repairs). Returns (repaired_nt, repairs)."""
    store = pyoxigraph.Store()
    store.bulk_load(io.BytesIO(nt.encode("utf-8")), format=pyoxigraph.RdfFormat.N_TRIPLES)
    rep = {}
    import ontology_type_fix, equiv_class_fix, property_pun_fix
    import reserved_predicate_fix, restriction_property_fix
    try:
        rep["stripped_ontology_types"] = ontology_type_fix.strip_extra_ontology_types(store) or 0
        inj = equiv_class_fix.inject_equivalent_class_declarations(store)
        rep["injected_class_declarations"] = len(inj) if inj else 0
        rep["dropped_property_axioms"] = property_pun_fix.drop_mismatched_property_axioms(store) or 0
        rep["dropped_reserved"] = reserved_predicate_fix.drop_reserved_syntax_predicate_triples(store) or 0
        rep["reconciled_restriction_properties"] = restriction_property_fix.reconcile_restriction_property_kinds(store) or 0
    except Exception as e:  # noqa: BLE001
        rep["repair_error"] = f"{type(e).__name__}: {e}"[:200]
    triples = (q.triple for q in store.quads_for_pattern(None, None, None, None))
    data = pyoxigraph.serialize(triples, format=pyoxigraph.RdfFormat.N_TRIPLES)
    if isinstance(data, bytes):
        data = data.decode("utf-8")
    return data, {k: v for k, v in rep.items() if v}


class _Timeout(Exception):
    pass


def _alarm(_s, _f):
    raise _Timeout()


signal.signal(signal.SIGALRM, _alarm)


def fetch_nt(oid: str, vid: str) -> str:
    g = f"urn:ontology:{oid}:{vid}"
    q = f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ GRAPH <{g}> {{ ?s ?p ?o }} }}"
    url = OXI + "/query?" + urllib.parse.urlencode({"query": q})
    last = None
    for attempt in range(7):  # cold-start race: kube-proxy may not have the ClusterIP yet
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/n-triples"})
            with urllib.request.urlopen(req, timeout=600) as r:
                return r.read().decode("utf-8")
        except (urllib.error.URLError, OSError) as e:
            last = e
            time.sleep(min(2 ** attempt, 20) * 0.5)
    raise last


def closure_pairs(res) -> set:
    pairs = set()
    for d in (res.superclasses or {}, res.direct_superclasses or {}):
        for c, sups in d.items():
            for sp in sups:
                if sp != THING and sp != c:
                    pairs.add((c, sp))
    return pairs


def run_one(backend, nt, vid, params):
    t0 = time.time()
    signal.alarm(PER_ITEM_TIMEOUT)
    try:
        res = backend.classify_ntriples(nt, vid, params)
        return {"status": "ok", "pairs": closure_pairs(res),
                "count": res.class_count, "ms": int((time.time() - t0) * 1000),
                "complete": bool(getattr(res, "complete", True)),
                "repairs": dict(getattr(res, "repairs", {}) or {})}
    except _Timeout:
        return {"status": "timeout", "ms": int((time.time() - t0) * 1000)}
    except BaseException as e:  # noqa: BLE001
        return {"status": "error", "err": f"{type(e).__name__}: {e}"[:400],
                "ms": int((time.time() - t0) * 1000)}
    finally:
        signal.alarm(0)


def _cap(gb):
    try:
        resource.setrlimit(resource.RLIMIT_AS, (gb * (1024 ** 3), gb * (1024 ** 3)))
    except Exception:  # noqa: BLE001
        pass


def _run_isolated(target, args):
    """Fork target(*args) as a capped child bounded by CHILD_WALL. Returns
    (status, exitcode, ms) where status is ok|timeout|crash. A native abort/OOM
    in the child is contained here; the parent survives."""
    p = mp.Process(target=target, args=args)
    t0 = time.time()
    p.start()
    p.join(CHILD_WALL)
    ms = int((time.time() - t0) * 1000)
    if p.is_alive():
        p.terminate(); p.join(5)
        if p.is_alive():
            p.kill(); p.join()
        return ("timeout", None, ms)
    if p.exitcode != 0:
        return ("crash", p.exitcode, ms)
    return ("ok", 0, ms)


def _fetch_child(oid, vid, nt_out, err_out):
    _cap(AUX_CAP_GB)
    try:
        nt = fetch_nt(oid, vid)
        with open(nt_out, "w") as f:
            f.write(nt)
    except BaseException as e:  # noqa: BLE001
        with open(err_out, "w") as f:
            f.write(f"{type(e).__name__}: {e}"[:300])


def _repair_child(nt_in, nt_out, rep_out):
    _cap(AUX_CAP_GB)
    with open(nt_in, "r") as f:
        nt = f.read()
    rnt, rep = repair_nt(nt)
    with open(nt_out, "w") as f:
        f.write(rnt)
    with open(rep_out, "wb") as f:
        pickle.dump(rep, f)


def _reason_child(which, nt_path, out_path, rparams):
    _cap(RUSTDL_CAP_GB if which == "rustdl" else KM_CAP_GB)
    with open(nt_path, "r") as f:
        nt = f.read()
    if which == "rustdl":
        r = run_one(RustdlBackend(), nt, "v", rparams)
    else:
        r = run_one(KmBackend(), nt, "v", {"route": "auto"})
    if "pairs" in r:
        r["pairs"] = [list(p) for p in r["pairs"]]
    with open(out_path, "wb") as f:
        pickle.dump(r, f)


def _load_or_crash(pk, st, ec, ms):
    if st == "ok" and os.path.exists(pk):
        try:
            with open(pk, "rb") as f:
                r = pickle.load(f)
            r.setdefault("ms", ms)
            return r
        except Exception as e:  # noqa: BLE001
            return {"status": "crash", "ms": ms, "err": f"unpickle: {e}"[:150]}
    status = "timeout" if st == "timeout" else "crash"
    return {"status": status, "ms": ms, "err": f"child_{st} exitcode={ec}"[:150]}


def run_version(nt_raw, rparams, tmp):
    """Run repair, rustdl and km each in its OWN sequential capped child, handing
    the N-Triples over on DISK. Each reasoner's memory is fully reclaimed before
    the next starts, so pod RSS peaks at one reasoner, not the sum (fixes OOM on
    large ontologies where rustdl's saturation state + km together exceed the pod)."""
    nt_rep = os.path.join(tmp, "rep.nt")
    rep_pk = os.path.join(tmp, "rep.pkl")
    r_pk = os.path.join(tmp, "r.pkl")
    k_pk = os.path.join(tmp, "k.pkl")
    out = {}
    st, ec, ms = _run_isolated(_repair_child, (nt_raw, nt_rep, rep_pk))
    if st == "ok" and os.path.exists(nt_rep):
        try:
            with open(rep_pk, "rb") as f:
                out["harness_repairs"] = pickle.load(f)
        except Exception:  # noqa: BLE001
            out["harness_repairs"] = {}
    else:
        out["harness_repairs"] = {f"repair_{st}": ec}
        shutil.copy(nt_raw, nt_rep)  # repair failed: classify the raw triples
    st, ec, ms = _run_isolated(_reason_child, ("rustdl", nt_rep, r_pk, rparams))
    out["rustdl"] = _load_or_crash(r_pk, st, ec, ms)
    st, ec, ms = _run_isolated(_reason_child, ("km", nt_rep, k_pk, rparams))
    out["km"] = _load_or_crash(k_pk, st, ec, ms)
    return out


def main():
    sample = [ln.strip().split("|") for ln in open(sys.argv[1]) if ln.strip()]
    rparams = {"per_pair_timeout_ms": 200, "global_timeout_ms": RUSTDL_GLOBAL_MS}
    for oid, vid, tc in sample:
        rec = {"version_id": vid, "ontology_id": oid, "triple_count": int(tc)}
        tmp = tempfile.mkdtemp(prefix="kmd_")
        nt_raw = os.path.join(tmp, "raw.nt")
        err_path = os.path.join(tmp, "fetch.err")
        try:
            st, ec, _ = _run_isolated(_fetch_child, (oid, vid, nt_raw, err_path))
            if not os.path.exists(nt_raw):
                err = open(err_path).read() if os.path.exists(err_path) else f"fetch_child_{st} ec={ec}"
                rec["error"] = f"fetch: {err}"[:400]
                print("RESULT " + json.dumps(rec), flush=True)
                continue
            v = run_version(nt_raw, rparams, tmp)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        rec["harness_repairs"] = v.get("harness_repairs")
        r, k = v["rustdl"], v["km"]
        rec.update(rustdl_status=r["status"], rustdl_count=r.get("count"), rustdl_ms=r["ms"],
                   rustdl_complete=r.get("complete"), rustdl_repairs=r.get("repairs"),
                   km_status=k["status"], km_count=k.get("count"), km_ms=k["ms"],
                   km_complete=k.get("complete"), km_repairs=k.get("repairs"))
        if "err" in r:
            rec["rustdl_err"] = r["err"]
        if "err" in k:
            rec["km_err"] = k["err"]
        if r["status"] == "ok" and k["status"] == "ok":
            rp = set(map(tuple, r["pairs"]))
            kp = set(map(tuple, k["pairs"]))
            ko, ro = kp - rp, rp - kp
            rec.update(agree=(not ko and not ro),
                       km_only_pairs=len(ko), rustdl_only_pairs=len(ro),
                       km_only_sample=[list(x) for x in list(ko)[:15]],
                       rustdl_only_sample=[list(x) for x in list(ro)[:15]])
        print("RESULT " + json.dumps(rec), flush=True)
    print("DONE", flush=True)


if __name__ == "__main__":
    try:
        mp.set_start_method("fork")
    except RuntimeError:
        pass
    main()
