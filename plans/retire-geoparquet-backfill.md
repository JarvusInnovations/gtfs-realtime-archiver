---
status: done
depends: [geoparquet, geoparquet-schedules]
specs:
  - specs/behaviors/geoparquet.md
  - specs/behaviors/published-artifacts.md
issues: []
pr: 129
---

# Plan: Retire the GeoParquet backfill

## Scope

The one-off GeoParquet backfill is finished: every file of the five spatial
tables (`vehicle_positions`, `stops`, `shapes`, `schedule_stops`,
`schedule_shapes`) carries the stamp, 0 remaining. Remove what existed only
for it, so the pipeline describes and handles one state: every spatial file
is GeoParquet.

**In scope:**

- The spec says what is true after removal: no backfill, no mixed state,
  compaction always writes GeoParquet, the rewrite-from-itself kept only as
  schedule ingest's step, a `§ History` note of the backfill.
- Remove the backfill CLI (`dagster_pipeline.geoparquet_patch`: `patch`,
  `dry-run`, sharding, work order, conditional replace, stamp-in-place) and
  its tests.
- Remove the Cloud Run job and everything only it used from
  `tf/geoparquet_patch.tf` (service account, bucket grant, registry grant,
  deployer `actAs` grant).
- Remove the mixed feed-table tracking from coverage, the status report and
  the `geoparquet_complete` check: it described a state that only the
  backfill could produce, and is necessarily 0 now.
- Move the rewrite-from-itself and its verification into `geoparquet.py`
  (`rewrite_as_geoparquet`), where schedule ingest imports it without the
  import cycle the old location forced.
- Keep the read-only `status` report as its own CLI,
  `python -m dagster_pipeline.geoparquet_status`, and keep the daily
  `geoparquet_complete` check: both verify an ongoing property (every spatial
  file stamped) that a writer regression would break.
- README, `.claude/CLAUDE.md`, code comments that point at the patch.

**Out of scope:** applying the infrastructure change (the next release's
deploy applies it and destroys the job and its service account; no plan or
apply is run here). The frozen `geoparquet` and `geoparquet-schedules` plans
stay as written: they are the record of what was built.

## Implements

- [specs/behaviors/geoparquet.md](../specs/behaviors/geoparquet.md) —
  § New days: compaction (always GeoParquet, no reads of existing files),
  § Rewriting a file from itself, § History, § The stamp (status, daily
  coverage, red/green without mixed state).
- [specs/behaviors/published-artifacts.md](../specs/behaviors/published-artifacts.md)
  — the GeoParquet bullets of the realtime and schedule sections.

## Approach

1. Spec first (`docs(specs)`), with this plan.
2. `geoparquet.py`: gain `RewriteVerificationError`, `RewrittenFile`,
   `verify_rewrite`, `rewrite_as_geoparquet` (moved unchanged in behavior
   from the patch module). `TableCoverage` loses `_feeds`, `mixed`,
   `mixed_feeds` and keeps a plain feed set for `feed_tables`;
   `SpatialObject` loses `order`, used only by the mixed rule and the patch's
   work order.
3. `schedule.py` imports `rewrite_as_geoparquet` at module level.
4. `inventory.py`: the check's metadata drops `mixed_feed_tables` and
   `mixed`; its failure text names a writer regression instead of the patch job.
5. New `geoparquet_status.py`: `coverage_status`, `format_status`, a
   one-command CLI (`--bucket`, `--table`, `--json`, `--anonymous`).
6. Delete `geoparquet_patch.py`, `tf/geoparquet_patch.tf`,
   `tests/dagster/test_geoparquet_patch.py`; move the rewrite, verification
   and status tests that still apply into `test_geoparquet.py` and a new
   `test_geoparquet_status.py`.
7. Docs: README GeoParquet paragraph and operator section, `.claude/CLAUDE.md`
   tree and note, the `tf/bigquery.tf` comments.

## Validation

- [x] No reference to `geoparquet_patch`, `geoparquet-patch`, the patch job or
      the mixed state remains in `src/`, `tests/`, `tf/`, `specs/`, README or
      `.claude/CLAUDE.md` (the frozen plans excepted)
- [x] Schedule ingest still writes `stops.parquet`/`shapes.parquet` as
      verified GeoParquet with the stamp, byte-identical to
      `rewrite_as_geoparquet` of the digester's file
- [x] The rewrite's verification tests (every column bit-identical, NaN
      bitwise, a changed value refused, schedule text coordinates) still pass
      against the moved function
- [x] `geoparquet_status` reports per-table coverage from one listing per
      table, with `--json` and `--anonymous`, and imports nothing removed
- [x] `geoparquet_complete` fails on any unstamped spatial file, passes when
      all are stamped, and carries no mixed-state metadata
- [x] `tofu validate` passes on `tf/` without the job file (no backend, no
      live state)
- [x] Checks green: ruff, ruff format, mypy strict, `dg check defs`, pytest

## Risks / unknowns

- **The deploy destroys live resources.** The release's `tofu apply` removes
  the Cloud Run job, its service account and three IAM bindings. Nothing else
  references them; the job runs on no schedule.
- **A dashboard or alert reading `mixed_feed_tables`** from the check's
  metadata would lose the key. None in this repo does.

## Notes

**No compaction guard was left to remove.** The guard-like rule in the
compaction path, the "deferral" or ordering rule, was added and removed inside
PR #122, before any release. Its spec text read: "Re-materializing an old date
whose feed-table still has a newer unstamped file therefore writes plain
Parquet (no geometry, no geo, no stamp) and leaves the file to the history
patch, which patches newest first." Its code called
`newer_unstamped_dates(...)` per spatial table and wrote that table without
`geometry` when the call returned any dates. Commit a9be27d ("always write
GeoParquet; report mixed feeds as info") removed it in favor of accepting the
mixed state. So v0.13.0 onward already had compaction always writing
GeoParquet. What was still in code for the backfill was the mixed feed-table
tracking that replaced the rule. This plan removes that tracking.

**Guard-like mechanisms the spec described, and what happened to each:**
- *Mixed feed-table count* (coverage, `status`, check metadata): removed. It
  described a state only the backfill could create.
- *`geoparquet_complete` check*: kept, with the failure text pointing at a
  writer regression. It verifies an ongoing property.
- *Generation preconditions, pinned reads, skip-if-stamped, stamp-in-place*:
  removed with the patch command, which was their only user.
- *Rewrite verification*: kept and moved. Schedule ingest relies on it.

**Status kept, under a new module name** (`geoparquet_status`), because the
old module's name and its other commands are gone. It no longer prints the
`mixed` column, and its JSON drops `mixed_feed_tables`.

`tofu validate` was run with `-backend=false` and a scratch `TF_DATA_DIR`, so
no state was read and the repo's `.terraform/` was not touched.

## Follow-ups

- Tracked as: the next release's deploy (`tofu apply`) destroys the
  `geoparquet-patch` job, its service account and three IAM bindings (Risks).
