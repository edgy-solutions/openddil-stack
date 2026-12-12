# rev-compat

The `rev-image-compat` workflow runs the images the deployment runs today
against the schema the next rev migrates to.

A roll applies migrations first and the old pods keep running until they are
replaced; a rollback runs the old images on the new schema. This job is the
proof that the old images keep working on the new schema.

## Phases

1. Base (control). Applies `schema/migrations` from the base ref (default
   `main`), then runs the three checks. All must pass. A failure here is the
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

## Images

`images.env` holds the references for the rev the deployment runs. Update it in
the same PR that moves the deployment's pins. Images under the repository
owner's registry are written without the owner; the workflow adds it. The
workflow reads `images.env` and the scripts from the next ref.

If a pull is denied, the package needs to grant this repository read access.
`workflow_dispatch` takes `base_ref` (default `main`) and `next_ref` (default
the ref the run is on). Results are in the step summary and the `ci-out/`
artifact.
