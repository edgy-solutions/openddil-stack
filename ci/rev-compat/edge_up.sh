#!/usr/bin/env bash
# Starts the three containers the edge-mappers check needs and leaves them
# running through the migration:
#   ci-redpanda   single-node broker on 127.0.0.1:9092
#   ci-connect    the mapper, started the way the chart starts it
#   ci-projector  the projector image, reading only the two topics the mapper
#                 writes that the projector stores
#
# Env (set by the workflow): CI_OUT, COMPAT, EDGE_DIR (the directory the bundle
# step filled: connect.yaml, mappings/, proto/, ontology/), BUNDLE_PROTO,
# POSTGRES_DSN, REDPANDA_IMAGE, CONNECT_IMAGE, PROJECTOR_IMAGE.
# The Postgres password is taken from POSTGRES_DSN and passed to Connect by
# name only (-e PGPASSWORD). Nothing here prints it or the DSN.
set -euo pipefail

: "${CI_OUT:?}" "${COMPAT:?}" "${EDGE_DIR:?}" "${BUNDLE_PROTO:?}" "${POSTGRES_DSN:?}"
: "${REDPANDA_IMAGE:?}" "${CONNECT_IMAGE:?}" "${PROJECTOR_IMAGE:?}"

BROKER=127.0.0.1:9092
TOPICS="ingress-dis-raw raw-sensor-stream effector-events munition-tracks ingress-dlq"
# The pipeline's two stored topics (see edge_input/README.md).
PROJECTOR_TOPICS="effector-events munition-tracks"
CONNECT_URL=http://127.0.0.1:4196
PROJECTOR_METRICS_URL=http://127.0.0.1:8084/metrics

fail() {  # fail <component> <what went wrong>
  echo "::error::edge stack: $1: $2"
  for c in ci-redpanda ci-connect ci-projector; do
    if docker inspect "$c" >/dev/null 2>&1; then
      echo "--- last lines of $c"
      docker logs --tail 15 "$c" 2>&1 | sed -E 's#postgres(ql)?://[^ ]*#<dsn>#g' || true
    fi
  done
  exit 1
}

wait_for() {  # wait_for <component> <seconds> <command...>
  local name="$1" secs="$2"
  shift 2
  for _ in $(seq 1 "$secs"); do
    if "$@" >/dev/null 2>&1; then
      echo "$name is ready"
      return 0
    fi
    sleep 1
  done
  fail "$name" "not ready within ${secs} s"
}

running() { [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" = true ]; }

for f in connect.yaml mappings proto ontology; do
  [ -e "$EDGE_DIR/$f" ] || fail "bundle files" "$EDGE_DIR/$f is missing (run the bundle copy step first)"
done

# --- broker -----------------------------------------------------------------
docker run -d --name ci-redpanda --network host "$REDPANDA_IMAGE" \
  redpanda start --mode dev-container --smp 1 --memory 1G --reserve-memory 0M \
  --overprovisioned --node-id 0 --check=false \
  --kafka-addr "$BROKER" --advertise-kafka-addr "$BROKER" >/dev/null \
  || fail redpanda "could not start the container"
wait_for redpanda 90 docker exec ci-redpanda rpk cluster info --brokers "$BROKER"
for t in $TOPICS; do
  docker exec ci-redpanda rpk topic create "$t" --brokers "$BROKER" -p 1 -r 1 >/dev/null \
    || fail redpanda "could not create topic $t"
done
echo "topics created: $(echo "$TOPICS" | wc -w)"

# --- Connect ------------------------------------------------------------------
# The Postgres settings come from the workflow's database, as the chart passes
# PG* from the store's Secret. The password never leaves the environment.
rest="${POSTGRES_DSN#*://}"
creds="${rest%%@*}"
PGPASSWORD="${creds#*:}"
export PGPASSWORD
chmod -R a+rX "$EDGE_DIR"
docker run -d --name ci-connect --network host \
  -e REDPANDA_BROKER="$BROKER" \
  -e DIS_ADMITTED_ENTITY_KINDS=1 -e DIS_TRACK_ENTITY_KINDS=2 \
  -e PGHOST=127.0.0.1 -e PGPORT=5432 -e PGDATABASE=postgres -e PGUSER=postgres \
  -e PGSSLMODE=disable -e PGPASSWORD \
  -e DECLARED_LABEL_TTL=10s \
  -v "$EDGE_DIR/proto:/proto:ro" \
  -v "$EDGE_DIR/ontology:/ontology:ro" \
  -v "$EDGE_DIR/connect.yaml:/connect.yaml:ro" \
  -v "$EDGE_DIR/mappings:/mappings:ro" \
  "$CONNECT_IMAGE" --chilled run -r '/mappings/*.yaml' /connect.yaml >/dev/null \
  || fail connect "could not start the container"
unset PGPASSWORD
wait_for connect 60 curl -fsS "$CONNECT_URL/ready"

# --- projector config: the image's own, cut to two topics -----------------------
mkdir -p "$EDGE_DIR/projector"
cid="$(docker create "$PROJECTOR_IMAGE")"
docker cp "${cid}:/app/src/config/projector_config.yaml" "$EDGE_DIR/projector/full.yaml" \
  || { docker rm "$cid" >/dev/null; fail projector "no /app/src/config/projector_config.yaml in the image"; }
docker rm "$cid" >/dev/null
if ! python3 - "$EDGE_DIR/projector/full.yaml" "$EDGE_DIR/projector/projector_config.yaml" $PROJECTOR_TOPICS <<'PY'
import re, sys
src, dst, *keep = sys.argv[1:]
lines = open(src, encoding="utf-8").read().split("\n")
head, blocks, cur, in_map = [], [], None, False
for ln in lines:
    if not in_map:
        head.append(ln)
        if ln.startswith("mappings:"):
            in_map = True
        continue
    m = re.match(r"  - topic:\s*(\S+)", ln)
    if m:
        cur = [m.group(1), [ln]]
        blocks.append(cur)
    elif re.match(r"[A-Za-z_]", ln):
        in_map = False
        tail = [ln]
        cur = None
        rest = lines[lines.index(ln):]
        break
    elif cur is not None:
        cur[1].append(ln)
else:
    rest = []
kept = [b for b in blocks if b[0] in keep]
if sorted(b[0] for b in kept) != sorted(keep):
    sys.exit("topics found: %d of %d" % (len(kept), len(keep)))
with open(dst, "w", encoding="utf-8", newline="\n") as f:
    f.write("\n".join(head + [l for b in kept for l in b[1]] + [""] + rest))
print("projector config: %d mapping(s) kept" % len(kept))
PY
then
  fail projector "could not cut the projector config to the two topics"
fi
chmod -R a+rX "$EDGE_DIR/projector"

# --- projector ----------------------------------------------------------------
docker run -d --name ci-projector --network host \
  -e KAFKA_BROKERS="$BROKER" -e POSTGRES_DSN \
  -e PROJECTOR_CONFIG=/config/projector_config.yaml \
  -v "$EDGE_DIR/projector:/config:ro" \
  -v "$BUNDLE_PROTO:/proto:ro" \
  "$PROJECTOR_IMAGE" >/dev/null \
  || fail projector "could not start the container"
wait_for projector 90 curl -fsS "$PROJECTOR_METRICS_URL"
running ci-projector || fail projector "exited after start"
running ci-connect || fail connect "exited after start"
echo "edge stack is up"
