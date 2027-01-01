# Retest reads

`scripts/retest_reads.py` makes the store-side reads of the two-person retest and prints one verdict per check. It only reads: the chart's cluster guard runs first (exit 78 on a refusal), then `kubectl exec <pod> -- psql` runs one read-only transaction per read, and the chart's completeness gate gives the held counts.

## The two commands

```
python scripts/retest_reads.py before --helm-dir D --context C -n NS --asset ID --out BEFORE.json
python scripts/retest_reads.py after  --helm-dir D --context C -n NS --asset ID \
    --before BEFORE.json --approver ACCOUNT --out AFTER.json
```

`--asset` and `--approver` have no default. Other options: `--tiers` (default `edge-01,edge-02,region-east,hq`), `--path-tiers` (default `edge-02,region-east,hq`), `--expect-holder` (before only, default the empty set), `--holder-dim` (default `data_rights_holder`), `--db`, `--pod-prefix`. The hub `hq` is pod `openddil-postgres-hq-0`, user `postgres`; tier `<t>` is pod `openddil-tier-pg-<t>-0`, user `openddil`.

Each check is `PASS`, `FAIL` (a stop), `INFO` (recorded, no verdict) or `UNREAD <why>`. A missing table or column is `UNREAD schema: <name>`. `UNREAD` is not a pass: the run prints an `UNREAD (no verdict)` line naming them.

## Before (the retest day, and again in the 30 minutes before the filing)

| Check | Reads | Stops when |
| --- | --- | --- |
| `B-open` (path tiers) | no open fault on the asset: `asset_cm_state.manual_discrepancies` (open episodes only) and `failure_episodes` rows not closed | either shows one |
| `B-base` (hub) | the asset's newest `egress_delivered_events` row: the base event | INFO; `none` when no rows |
| `B-held` (each tier) | the held count by reason, from the gate (`--tier T`, `--root-only` for the hub) | INFO. Gate exit 0 or 1 is read; any other exit is `UNREAD gate not run`; no gate script is `UNREAD gate absent`, and `B-withheld` records `failure_episodes_withheld` by reason |
| `B-refused` (each tier) | `asset_declaration.label_key` starting `refused:` | the asset's own key is refused; INFO with the count of others |
| `B-holder` (path tiers) | the declaration's holder set, `asset_declaration.dims -> data_rights_holder` | not equal to `--expect-holder` (the guide's premise for 1011 is `[]`) |
| `B-rollup` (region tier) | the `region_fleet_summary` rows of the asset's label class | INFO |

`BEFORE.json` holds the asset, the tiers, the hub's `now()`, every check, and its own sha256 over sorted keys. It prints `RETEST-BEFORE: PASS` or `RETEST-BEFORE: STOP (<checks>)`.

## After (refuses a before file that is changed, or for another asset or other tiers: exit 2)

| Check | Passes when |
| --- | --- |
| `A-ledger` (hub) | exactly one new `egress_delivered_events` row since the before read: `delivered`, http 200, case id equal to event id (the event id is printed) |
| `A-admit` (hub) | an `intake_records` row decided since the before read, `decision.allowed` true, the approver in `decision.approvers` or equal to `decision.on_behalf_of` |
| `A-closed` (path tiers) | the ledger row's episode is in `failure_episodes`, `cleared_by` is the approver; `A-closed all`: the same episode id and close second at every path tier |
| `A-stamp` (edge-02) | the episode row's `label` is a non-empty body, and its holder set equals the declaration's |
| `A-rollup` (region tier) | a rollup row of the asset's class observed at or after the close. No rollup table counts closed episodes, so that is all the schema can answer; the status counts before and after are printed beside it |
| `A-open` (path tiers) | `B-open` again |
| `A-held` (each tier) | every reason's count equals the before read; else FAIL naming the tier and reason (a held count moved at a tier the run does not touch) |
| `A-refused` (each tier) | `B-refused` again |

It prints `RETEST-AFTER: PASS` or `RETEST-AFTER: FAIL (<checks>)` and writes `AFTER.json`.

## Not read here

The other project's record; the people's screens; "nothing left running" (the operator's pod read). The script prints this as its last line.

## Exit codes

0 no check is FAIL; 1 at least one is; 2 bad input (a bad argument, or a before file that does not verify, names another asset or other tiers); 78 the cluster guard refused, or `--context` is not the context it asserted.

## Tests

`tests/test_retest_reads.py` is offline (an injected runner; no container, no port). `tests-retest/test_retest_reads_db.py` runs the script against four Postgres containers through a stand-in `kubectl`; it skips unless `RETEST_MIGRATIONS_DIR` (and `RETEST_HELM_DIR`) are set, so it is outside `tests/`, where CI fails on a skip. Run it by hand under the lab lock.
