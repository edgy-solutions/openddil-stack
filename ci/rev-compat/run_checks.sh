#!/usr/bin/env bash
# Runs checks 2 to 5 for one phase and records each result.
#
# Arg: phase (base | next). Every check runs even when an earlier one fails.
# Appends "check<TAB>phase<TAB>result" to $CI_OUT/results.tsv and exits 1 if any
# check failed. Per-check output goes to $CI_OUT/<check>-<phase>.log.
#
# Env (set by the workflow): CI_OUT, COMPAT (this directory), GATEWAY (the
# gateway directory copied out of the bundle image), POSTGRES_DSN,
# PROJECTOR_IMAGE, CM_SERVICE_IMAGE, PEP_BASE_IMAGE, ELECTRIC_URL. The
# edge-mappers check also needs the three containers edge_up.sh starts.
# Nothing here prints POSTGRES_DSN; it is passed to containers by name only.
set -uo pipefail

phase="${1:?phase}"
: "${CI_OUT:?}" "${COMPAT:?}" "${GATEWAY:?}" "${POSTGRES_DSN:?}"
: "${PROJECTOR_IMAGE:?}" "${CM_SERVICE_IMAGE:?}" "${PEP_BASE_IMAGE:?}" "${ELECTRIC_URL:?}"
mkdir -p "$CI_OUT"
chmod 777 "$CI_OUT"
export CI_OUT
overall=0

record() {  # record <check> <rc>
  local result=PASS
  [ "$2" = 0 ] || { result=FAIL; overall=1; }
  printf '%s\t%s\t%s\n' "$1" "$phase" "$result" >>"$CI_OUT/results.tsv"
  echo "== $1 ($phase): $result"
}

echo "== projector ($phase)"
docker run --rm --network host \
  -e POSTGRES_DSN -e PYTHONPATH=/app/src -e CI_OUT=/ci-out \
  -v "$CI_OUT:/ci-out" -v "$COMPAT:/compat:ro" \
  --entrypoint python "$PROJECTOR_IMAGE" /compat/projector_drive.py "$phase" \
  2>&1 | tee "$CI_OUT/projector-$phase.log"
record projector "${PIPESTATUS[0]}"

echo "== cm-service ($phase)"
CM_STORE_DSN="$POSTGRES_DSN" bash "$COMPAT/cm_service_check.sh" "$phase" \
  2>&1 | tee "$CI_OUT/cm-service-$phase.out"
record cm-service "${PIPESTATUS[0]}"

echo "== pep-shapes ($phase)"
labelled="$(docker exec ci-pg psql -U postgres -Atc \
  "SELECT c.table_name FROM information_schema.columns c
     JOIN information_schema.tables t USING (table_schema, table_name)
    WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'
      AND c.column_name IN ('originator_nation', 'releasable_to')
    GROUP BY c.table_name HAVING count(DISTINCT c.column_name) = 2
    ORDER BY 1" | paste -sd, -)"
docker run --rm --network host \
  -e OPENDDIL_ELECTRIC_URL="$ELECTRIC_URL" -e OPENDDIL_TOPAZ_URL=http://127.0.0.1:8181 \
  -e PYTHONPATH=/gateway -e REV_COMPAT_LABELLED_TABLES="$labelled" -e CI_OUT=/ci-out \
  -v "$GATEWAY:/gateway:ro" -v "$COMPAT:/compat:ro" -v "$CI_OUT:/ci-out" \
  "$PEP_BASE_IMAGE" python /compat/pep_shapes.py "$phase" \
  2>&1 | tee "$CI_OUT/pep-shapes-$phase.log"
record pep-shapes "${PIPESTATUS[0]}"

echo "== edge-mappers ($phase)"
CI_OUT="$CI_OUT" COMPAT="$COMPAT" python3 "$COMPAT/edge_check.py" "$phase" \
  2>&1 | tee "$CI_OUT/edge-mappers-$phase.log"
record edge-mappers "${PIPESTATUS[0]}"

exit "$overall"
