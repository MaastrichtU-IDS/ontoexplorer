#!/usr/bin/env python3
"""Read RESULT json lines (from `kubectl logs`) on stdin, emit upsert SQL on stdout.
Pipe the SQL to: kubectl -n ontoexplorer-dev exec -i <pg> -c postgres -- psql -U ... -d ...
"""
import sys, json

COLS = ["version_id", "ontology_id", "triple_count", "km_status", "rustdl_status",
        "km_count", "rustdl_count", "agree", "km_only_pairs", "rustdl_only_pairs",
        "km_only_sample", "rustdl_only_sample", "km_ms", "rustdl_ms", "error",
        "rustdl_complete", "km_complete", "rustdl_repairs", "km_repairs", "harness_repairs"]
JSONB = {"km_only_sample", "rustdl_only_sample", "rustdl_repairs", "km_repairs", "harness_repairs"}


def lit(col, d):
    if col == "error":
        v = d.get("error") or d.get("rustdl_err") or d.get("km_err")
    else:
        v = d.get(col)
    if v is None:
        return "NULL"
    if col in JSONB:
        return "$j$" + json.dumps(v).replace("$j$", "") + "$j$::jsonb"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return str(v)
    return "$t$" + str(v).replace("$t$", "") + "$t$"


rows = []
for ln in sys.stdin:
    ln = ln.strip()
    if not ln.startswith("RESULT "):
        continue
    try:
        d = json.loads(ln[7:])
    except Exception:
        continue
    rows.append("(" + ", ".join(lit(c, d) for c in COLS) + ")")

if not rows:
    sys.exit(0)
setcl = ", ".join(f"{c}=EXCLUDED.{c}" for c in COLS if c != "version_id")
print("BEGIN;")
print(f"INSERT INTO km_rustdl_diff ({', '.join(COLS)}) VALUES")
print(",\n".join(rows))
print(f"ON CONFLICT (version_id) DO UPDATE SET {setcl}, computed_at=now();")
print("COMMIT;")
