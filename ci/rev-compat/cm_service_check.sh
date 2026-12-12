#!/usr/bin/env bash
# Check 3: the deployed cm-service image against the live schema.
#
# Starts the image with CM_STORE_DSN, waits for /healthz/live, requests every
# HTTP read route the service serves (/healthz/live, /metrics), then calls the
# service's three store read functions (the only reads it makes against the
# store) inside the same image. Passes when no response is a 5xx and the
# container log has no schema-error line.
#
# Env: CM_SERVICE_IMAGE (full reference), CM_STORE_DSN, CI_OUT (default ci-out),
#      BUNDLE_PROTO and BUNDLE_BASELINES (the bundle's contracts/gen/python and
#      contracts/baselines, mounted as the chart mounts them: /proto, /baselines,
#      PYTHONPATH=/proto:/app/src)
# Arg: phase name (base | next)
set -uo pipefail

phase="${1:?phase}"
out="${CI_OUT:-ci-out}"
name="rev-compat-cm-${phase}"
asset="ci-compat-a1"
mkdir -p "$out"
log="$out/cm-service-${phase}.log"
fail=0

: "${CM_SERVICE_IMAGE:?}" "${CM_STORE_DSN:?}" "${BUNDLE_PROTO:?}" "${BUNDLE_BASELINES:?}"

rev="$(docker inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$CM_SERVICE_IMAGE" 2>/dev/null || true)"
echo "cm-service image revision label: ${rev:-<none>}"

docker rm -f "$name" >/dev/null 2>&1 || true
docker run -d --name "$name" --network host \
  -e CM_STORE_DSN -e CM_KAFKA_BROKERS=127.0.0.1:1 \
  -e CM_BASELINES_DIR=/baselines -e PYTHONPATH=/proto:/app/src \
  -v "$BUNDLE_PROTO:/proto:ro" -v "$BUNDLE_BASELINES:/baselines:ro" \
  "$CM_SERVICE_IMAGE" >/dev/null || { echo "FAIL cm-service start"; exit 1; }

ready=0
for _ in $(seq 1 60); do
  code="$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:9464/healthz/live || true)"
  if [ "$code" = "200" ]; then ready=1; break; fi
  sleep 1
done
if [ "$ready" = 1 ]; then
  echo "OK healthz-ready"
else
  echo "FAIL healthz-ready (last status ${code:-none})"; fail=1
fi

for route in /healthz/live /metrics; do
  code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:9464${route}" || true)"
  case "$code" in
    5??|000|"") echo "FAIL route ${route} status ${code:-none}"; fail=1 ;;
    *) echo "OK route ${route} status ${code}" ;;
  esac
done

# The three store reads, run with the image's own code and interpreter. The
# script arrives on stdin (-i); the last line proves it ran.
reads="$out/cm-store-reads-${phase}.txt"
docker run --rm -i --network host -e CM_STORE_DSN -e ASSET="$asset" \
  -e PYTHONPATH=/proto:/app/src -v "$BUNDLE_PROTO:/proto:ro" \
  --entrypoint python "$CM_SERVICE_IMAGE" - <<'PY' >"$reads" 2>&1 || fail=1
import asyncio, os
from as_maintained import store_read as sr

dsn = os.environ["CM_STORE_DSN"]
asset = os.environ["ASSET"]
failed = 0
ran = 0
for name in ("read_manual_discrepancies", "read_maintained_history", "read_declared_baseline"):
    fn = getattr(sr, name, None)
    if fn is None:
        print(f"SKIP store read {name} (not present)")
        continue
    try:
        asyncio.run(asyncio.wait_for(fn(dsn, asset), 20))
        print(f"OK store read {name}")
        ran += 1
    except BaseException as exc:
        failed = 1
        print(f"FAIL store read {name} {type(exc).__name__}")
print(f"store reads ran {ran}")
raise SystemExit(failed)
PY
grep -E '^(OK|FAIL|SKIP) store read|^store reads ran' "$reads" || true
if ! grep -qE '^store reads ran [1-9]' "$reads"; then
  echo "FAIL store reads did not run (see ${reads})"; fail=1
fi

docker logs "$name" >"$log" 2>&1 || true
docker rm -f "$name" >/dev/null 2>&1 || true

pattern='UndefinedColumn|UndefinedTable|does not exist|ProgrammingError|Traceback'
n="$(grep -cE "$pattern" "$log" || true)"
if [ "${n:-0}" -gt 0 ]; then
  echo "FAIL container log has ${n} schema-error line(s) (see ${log})"; fail=1
else
  echo "OK container log clean"
fi

if [ "$fail" = 0 ]; then echo "cm-service ${phase}: pass"; else echo "cm-service ${phase}: FAIL"; fi
exit "$fail"
