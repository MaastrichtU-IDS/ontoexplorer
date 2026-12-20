#!/bin/sh
# Harvest RESULT lines from all running shard jobs into km_rustdl_diff (idempotent upsert).
NS=ontoexplorer-dev
PG=postgres-74f949c775-p2p2v
DIR=/tmp/claude-1004/s/402259249498/scratchpad/kmdiff
JOBS="$*"
[ -z "$JOBS" ] && JOBS=$(kubectl -n $NS get jobs -l app=kmdiff-shard --no-headers 2>/dev/null | awk '{print $1}')
tmp=$(mktemp)
for j in $JOBS; do
  kubectl -n $NS logs job/$j 2>/dev/null | grep '^RESULT'
done > "$tmp"
n=$(wc -l < "$tmp")
if [ "$n" -gt 0 ]; then
  python3 "$DIR/harvest.py" < "$tmp" > "$tmp.sql"
  kubectl -n $NS exec -i $PG -c postgres -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -q' < "$tmp.sql" >/dev/null 2>&1
fi
echo "harvested $n RESULT lines"
kubectl -n $NS exec $PG -c postgres -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "
select count(*) total,
 count(*) filter (where km_status='"'"'ok'"'"' and rustdl_status='"'"'ok'"'"') both_ok,
 count(*) filter (where agree) agree,
 count(*) filter (where km_status='"'"'ok'"'"' and rustdl_status='"'"'ok'"'"' and not agree and rustdl_complete) real_divergent,
 count(*) filter (where km_status='"'"'timeout'"'"') km_timeout
from km_rustdl_diff;"' 2>/dev/null
rm -f "$tmp" "$tmp.sql"
