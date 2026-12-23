# OpenDDIL Stack

Central HQ infrastructure for the OpenDDIL framework — a CQRS, Event-Driven architecture designed for **DDIL** (Denied, Degraded, Intermittent, Limited) environments.

## Architecture

```mermaid
graph LR
    subgraph Edge Compute
        SI["Sensor Ingest\n(DDS/RabbitMQ)"]
        FA["Faust/Restate\n(Tactical Agents)"]
        RC["SQLite\n(read cache)"]
        OB["SQLite\n(outbox)"]
    end

    subgraph OpenDDIL Node ["OpenDDIL Node (HQ / Regional Hub)"]
        RP["Redpanda\n(Event Bus)"]
        RS["Restate\n(Durable Workflows)"]
        PG["PostgreSQL\n(State / Projections)"]
        EL["ElectricSQL\n(Shape API)"]
    end

    SI -- "raw-sensor-stream\n(Protobuf)" --> RP
    RP -- "consume" --> FA -- "tactical-events\n(Protobuf)" --> RP
    RP -- "consume" --> RS -- "exactly-once\napply" --> PG
    PG -- "sync" --> EL -- "read-path" --> RC
    OB -- "flush" --> RP
```

## Phase 7: The Tactical Sensor Pipeline (Edge Compute)

OpenDDIL is no longer just a UI-to-Database synchronization tool; it is an **Autonomous Tactical Awareness** platform. 

In a DDIL environment, we cannot wait for sensor data to travel to Central Command for processing. We process it at the Edge using the **OpenDDIL Gateway Tier** (formerly the Regional Hub).

### The Standardized Data Flow
1. **Ingestion (`openddil-sensor-ingest`):** We ingest raw telemetry from diverse sources (RTI DDS, RabbitMQ). 
2. **Standardization (CloudEvents):** Before hitting our event bus, all sensor data is wrapped in a strict [CloudEvents](https://cloudevents.io/) Protobuf envelope. This ensures our agents can route and process data by `device_id` and `event_type` without writing custom parsers for every new hardware sensor.
3. **Local Pattern Detection (`openddil-tactical-agents`):** 
    * **Faust Agents** handle high-speed, stateless math (e.g., tumbling window averages).
    * **Restate Agents** handle complex, long-running stateful workflows (e.g., waiting 45 seconds for a reconnection event).
4. **The Local UI Projector:** Detected anomalies are projected into a local SQLite/Postgres read-model, allowing Edge operators to see threats instantly via ElectricSQL, even if the HQ uplink is severed.

## Quick Start

```bash
# Start all services
docker compose up -d

# Watch Atlas apply the schema on first boot. The services that read the
# tables wait for this step; if it fails, `docker compose up` reports that
# the dependency failed to complete and they do not start.
docker compose logs -f atlas-init

# Apply ElectricSQL publication (one-time, after Atlas completes)
docker compose exec postgres psql -U openddil -d openddil -f /electric/electrify.sql
# Or from host:
# psql -h localhost -U openddil -d openddil -f electric/electrify.sql

# Tear down (including volumes)
docker compose down -v
```

## Kubernetes Deployment

While `docker compose` is used for local development and testing, **Helm** is the standard for multi-cluster staging and production deployments.

This repository keeps two Helm templates for the OpenDDIL node infrastructure under `helm/openddil-node/`. They describe a deployment of our services (like the Restate Projector) with an init container meant to apply the schema. They are not a chart that installs today:

> **This folder cannot be installed as it stands.** It holds two templates and
> no `Chart.yaml`, so the command below ends with `Chart.yaml file is missing`.
> Its init container also applies `schema/schema.hcl` with the tool's `latest`
> tag, which is not how the migrations under `schema/migrations/` are applied.
> Whether the folder is mended or removed is not decided yet. The chart that
> deployments install lives in the chart repository.

```bash
# Install or upgrade the OpenDDIL node via Helm
helm upgrade openddil ./helm/openddil-node -n openddil-namespace --install
```

## Service Endpoints

| Service | URL | Purpose |
|---|---|---|
| PostgreSQL | `localhost:5432` | Central database |
| ElectricSQL Shape API | `http://localhost:3000` | Read-path sync for Edge |
| Redpanda (Kafka API) | `localhost:9092` | Event ingestion |
| Redpanda Console | `http://localhost:8180` | Redpanda web UI |
| Restate Ingress | `http://localhost:8080` | Durable invocations |
| Restate Admin | `http://localhost:9070` | Register deployments |

## Schema Management (Atlas)

The database schema is managed **declaratively** using [Atlas](https://atlasgo.io). The desired state is defined in [`schema/schema.hcl`](schema/schema.hcl). On `docker compose up`, the `atlas-init` service automatically diffs the desired state against the live database and applies any necessary migrations.

To re-apply the schema after changes:

```bash
docker compose run --rm atlas-init
```

### Expand/Contract Migrations

For DDIL-safe schema evolution:

1. **Expand** — Add new columns/tables to `schema.hcl`. Old consumers still work.
2. **Deploy** — Update HQ processors and Edge SDKs to use the new schema.
3. **Contract** — Remove old columns/tables from `schema.hcl` once all nodes have migrated.

### Every migration owns its transaction and timeouts

Deployment applies migrations with `--tx-mode none`, so Atlas opens no transaction for a file. Each new file under `schema/migrations/` (older files predate the rule) starts with `BEGIN;`, then `SET LOCAL lock_timeout = '…';` and `SET LOCAL statement_timeout = '…';`, and ends with `COMMIT;`. `SET LOCAL` keeps the timeouts inside that transaction. A test that runs a migration inside its own `BEGIN … ROLLBACK` drops the file's `BEGIN;` and `COMMIT;` lines first. Changing a file means re-hashing `schema/migrations/atlas.sum`.

## ElectricSQL (Read Path)

Edge clients subscribe to Postgres table changes via the [Shape API](https://electric-sql.com/docs/guides/shapes):

```bash
# Full table sync
curl "http://localhost:3000/v1/shape?table=inventory_items&offset=-1"

# Filtered sync (partial replication)
curl "http://localhost:3000/v1/shape?table=inventory_items&where=available_count>0"
```

The `offset` parameter enables **resumable sync** — critical for DDIL environments where connections drop frequently.

## AI Documentation

Each repo in the OpenDDIL polyrepo includes these files for AI assistant context:

| File | Purpose |
|---|---|
| [`llms.txt`](llms.txt) | Structured project summary for LLM discovery — architecture, tech stack, key files, schema rules |
| [`.cursorrules`](.cursorrules) | Coding style and tech stack constraints — enforces Atlas-only schema, naming conventions, Docker patterns |
| [`AGENTS.md`](AGENTS.md) | AI agent safety guidelines — allowed/forbidden operations, schema change workflow, Expand/Contract rules |

## Repository Structure

```
openddil-stack/          ← You are here (HQ infra; two Helm templates at helm/openddil-node/, not an installable chart)
openddil-contracts/      ← Protobuf event schemas
openddil-edge-dotnet/    ← .NET Edge SDK (Outbox + Relay)
openddil-edge-python/    ← Python Edge SDK (Outbox + Relay)
openddil-hq/             ← Python HQ SDK (Restate exactly-once processor)
openddil-regional-stack/ ← Regional Hub infrastructure
openddil-sensor-ingest/  ← Sensor Ingestion Gateway (Phase 7.1)
openddil-tactical-agents/← Faust Autonomous Agents & Local Read Projector (Phase 7.2)
```
