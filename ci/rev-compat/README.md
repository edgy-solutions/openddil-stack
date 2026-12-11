# rev-compat

The `rev-image-compat` workflow runs the images the deployment runs today
against the schema the next rev migrates to.

A roll applies migrations first and the old pods keep running until they are
replaced; a rollback runs the old images on the new schema. This job is the
proof that the old images keep working on the new schema.

## Phases

1. Base (control). Applies `schema/migrations` from the base ref (default
   `main`), then runs the four checks. All must pass. A failure here is the
   job or the images, not the new schema.
2. Next (finding). Applies the next ref's migrations on top of the same
   database, as a roll does, then runs the same checks again. A failure here is
   the finding: a deployed image cannot work on the new schema.

The checks, each run in both phases:

- projector: `projector_drive.py` calls the projector image's own store code,
  one call per write and read path, and checks that labelled rows are keyed
  from their columns (`label_key` neither NULL nor `refused:`).
- cm-service: `cm_service_check.sh` starts the image, requests its read routes,
  calls its store read functions and scans the log for schema errors.
- pep-shapes: `pep_shapes.py` requests every Electric shape the PEP builds
  (see the header of that file for what is derived and what is listed).

- edge-mappers: `edge_check.py` sends JSON messages through the released
  stream pipeline (broker, Connect running the bundle's mapper config, and the
  projector) and checks that the rows land in Postgres. See below.

## Stream pipeline check (edge-mappers)

`edge_up.sh` starts three containers once, before the base phase, and leaves
them running through the migration: a single-node Redpanda broker
(`REDPANDA_IMAGE`), Redpanda Connect (`CONNECT_IMAGE`) run the way the chart
runs the mapper, and the projector (`PROJECTOR_IMAGE`) reading only the two
topics the mapper writes that it stores (`effector-events`, `munition-tracks`;
its config is the image's own file cut to those two). Connect's files come out
of `BUNDLE_IMAGE` (the base connect.yaml, the dynamic mappings, the proto
sources, the ontology with the demo ontology over it) in a workflow step of
their own; the Postgres password reaches Connect by name only.

Each phase, `edge_check.py <phase>` seeds one launcher row (the projector
refuses a Fire from an unknown launcher), produces one message per branch of
the mapper's switch to `ingress-dis-raw` with the phase in every id, then polls
for up to 90 s and prints one PASS or FAIL line per check, counts only:

- a row in each of `effector_launch`, `effector_resupply` and `munition_track`,
  with `label_key` set and not `refused:`;
- no new `label_refusal` rows, if that table exists;
- nothing on `ingress-dlq` for this phase;
- the entity state reached `raw-sensor-stream`;
- the event report was diverted (Connect's `dis_event_report_dropped` counter
  with reason `unconfigured` rose: the chart sets the CM report variables only
  when the feature is on, and this job leaves them unset, so that branch has no
  output to read);
- no error lines in the Connect or projector logs since the phase began.

The three containers' logs are in the `ci-out/` artifact. The input templates
and the bundle files they were written against are in `edge_input/README.md`.

## Images

`images.env` holds the references for the rev the deployment runs. Update it in
the same PR that moves the deployment's pins. Images under the repository
owner's registry are written without the owner; the workflow adds it. The
workflow reads `images.env` and the scripts from the next ref.

`REDPANDA_IMAGE` and `CONNECT_IMAGE` are pinned by digest (redpanda v26.1.7,
connect 4.91.0); the pull step prints each one's RepoDigest, which is where a
new pin comes from when the chart's versions move.

If a pull is denied, the package needs to grant this repository read access.
`workflow_dispatch` takes `base_ref` (default `main`) and `next_ref` (default
the ref the run is on). Results are in the step summary and the `ci-out/`
artifact.
